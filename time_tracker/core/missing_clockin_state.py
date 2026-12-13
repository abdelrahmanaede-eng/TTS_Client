"""
Missing Clock-in State Machine — FR-04.3 & FR-05.1

States:
  IDLE                         → no active shift
  MISSING_CLOCKIN_PROMPTED     → shift active, no attendance, banner shown
  MISSING_CLOCKIN_DISMISSED    → employee hid the banner but still wants to record
  MISSING_CLOCKIN_OPTED_OUT    → employee declined recording for this shift
  MISSING_CLOCKIN_RETRY_PENDING → verifying after the Retry button
  REMOTE_ACTIVE                → an open *remote* session, tracking may start
  TRACKING                     → alias of REMOTE_ACTIVE (tracking in progress)
  NON_REMOTE_ACTIVE            → an open attendance the Desktop does not record
                                 (on-site, mission, or a remote session whose
                                 project has the tracker switched off):
                                 no banner, no prompt
  CLOCKED_OUT                  → the attendance of this shift was clocked out today
  SHIFT_ENDED                  → the shift window has finished

DISMISSED and OPTED_OUT both hide the banner for the rest of the shift, but they
mean different things and are stored separately: a dismissal says "not now"
(a break, a meeting, a lunch), an opt-out says "do not count this shift". Both
are undone by a clock-in — the Server always wins — and both can be reopened
from the tray menu, so the employee is never stuck outside the flow.

CLOCKED_OUT silences the prompt, but only for a close the employee asked for.
When the Server (or the Desktop's own away guard) closed the session *for* them
— idle, locked screen, laptop closed — the shift is still running and there is
no attendance: exactly the state the prompt exists for. Those closes keep the
flow alive instead of pretending the day is over, which is how an employee who
walked away for ten minutes ends up recording nothing for the rest of the day.

Pure state machine: it never calls the Server and never draws UI. ``TrayApp``
feeds it authoritative Server values and performs the UI side effects.

Two different facts drive it, and they are not interchangeable:

* ``attendance_active`` — *some* attendance is open. ``GET
  api/Attendance/state`` answers ``CLOCKED_IN`` for on-site, mission and remote
  sessions alike, so this only says "the employee is on the clock".
* ``remote_session_active`` — the tracker hub carries an open session, and the
  hub only ever carries the mobile *remote* one. This is the only fact that may
  paint the green "You are now working Remote" banner or start recording.

An open attendance that is not a remote one lands in ``NON_REMOTE_ACTIVE``:
nothing is recorded, so nothing is claimed — and the employee is not nagged to
clock in either, because they did.

The same state covers an open remote session whose **project has the desktop
tracker switched off** (``Project.TrackerAllowed: false``): the session is real
and the Server counts it, but this Desktop records none of it, so it must not
paint the green "You are now working Remote" card over it either.
"""

from __future__ import annotations

import json
import logging
import threading
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from enum import Enum
from pathlib import Path
from typing import Callable

logger = logging.getLogger(__name__)

#: ``closeReason`` values that mean *the system* ended the session, not the
#: employee (FR-08). ``missedClockOut`` is deliberately absent: that is the
#: Server's end-of-day close, and asking for a clock-in after the day is final
#: would be wrong. Compared leniently so ``autoClockOut``, ``auto_clock_out``
#: and ``auto-clock-out`` are all understood.
_AUTO_CLOSE_REASONS = frozenset({"autoclockout"})


def is_auto_close_reason(close_reason: str | None) -> bool:
    """True when the Server closed the session without the employee asking."""
    if not close_reason:
        return False
    normalized = "".join(ch for ch in str(close_reason).lower() if ch.isalnum())
    return normalized in _AUTO_CLOSE_REASONS


