"""
Missing Clock-in State Machine — FR-04.3 & FR-05.1

States:
  IDLE                         → no active shift
  MISSING_CLOCKIN_PROMPTED     → shift active, no attendance, banner shown
  MISSING_CLOCKIN_OPTED_OUT    → employee declined recording for this shift
  MISSING_CLOCKIN_RETRY_PENDING → verifying after the Retry button
  REMOTE_ACTIVE                → attendance_active=True, tracking may start
  TRACKING                     → alias of REMOTE_ACTIVE (tracking in progress)
  CLOCKED_OUT                  → the attendance of this shift was clocked out today
  SHIFT_ENDED                  → the shift window has finished

Pure state machine: it never calls the Server and never draws UI. ``TrayApp``
feeds it authoritative Server values and performs the UI side effects.
"""

from __future__ import annotations

import json
import logging
import threading
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Callable

logger = logging.getLogger(__name__)


class MCState(str, Enum):
    IDLE = "IDLE"
    MISSING_CLOCKIN_PROMPTED = "MISSING_CLOCKIN_PROMPTED"
    MISSING_CLOCKIN_OPTED_OUT = "MISSING_CLOCKIN_OPTED_OUT"
    MISSING_CLOCKIN_RETRY_PENDING = "MISSING_CLOCKIN_RETRY_PENDING"
    REMOTE_ACTIVE = "REMOTE_ACTIVE"
    TRACKING = "TRACKING"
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
    ) -> None:
        self._lock = threading.RLock()
        self._state = MCState.IDLE
        self._opt_out_path = opt_out_path
        self._signal_path = signal_path
        self._on_state_changed = on_state_changed
        self._opt_out: OptOutRecord | None = self._load_opt_out()
        self._signal_record: MissingClockinSignalRecord | None = self._load_signal_record()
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
    ) -> MCState:
        """Recompute the state from one fresh Server snapshot.

        ``clocked_out`` says the Server reports today's attendance as closed.
        Without it a clock-out during an active shift looks exactly like a shift
        with no attendance at all, and the employee who just finished is asked to
        clock in again.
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
            )
            if new_state == old_state:
                return self._state
            self._state = new_state
            context = {
                "shift_active": shift_active,
                "attendance_active": attendance_active,
                "tracker_allowed": tracker_allowed,
                "shift_id": shift_id,
                "attendance_id": attendance_id,
                "project_name": project_name,
                "project_id": project_id,
                "clocked_out": clocked_out,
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
            old = self._state
            self._state = MCState.MISSING_CLOCKIN_OPTED_OUT
            logger.info("MissingClockin: User opted out for shift_id=%s", shift_id)
            self._notify(old, self._state, {"shift_id": shift_id})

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
            try:
                if self._opt_out_path.exists():
                    self._opt_out_path.unlink()
            except OSError as exc:
                logger.warning("Could not remove opt_out_state: %s", exc)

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
    ) -> MCState:
        if not shift_active:
            if self._state in (
                MCState.MISSING_CLOCKIN_PROMPTED,
                MCState.MISSING_CLOCKIN_OPTED_OUT,
                MCState.MISSING_CLOCKIN_RETRY_PENDING,
            ):
                self.clear_opt_out()
                return MCState.SHIFT_ENDED
            if self._state in (
                MCState.REMOTE_ACTIVE,
                MCState.TRACKING,
                MCState.CLOCKED_OUT,
                MCState.SHIFT_ENDED,
            ):
                return MCState.SHIFT_ENDED
            return MCState.IDLE

        if attendance_active:
            # E16: the Server always wins over a local opt-out.
            if attendance_id and project_name is not None:
                self._remote_active = RemoteActiveRecord(
                    attendance_id=attendance_id,
                    project_name=project_name,
                    started_at_utc=datetime.now(timezone.utc).isoformat(),
                )
            return MCState.REMOTE_ACTIVE

        # A clock-out of today's attendance ends the session; the shift window
        # may still be open, but asking for a clock-in now would be wrong.
        if clocked_out:
            self._remote_active = None
            return MCState.CLOCKED_OUT

        # E4: a restricted session has a different path; never show the banner.
        if not tracker_allowed:
            return MCState.IDLE

        if (
            self._opt_out is not None
            and shift_id is not None
            and self._opt_out.shift_id == shift_id
        ):
            return MCState.MISSING_CLOCKIN_OPTED_OUT

        if self._state == MCState.MISSING_CLOCKIN_RETRY_PENDING:
            return MCState.MISSING_CLOCKIN_RETRY_PENDING

        return MCState.MISSING_CLOCKIN_PROMPTED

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
