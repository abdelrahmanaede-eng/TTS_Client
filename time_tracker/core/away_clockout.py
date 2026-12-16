"""
Away Clock-out Guard — FR-08 (desktop side)

The employee clocks in on the mobile; the Desktop only records. That means the
Desktop is the only device that knows the *machine* was abandoned: the screen
was locked, or the keyboard and mouse produced no input for ten minutes. The
mobile cannot see any of that, and the Server cannot either — the Desktop keeps
uploading an empty-but-alive outbox, so "no data from this client" never fires.

This module turns that local observation into one decision: *has this
attendance been away long enough that it should be closed?* It never calls the
Server and never draws UI; ``TrayApp`` feeds it a snapshot on a short timer and
performs the clock-out through ``POST /api/Attendance/clock-out`` — the same
endpoint the mobile uses, so the Server still owns the attendance lifecycle and
the result is indistinguishable from a clock-out done on the phone.

Why ten minutes: the owner asked for ten on 2026-12-09 (it used to be five).
The lost-connection cutoff (FR-08 / ``OFFLINE_CAPTURE_CUTOFF_SECONDS``) moved
to ten the same day, so the two rules share one number again: a person away
from the machine, or a machine that lost the connection, is given the same
ten minutes. Anything longer than ten would let an abandoned laptop count
time nobody worked.

A lock is *not* the same as idle: Windows forces ``GetLastInputInfo`` to a large
value while the workstation is locked, so the guard tracks the lock separately
and measures from the moment the lock was first seen. Otherwise every Win+L
would look like an eight-hour absence and close the session instantly.
"""

from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass

logger = logging.getLogger(__name__)

#: How long the employee may be away (no input, or the screen locked) before the
#: Desktop closes the session. Ten minutes, by the owner's decision of
#: 2026-12-09. It also sizes the reason and the two "closed automatically"
#: messages, which read the minutes from it.
AUTO_CLOCKOUT_GRACE_SECONDS = 600

#: How often the tray asks the guard. Cheap: one attribute read per tick.
AWAY_WATCH_INTERVAL_SECONDS = 5

#: Minimum gap between two clock-out attempts for the same attendance, so a
#: Server outage does not turn into a request every five seconds.
AUTO_CLOCKOUT_RETRY_SECONDS = 60

#: Total attempts for one attendance when the Server keeps failing with a
#: transient error. A permanent rejection (validation / 4xx) is never retried.
AUTO_CLOCKOUT_MAX_ATTEMPTS = 3

#: The reason stored on the Server's attendance record. Deliberately explicit:
#: the employee will see it in the day's timeline and must understand it was
#: not a manual clock-out.
AUTO_CLOCKOUT_REASON = (
    f"Auto clock-out: no activity on the Desktop for {AUTO_CLOCKOUT_GRACE_SECONDS // 60} minutes"
)


@dataclass(frozen=True)
class AwaySnapshot:
    """One observation of "is the employee still at this machine?"."""

    clocked_in: bool
    attendance_id: str | None
    idle_seconds: float
    workstation_locked: bool
    now_wall: float
    #: When the Server says this attendance started (Unix wall time). The OS
    #: idle counter may predate the clock-in by hours — the employee punched in
    #: from the phone while the PC was untouched — so away time is capped to
    #: the age of the attendance. ``None`` falls back to the first observation.
    attendance_started_wall: float | None = None


