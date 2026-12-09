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

Why ten minutes: the owner asked for ten on 2026-12-09 (it used to be five,
the grace period agreed for a lost connection, FR-08 /
``OFFLINE_CAPTURE_CUTOFF_SECONDS``). The two are now separate on purpose: a
lost connection stops *recording* after five minutes, a person leaving the
machine closes the *session* after ten. Anything longer than ten would let an
abandoned laptop count time nobody worked.

A lock is *not* the same as idle: Windows forces ``GetLastInputInfo`` to a large
value while the workstation is locked, so the guard tracks the lock separately
and measures from the moment the lock was first seen. Otherwise every Win+L
would look like an eight-hour absence and close the session instantly.
"""

from __future__ import annotations

import logging
import threading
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

    def note_present(self) -> None:
        """Restart the timer because the employee is provably here.

        Used for an active meeting: a Teams or Zoom call produces no input for
        half an hour, but nobody left the machine. The already-reported
        attendance is kept, so this can never cause a second clock-out.
        """
        with self._lock:
            self._locked_since_wall = None
            self._last_seen_wall = None
            self._away_seconds = 0.0

    def reset(self) -> None:
        """Forget everything (new shift, clock-out, or shutdown)."""
        with self._lock:
            self._reset_locked()

    def _reset_locked(self) -> None:
        self._locked_since_wall = None
        self._last_seen_wall = None
        self._last_attendance_id = None
        self._fired_for = None
        self._away_seconds = 0.0