class MCState(str, Enum):
    IDLE = "IDLE"
    MISSING_CLOCKIN_PROMPTED = "MISSING_CLOCKIN_PROMPTED"
    MISSING_CLOCKIN_DISMISSED = "MISSING_CLOCKIN_DISMISSED"
    MISSING_CLOCKIN_OPTED_OUT = "MISSING_CLOCKIN_OPTED_OUT"
    MISSING_CLOCKIN_RETRY_PENDING = "MISSING_CLOCKIN_RETRY_PENDING"
    REMOTE_ACTIVE = "REMOTE_ACTIVE"
    TRACKING = "TRACKING"
    #: An attendance is open but the Desktop records none of it: not a remote
    #: session at all (on-site, or a mission), or a remote session whose project
    #: has the tracker switched off. The Server counts that time; this Desktop
    #: does not, so it must neither show the green "working Remote" banner nor
    #: ask for a clock-in — the employee already clocked in.
    NON_REMOTE_ACTIVE = "NON_REMOTE_ACTIVE"
    #: The Server reports today's attendance as closed (clocked out). The shift
    #: may still be running, but there is nothing to ask the employee to do:
    #: falling back to MISSING_CLOCKIN_PROMPTED here would tell someone who just
    #: clocked out that they never clocked in.
    CLOCKED_OUT = "CLOCKED_OUT"
    SHIFT_ENDED = "SHIFT_ENDED"


@dataclass(frozen=True)
class OptOutRecord:
    shift_id: str  # shiftId, or the shift start date as a fallback key
    opted_out_at_utc: str
    reason: str = "user_declined"


@dataclass(frozen=True)
class DismissRecord:
    """The banner was hidden for this shift, but recording is still wanted.

    ``snooze_until_utc`` is set when the employee only asked to be left alone
    for a while (the ✕ / Escape path). An empty value means "hidden for the
    rest of this shift", which is still reachable from the tray menu.
    """

    shift_id: str
    dismissed_at_utc: str
    snooze_until_utc: str | None = None


@dataclass(frozen=True)
class AutoCloseRecord:
    """An attendance the Desktop closed itself, and why.

    The Server may label our clock-out as an employee clock-out (we call the
    same endpoint the phone does), so the local record is what keeps the
    distinction: this close was not a decision to stop working.

    ``reason`` is ``"away"`` when the away guard closed it and ``"quit"``
    when the employee closed the application — the prompt must not tell someone
    who quit that "there was no activity".
    """

    attendance_id: str
    closed_at_utc: str
    reason: str = "away"
    project_id: str | None = None
    project_name: str | None = None


@dataclass(frozen=True)
class MissingClockinSignalRecord:
    shift_id: str
    sent_at_utc: str


@dataclass(frozen=True)
class RemoteActiveRecord:
    attendance_id: str
    project_name: str | None
    started_at_utc: str