class AwayClockOutGuard:
    """Decide when an away attendance has passed the grace period.

    The guard is intentionally stateful in only two ways: when the current lock
    started, and which attendance it has already reported. Everything else is
    read from the snapshot, so a clock-in, a clock-out, or a new shift resets
    the decision without any explicit plumbing.
    """

    def __init__(self, grace_seconds: int = AUTO_CLOCKOUT_GRACE_SECONDS) -> None:
        self._grace_seconds = max(1, int(grace_seconds))
        self._lock = threading.Lock()
        self._locked_since_wall: float | None = None
        self._last_seen_wall: float | None = None
        self._last_attendance_id: str | None = None
        self._attendance_first_seen_wall: float | None = None
        self._presence_floor_wall: float | None = None
        self._fired_for: str | None = None
        self._away_seconds: float = 0.0

    @property
    def grace_seconds(self) -> int:
        return self._grace_seconds

    @property
    def away_seconds(self) -> float:
        """How long the current attendance has been away, in seconds."""
        with self._lock:
            return self._away_seconds

    def observe(self, snapshot: AwaySnapshot) -> bool:
        """Feed one observation; return True exactly once per attendance.

        True means "the grace period just passed, close this attendance". The
        same attendance never returns True twice, so the caller can call this
        on every tick without risking a second clock-out while the first
        request is still in flight.
        """
        with self._lock:
            if not snapshot.clocked_in or not snapshot.attendance_id:
                self._reset_locked()
                return False

            if self._last_attendance_id != snapshot.attendance_id:
                # A different attendance is a different session: nothing learnt
                # about the previous one — a lock, a sleep gap — may leak into
                # it, or a clock-in after lunch would close on the first tick.
                self._locked_since_wall = None
                self._last_seen_wall = None
                self._away_seconds = 0.0
                self._last_attendance_id = snapshot.attendance_id
                self._attendance_first_seen_wall = snapshot.now_wall
                self._presence_floor_wall = None

            # How long this attendance has existed at all. The OS idle counter
            # measures from the last keyboard/mouse event on the PC, which can
            # be long before a clock-in made from the phone; capping the away
            # time to the attendance's age stops a brand-new session from
            # being closed two seconds after it opened (field report
            # 2026-12-14, attendances 188 and 190).
            started_wall = snapshot.attendance_started_wall
            if started_wall is None or started_wall > snapshot.now_wall:
                started_wall = self._attendance_first_seen_wall or snapshot.now_wall
            elapsed = max(0.0, snapshot.now_wall - started_wall)
            if self._presence_floor_wall is not None:
                elapsed = min(
                    elapsed,
                    max(0.0, snapshot.now_wall - self._presence_floor_wall),
                )

            # The gap between two consecutive observations, whatever the lock
            # state: the watch runs every few seconds, so a large gap means the
            # process was suspended, not that the employee was busy.
            gap = 0.0
            if self._last_seen_wall is not None:
                gap = snapshot.now_wall - self._last_seen_wall
            self._last_seen_wall = snapshot.now_wall

            if self._fired_for == snapshot.attendance_id:
                return False

            if snapshot.workstation_locked:
                if self._locked_since_wall is None:
                    self._locked_since_wall = snapshot.now_wall
                away = snapshot.now_wall - self._locked_since_wall
            else:
                self._locked_since_wall = None
                away = max(0.0, float(snapshot.idle_seconds))
                # A suspended machine (sleep / hibernate) stops the watch
                # thread; the gap is the only proof of that absence.
                if gap >= self._grace_seconds:
                    logger.info(
                        "AwayClockOut: %.0fs elapsed between two observations "
                        "(sleep/resume); counting it as away time.",
                        gap,
                    )
                    away = max(away, gap)

            away = min(away, elapsed)
            self._away_seconds = away

            if away < self._grace_seconds:
                return False

            self._fired_for = snapshot.attendance_id
            logger.info(
                "AwayClockOut: attendance %s away for %.0fs (grace %ss).",
                snapshot.attendance_id,
                away,
                self._grace_seconds,
            )
            return True

    def allow_retry(self) -> None:
        """Let a failed clock-out be attempted again after the backoff."""
        with self._lock:
            self._fired_for = None

    def note_present(self, now_wall: float | None = None) -> None:
        """Restart the timer because the employee is provably here.

        Used for an active meeting: a Teams or Zoom call produces no input for
        half an hour, but nobody left the machine. The already-reported
        attendance is kept, so this can never cause a second clock-out. The
        presence floor also caps away time so the call's idle counter cannot
        close the session the moment the call ends.

        ``_last_seen_wall`` is intentionally *not* cleared: keeping it means
        a sleep/hibernate that starts immediately after a meeting is still
        detected as a large gap on the next ``observe()`` call.
        """
        with self._lock:
            self._locked_since_wall = None
            self._away_seconds = 0.0
            self._presence_floor_wall = time.time() if now_wall is None else float(now_wall)

    def reset(self) -> None:
        """Forget everything (new shift, clock-out, or shutdown)."""
        with self._lock:
            self._reset_locked()

    def _reset_locked(self) -> None:
        self._locked_since_wall = None
        self._last_seen_wall = None
        self._last_attendance_id = None
        self._attendance_first_seen_wall = None
        self._presence_floor_wall = None
        self._fired_for = None
        self._away_seconds = 0.0