class MissingClockinStateMachine:
    """Server-authoritative state transitions for the missing clock-in flow."""

    def __init__(
        self,
        opt_out_path: Path,
        signal_path: Path,
        on_state_changed: Callable[[MCState, MCState, dict], None] | None = None,
        *,
        dismiss_path: Path | None = None,
        auto_close_path: Path | None = None,
    ) -> None:
        self._lock = threading.RLock()
        self._state = MCState.IDLE
        self._opt_out_path = opt_out_path
        self._signal_path = signal_path
        # Default next to the opt-out file: callers that only care about the
        # original two paths (tests, older wiring) keep working unchanged.
        self._dismiss_path = (
            dismiss_path
            if dismiss_path is not None
            else opt_out_path.parent / "missing_clockin_dismissed.json"
        )
        self._auto_close_path = (
            auto_close_path
            if auto_close_path is not None
            else opt_out_path.parent / "last_auto_clockout.json"
        )
        self._on_state_changed = on_state_changed
        self._opt_out: OptOutRecord | None = self._load_opt_out()
        self._dismissed: DismissRecord | None = self._load_dismissed()
        self._signal_record: MissingClockinSignalRecord | None = self._load_signal_record()
        self._auto_closed: AutoCloseRecord | None = self._load_auto_closed()
        self._remote_active: RemoteActiveRecord | None = None

    # ── Public API ──────────────────────────────────────────────────────────

    @property
    def state(self) -> MCState:
        with self._lock:
            return self._state

    def evaluate(
        self,
        *,
        shift_active: bool,
        attendance_active: bool,
        tracker_allowed: bool,
        shift_id: str | None = None,
        attendance_id: str | None = None,
        project_name: str | None = None,
        project_id: str | None = None,
        clocked_out: bool = False,
        close_reason: str | None = None,
        closed_attendance_id: str | None = None,
        remote_session_active: bool = False,
        started_at_utc: str | None = None,
    ) -> MCState:
        """Recompute the state from one fresh Server snapshot.

        ``remote_session_active`` is the hub's answer ("an open *remote* session
        exists"). It is the only input that can produce :attr:`MCState.
        REMOTE_ACTIVE`; ``attendance_active`` alone (an on-site clock-in) never
        can, because nothing would be recorded and the banner would be a lie.
        ``started_at_utc`` is the session's own check-in, so the banner's
        duration measures the session instead of the moment the banner appeared.

        ``clocked_out`` says the Server reports today's attendance as closed.
        Without it a clock-out during an active shift looks exactly like a shift
        with no attendance at all, and the employee who just finished is asked to
        clock in again.

        ``close_reason`` and ``closed_attendance_id`` refine that: only a close
        the employee asked for ends the flow. An automatic one (idle, locked
        screen, laptop closed) leaves the shift running with no attendance, so
        it falls through to the prompt instead of going silent.
        """
        with self._lock:
            old_state = self._state
            new_state = self._compute_state(
                shift_active=shift_active,
                attendance_active=attendance_active,
                tracker_allowed=tracker_allowed,
                shift_id=shift_id,
                attendance_id=attendance_id,
                project_name=project_name,
                clocked_out=clocked_out,
                close_reason=close_reason,
                closed_attendance_id=closed_attendance_id,
                remote_session_active=remote_session_active,
                started_at_utc=started_at_utc,
            )
            if new_state == old_state:
                return self._state
            self._state = new_state
            auto_closed = bool(
                clocked_out
                and new_state == MCState.MISSING_CLOCKIN_PROMPTED
                and self._is_auto_close(close_reason, closed_attendance_id)
            )
            auto_close_project = self._auto_close_project(closed_attendance_id)
            context = {
                "shift_active": shift_active,
                "attendance_active": attendance_active,
                "remote_session_active": remote_session_active,
                "tracker_allowed": tracker_allowed,
                "shift_id": shift_id,
                "attendance_id": attendance_id,
                "project_name": project_name,
                "project_id": project_id,
                "clocked_out": clocked_out,
                "close_reason": close_reason,
                "auto_closed": auto_closed,
                "auto_close_reason": (
                    self._auto_close_reason(close_reason, closed_attendance_id)
                    if auto_closed
                    else None
                ),
                "auto_close_project_id": (
                    auto_close_project[0] or project_id if auto_closed else None
                ),
                "auto_close_project_name": (
                    auto_close_project[1] or project_name if auto_closed else None
                ),
            }
            logger.info(
                "MissingClockin: %s -> %s (shift_active=%s, attendance_active=%s)",
                old_state.value, new_state.value, shift_active, attendance_active,
            )
            self._notify(old_state, new_state, context)
            return self._state

    def set_retry_pending(self) -> None:
        """Called when the employee presses Retry on the banner."""
        with self._lock:
            if self._state not in (
                MCState.MISSING_CLOCKIN_PROMPTED,
                MCState.MISSING_CLOCKIN_RETRY_PENDING,
            ):
                return
            old = self._state
            self._state = MCState.MISSING_CLOCKIN_RETRY_PENDING
            self._notify(old, self._state, {})

    def mark_retry_failed(self) -> None:
        """Return to PROMPTED after a failed retry so Retry stays usable."""
        with self._lock:
            if self._state != MCState.MISSING_CLOCKIN_RETRY_PENDING:
                return
            old = self._state
            self._state = MCState.MISSING_CLOCKIN_PROMPTED
            self._notify(old, self._state, {})

    def set_opted_out(self, shift_id: str) -> None:
        """Persist an opt-out for one shift and move to OPTED_OUT."""
        with self._lock:
            record = OptOutRecord(
                shift_id=shift_id,
                opted_out_at_utc=datetime.now(timezone.utc).isoformat(),
            )
            self._opt_out = record
            self._save_opt_out(record)
            # An opt-out supersedes a plain dismissal: only one of the two can
            # keep the banner hidden, and the stronger one is the opt-out.
            self._dismissed = None
            self._remove_file(self._dismiss_path)
            old = self._state
            self._state = MCState.MISSING_CLOCKIN_OPTED_OUT
            logger.info("MissingClockin: User opted out for shift_id=%s", shift_id)
            self._notify(old, self._state, {"shift_id": shift_id})

    def set_dismissed(self, shift_id: str, snooze_minutes: int | None = None) -> None:
        """Hide the banner without declining to record.

        Used by the close (✕) button: the employee is on a break, in a meeting,
        or simply not clocked in yet and does not want a topmost window in the
        way. Nothing about recording changes — without a Clock-in there is
        nothing to record — and the flow stays reachable from the tray menu.

        With ``snooze_minutes`` the dismissal expires: the prompt comes back on
        its own once the window passes, so a ✕ during a long meeting cannot
        silently hide the reminder for the rest of the shift.
        """
        with self._lock:
            now = datetime.now(timezone.utc)
            until = (
                (now + timedelta(minutes=max(1, int(snooze_minutes)))).isoformat()
                if snooze_minutes is not None
                else None
            )
            record = DismissRecord(
                shift_id=shift_id,
                dismissed_at_utc=now.isoformat(),
                snooze_until_utc=until,
            )
            self._dismissed = record
            self._save_dismissed(record)
            old = self._state
            self._state = MCState.MISSING_CLOCKIN_DISMISSED
            logger.info(
                "MissingClockin: Banner dismissed for shift_id=%s (snooze_until=%s)",
                shift_id,
                until or "end-of-shift",
            )
            self._notify(old, self._state, {"shift_id": shift_id, "snooze_minutes": snooze_minutes})

    def clear_dismissed(self) -> None:
        """Forget the dismissal so the banner may be shown again."""
        with self._lock:
            self._dismissed = None
            self._remove_file(self._dismiss_path)

    def mark_auto_closed(
        self,
        attendance_id: str,
        reason: str = "away",
        *,
        project_id: str | None = None,
        project_name: str | None = None,
    ) -> None:
        """Record that the Desktop closed this attendance itself.

        Persisted because the Server may label the same clock-out as a normal
        employee clock-out, and the distinction has to survive a restart: an
        attendance closed by the away guard is not "I finished for the day".

        ``reason`` keeps the wording honest — ``"away"`` (the five-minute guard)
        or ``"quit"`` (the employee closed the application).
        """
        with self._lock:
            record = AutoCloseRecord(
                attendance_id=str(attendance_id),
                closed_at_utc=datetime.now(timezone.utc).isoformat(),
                reason=str(reason or "away").strip().casefold() or "away",
                project_id=str(project_id).strip() if project_id is not None and str(project_id).strip() else None,
                project_name=str(project_name).strip() if project_name is not None and str(project_name).strip() else None,
            )
            self._auto_closed = record
            self._save_auto_closed(record)

    def clear_auto_closed(self) -> None:
        """Drop the record once a new attendance starts or the shift ends."""
        with self._lock:
            self._auto_closed = None
            self._remove_file(self._auto_close_path)

    def reopen(self, shift_id: str | None = None) -> None:
        """Undo a dismissal and/or an opt-out so the prompt can come back.

        Called from the tray menu ("Clock-in — check again"). The state itself
        is recomputed from the next Server snapshot, so this only clears the
        local "stay quiet" records.
        """
        with self._lock:
            self.clear_opt_out()
            self.clear_dismissed()
            if shift_id is not None:
                logger.info("MissingClockin: Flow reopened by user (shift_id=%s)", shift_id)
            if self._state in (
                MCState.MISSING_CLOCKIN_OPTED_OUT,
                MCState.MISSING_CLOCKIN_DISMISSED,
            ):
                old = self._state
                self._state = MCState.MISSING_CLOCKIN_PROMPTED
                self._notify(old, self._state, {"shift_id": shift_id or ""})

    def mark_signal_sent(self, shift_id: str) -> None:
        """Record a successful signal POST to prevent duplicates."""
        with self._lock:
            record = MissingClockinSignalRecord(
                shift_id=shift_id,
                sent_at_utc=datetime.now(timezone.utc).isoformat(),
            )
            self._signal_record = record
            self._save_signal_record(record)

    def signal_already_sent(self, shift_id: str) -> bool:
        with self._lock:
            return self._signal_record is not None and self._signal_record.shift_id == shift_id

    def clear_opt_out(self) -> None:
        """Invalidate the opt-out when the shift changes or finishes."""
        with self._lock:
            self._opt_out = None
            self._remove_file(self._opt_out_path)

    def set_remote_active(
        self, attendance_id: str, project_name: str | None, started_at_utc: str
    ) -> None:
        with self._lock:
            self._remote_active = RemoteActiveRecord(
                attendance_id=attendance_id,
                project_name=project_name,
                started_at_utc=started_at_utc,
            )

    @property
    def remote_active_info(self) -> RemoteActiveRecord | None:
        with self._lock:
            return self._remote_active

    # ── Private ─────────────────────────────────────────────────────────────

    def _notify(
        self, old: MCState, new: MCState, context: dict
    ) -> None:
        if self._on_state_changed is None or old == new:
            return
        try:
            self._on_state_changed(old, new, context)
        except Exception:
            logger.exception("MissingClockin on_state_changed callback raised")

    def _compute_state(
        self,
        *,
        shift_active: bool,
        attendance_active: bool,
        tracker_allowed: bool,
        shift_id: str | None,
        attendance_id: str | None,
        project_name: str | None,
        clocked_out: bool = False,
        close_reason: str | None = None,
        closed_attendance_id: str | None = None,
        remote_session_active: bool = False,
        started_at_utc: str | None = None,
    ) -> MCState:
        """Resolve the state from one Server snapshot.

        ``tracker_allowed`` is accepted but is **not** a gate (decision 1a,
        2026-12-12): every remote session the Server opens is recorded, so a
        project whose ``Project.TrackerAllowed`` reads false gets the same card
        and the same Segments as any other. The parameter stays because the tray
        still reports the flag in the context it hands to the banner.

        A live remote session is decided **before** the shift window: the card
        describes that session, and the Desktop keeps recording it past the
        window's end (USER_GUIDE, remote recording). Gating it on
        ``shift_active`` left a night clock-in — and a session still open at
        17:01 — with no card at all (2026-12-14, decision §92).
        """
        if remote_session_active:
            # E16: the Server always wins over a local opt-out — and over a
            # dismissal, which was only ever "not now". A live remote session
            # also supersedes the record of an earlier automatic close.
            self.clear_dismissed()
            self.clear_auto_closed()
            if attendance_id:
                # The check-in time is the session's, not the banner's: a
                # session that has been open for five hours must not read as
                # "Duration: 00:00:20" just because the app was restarted.
                self._remote_active = RemoteActiveRecord(
                    attendance_id=attendance_id,
                    project_name=project_name,
                    started_at_utc=started_at_utc or datetime.now(timezone.utc).isoformat(),
                )
            return MCState.REMOTE_ACTIVE

        if not shift_active:
            if self._state in (
                MCState.MISSING_CLOCKIN_PROMPTED,
                MCState.MISSING_CLOCKIN_OPTED_OUT,
                MCState.MISSING_CLOCKIN_DISMISSED,
                MCState.MISSING_CLOCKIN_RETRY_PENDING,
            ):
                self.clear_opt_out()
                self.clear_dismissed()
                self.clear_auto_closed()
                return MCState.SHIFT_ENDED
            if self._state in (
                MCState.REMOTE_ACTIVE,
                MCState.TRACKING,
                MCState.NON_REMOTE_ACTIVE,
                MCState.CLOCKED_OUT,
                MCState.SHIFT_ENDED,
            ):
                return MCState.SHIFT_ENDED
            return MCState.IDLE

        if attendance_active:
            # An attendance is open, but the hub carries no remote session: an
            # on-site or mission clock-in. The Server counts that time and this
            # Desktop records none of it, so it must not claim to be "working
            # Remote" — and it must not ask for a clock-in either.
            self._remote_active = None
            return MCState.NON_REMOTE_ACTIVE

        # A clock-out of today's attendance ends the session; the shift window
        # may still be open, but asking for a clock-in now would be wrong.
        #
        # The exception is a close nobody asked for: the away guard closes an
        # attendance after the away grace period without input, and the Server closes one
        # when the machine disappears. In both cases the employee is still on
        # the clock for the rest of the shift, so the flow must stay alive —
        # otherwise they come back to a silent tray that records nothing.
        if clocked_out:
            self._remote_active = None
            if not self._is_auto_close(close_reason, closed_attendance_id):
                return MCState.CLOCKED_OUT

        if self._opt_out is not None and self._record_covers_shift(
            self._opt_out.shift_id, shift_id
        ):
            return MCState.MISSING_CLOCKIN_OPTED_OUT

        if self._dismissal_active(shift_id):
            return MCState.MISSING_CLOCKIN_DISMISSED

        if self._state == MCState.MISSING_CLOCKIN_RETRY_PENDING:
            return MCState.MISSING_CLOCKIN_RETRY_PENDING

        return MCState.MISSING_CLOCKIN_PROMPTED

    def _dismissal_active(self, shift_id: str | None) -> bool:
        """True while a dismissal (or an unexpired snooze) still applies.

        An expired snooze is dropped here so the prompt can come back on the
        very next evaluation, without a separate timer to keep in sync.
        """
        record = self._dismissed
        if record is None or not self._record_covers_shift(record.shift_id, shift_id):
            return False
        if not record.snooze_until_utc:
            return True
        try:
            until = datetime.fromisoformat(record.snooze_until_utc.replace("Z", "+00:00"))
        except (TypeError, ValueError):
            # An unreadable timestamp must not resurrect the banner silently.
            return True
        if until.tzinfo is None:
            until = until.replace(tzinfo=timezone.utc)
        if datetime.now(timezone.utc) < until:
            return True
        logger.info("MissingClockin: Snooze expired, prompt may return (shift_id=%s)", shift_id)
        self._dismissed = None
        self._remove_file(self._dismiss_path)
        return False

    def _load_opt_out(self) -> OptOutRecord | None:
        if not self._opt_out_path.exists():
            return None
        try:
            data = json.loads(self._opt_out_path.read_text(encoding="utf-8"))
            return OptOutRecord(
                shift_id=str(data["shiftId"]),
                opted_out_at_utc=str(data["optedOutAtUtc"]),
                reason=str(data.get("reason", "user_declined")),
            )
        except Exception as exc:
            logger.warning("Could not load opt_out_state: %s", exc)
            return None

    def _save_opt_out(self, record: OptOutRecord) -> None:
        try:
            self._opt_out_path.write_text(
                json.dumps(
                    {
                        "shiftId": record.shift_id,
                        "optedOutAtUtc": record.opted_out_at_utc,
                        "reason": record.reason,
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )
        except Exception as exc:
            logger.warning("Could not save opt_out_state: %s", exc)

    def _is_auto_close(
        self, close_reason: str | None, closed_attendance_id: str | None
    ) -> bool:
        """Whether this close was the system's, not the employee's.

        Two independent signals, because the Server does not always explain:
        the ``closeReason`` it sends, and the local record written when the
        Desktop's away guard performed the clock-out itself.
        """
        if is_auto_close_reason(close_reason):
            return True
        record = self._auto_closed
        if record is None or not closed_attendance_id:
            return False
        return record.attendance_id == str(closed_attendance_id)

    def _auto_close_reason(
        self, close_reason: str | None, closed_attendance_id: str | None
    ) -> str:
        """``"away"`` or ``"quit"`` — the wording the prompt will use.

        A ``closeReason`` from the Server only ever means "the system closed it",
        which the away guard explains; the local record is the only thing that
        can tell a quit apart from idleness.
        """
        record = self._auto_closed
        if record is not None and closed_attendance_id:
            if record.attendance_id == str(closed_attendance_id):
                return record.reason
        return "away"

    def _auto_close_project(
        self, closed_attendance_id: str | None
    ) -> tuple[str | None, str | None]:
        """Return ``(project_id, project_name)`` saved for this auto-close."""
        record = self._auto_closed
        if record is None:
            return (None, None)
        if closed_attendance_id and record.attendance_id != str(closed_attendance_id):
            return (None, None)
        return (record.project_id, record.project_name)

    @staticmethod
    def _record_covers_shift(record_shift_id: str, shift_id: str | None) -> bool:
        """Whether a local record still applies to the shift being evaluated.

        A record saved while the snapshot had no shift key is stored as
        ``"unknown"``; matching it against any shift keeps the prompt quiet
        instead of nagging again on the very next poll.
        """
        if shift_id is None:
            return False
        return record_shift_id == shift_id or record_shift_id == "unknown"

    def _load_auto_closed(self) -> AutoCloseRecord | None:
        if not self._auto_close_path.exists():
            return None
        try:
            data = json.loads(self._auto_close_path.read_text(encoding="utf-8"))
            return AutoCloseRecord(
                attendance_id=str(data["attendanceId"]),
                closed_at_utc=str(data["closedAtUtc"]),
                reason=str(data.get("reason") or "away"),
                project_id=str(data["projectId"]) if data.get("projectId") is not None else None,
                project_name=str(data["projectName"]) if data.get("projectName") is not None else None,
            )
        except Exception as exc:
            logger.warning("Could not load last_auto_clockout: %s", exc)
            return None

    def _save_auto_closed(self, record: AutoCloseRecord) -> None:
        try:
            self._auto_close_path.write_text(
                json.dumps(
                    {
                        "attendanceId": record.attendance_id,
                        "closedAtUtc": record.closed_at_utc,
                        "reason": record.reason,
                        "projectId": record.project_id,
                        "projectName": record.project_name,
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )
        except Exception as exc:
            logger.warning("Could not save last_auto_clockout: %s", exc)

    def _load_dismissed(self) -> DismissRecord | None:
        if not self._dismiss_path.exists():
            return None
        try:
            data = json.loads(self._dismiss_path.read_text(encoding="utf-8"))
            snooze_until = data.get("snoozeUntilUtc")
            return DismissRecord(
                shift_id=str(data["shiftId"]),
                dismissed_at_utc=str(data["dismissedAtUtc"]),
                snooze_until_utc=str(snooze_until) if snooze_until else None,
            )
        except Exception as exc:
            logger.warning("Could not load dismissed state: %s", exc)
            return None

    def _save_dismissed(self, record: DismissRecord) -> None:
        payload = {
            "shiftId": record.shift_id,
            "dismissedAtUtc": record.dismissed_at_utc,
        }
        if record.snooze_until_utc:
            payload["snoozeUntilUtc"] = record.snooze_until_utc
        try:
            self._dismiss_path.write_text(
                json.dumps(payload, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
        except Exception as exc:
            logger.warning("Could not save dismissed state: %s", exc)

    @staticmethod
    def _remove_file(path: Path) -> None:
        try:
            if path.exists():
                path.unlink()
        except OSError as exc:
            logger.warning("Could not remove %s: %s", path.name, exc)

    def _load_signal_record(self) -> MissingClockinSignalRecord | None:
        if not self._signal_path.exists():
            return None
        try:
            data = json.loads(self._signal_path.read_text(encoding="utf-8"))
            return MissingClockinSignalRecord(
                shift_id=str(data["shiftId"]),
                sent_at_utc=str(data["sentAtUtc"]),
            )
        except Exception:
            return None

    def _save_signal_record(self, record: MissingClockinSignalRecord) -> None:
        try:
            self._signal_path.write_text(
                json.dumps(
                    {"shiftId": record.shift_id, "sentAtUtc": record.sent_at_utc},
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )
        except Exception as exc:
            logger.warning("Could not save last_missing_clockin_signal: %s", exc)
