"""Unit tests for MissingClockinStateMachine — FR-04.3 & FR-05.1."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from time_tracker.core.missing_clockin_state import MCState, MissingClockinStateMachine


@pytest.fixture
def sm(tmp_path: Path) -> MissingClockinStateMachine:
    return MissingClockinStateMachine(
        opt_out_path=tmp_path / "opt_out_state.json",
        signal_path=tmp_path / "signal.json",
    )


class TestBasicTransitions:
    def test_idle_when_no_shift(self, sm: MissingClockinStateMachine) -> None:
        assert sm.evaluate(
            shift_active=False, attendance_active=False, tracker_allowed=True
        ) == MCState.IDLE

    def test_missing_clockin_when_shift_no_attendance(self, sm: MissingClockinStateMachine) -> None:
        assert sm.evaluate(
            shift_active=True,
            attendance_active=False,
            tracker_allowed=True,
            shift_id="2026-11-30",
        ) == MCState.MISSING_CLOCKIN_PROMPTED

    def test_remote_active_when_attendance(self, sm: MissingClockinStateMachine) -> None:
        assert sm.evaluate(
            shift_active=True,
            attendance_active=True,
            tracker_allowed=True,
            attendance_id="att-001",
            project_name="Project A",
        ) == MCState.REMOTE_ACTIVE

    def test_tracker_not_allowed_returns_idle(self, sm: MissingClockinStateMachine) -> None:
        # E4: trackerAllowed=False must never show the banner.
        assert sm.evaluate(
            shift_active=True, attendance_active=False, tracker_allowed=False
        ) == MCState.IDLE

    def test_shift_ended_clears_opt_out(self, sm: MissingClockinStateMachine) -> None:
        sm.evaluate(
            shift_active=True,
            attendance_active=False,
            tracker_allowed=True,
            shift_id="2026-11-30",
        )
        sm.set_opted_out("2026-11-30")
        assert sm.state == MCState.MISSING_CLOCKIN_OPTED_OUT
        assert sm.evaluate(
            shift_active=False,
            attendance_active=False,
            tracker_allowed=True,
            shift_id="2026-11-30",
        ) == MCState.SHIFT_ENDED
        assert sm._opt_out is None
        assert not sm._opt_out_path.exists()


class TestOptOut:
    def test_opt_out_persists_in_same_shift(self, sm: MissingClockinStateMachine) -> None:
        sm.evaluate(
            shift_active=True,
            attendance_active=False,
            tracker_allowed=True,
            shift_id="2026-11-30",
        )
        sm.set_opted_out("2026-11-30")
        assert sm.evaluate(
            shift_active=True,
            attendance_active=False,
            tracker_allowed=True,
            shift_id="2026-11-30",
        ) == MCState.MISSING_CLOCKIN_OPTED_OUT

    def test_opt_out_different_shift_shows_banner(self, sm: MissingClockinStateMachine) -> None:
        sm.set_opted_out("2026-11-29")
        assert sm.evaluate(
            shift_active=True,
            attendance_active=False,
            tracker_allowed=True,
            shift_id="2026-11-30",
        ) == MCState.MISSING_CLOCKIN_PROMPTED

    def test_server_wins_over_opt_out(self, sm: MissingClockinStateMachine) -> None:
        # E16: an authoritative clock-in overrides a local opt-out.
        sm.set_opted_out("2026-11-30")
        assert sm.evaluate(
            shift_active=True,
            attendance_active=True,
            tracker_allowed=True,
            shift_id="2026-11-30",
            attendance_id="att-002",
        ) == MCState.REMOTE_ACTIVE

    def test_opt_out_saved_to_disk(self, sm: MissingClockinStateMachine, tmp_path: Path) -> None:
        sm.set_opted_out("2026-11-30")
        path = tmp_path / "opt_out_state.json"
        assert path.exists()
        data = json.loads(path.read_text(encoding="utf-8"))
        assert data["shiftId"] == "2026-11-30"
        assert data["reason"] == "user_declined"

    def test_opt_out_loaded_from_disk(self, tmp_path: Path) -> None:
        path = tmp_path / "opt_out_state.json"
        path.write_text(
            json.dumps({
                "shiftId": "2026-11-30",
                "optedOutAtUtc": "2026-11-30T09:00:00Z",
                "reason": "user_declined",
            }),
            encoding="utf-8",
        )
        sm = MissingClockinStateMachine(path, tmp_path / "sig.json")
        assert sm.evaluate(
            shift_active=True,
            attendance_active=False,
            tracker_allowed=True,
            shift_id="2026-11-30",
        ) == MCState.MISSING_CLOCKIN_OPTED_OUT


class TestSignalIdempotency:
    def test_signal_not_sent_twice(self, sm: MissingClockinStateMachine) -> None:
        assert not sm.signal_already_sent("2026-11-30")
        sm.mark_signal_sent("2026-11-30")
        assert sm.signal_already_sent("2026-11-30")

    def test_signal_different_shift(self, sm: MissingClockinStateMachine) -> None:
        sm.mark_signal_sent("2026-11-29")
        assert not sm.signal_already_sent("2026-11-30")

    def test_signal_record_persisted(self, sm: MissingClockinStateMachine) -> None:
        sm.mark_signal_sent("2026-11-30")
        assert json.loads(sm._signal_path.read_text(encoding="utf-8"))["shiftId"] == "2026-11-30"


class TestRetryPending:
    def test_retry_pending_set(self, sm: MissingClockinStateMachine) -> None:
        sm.evaluate(
            shift_active=True, attendance_active=False, tracker_allowed=True, shift_id="x"
        )
        sm.set_retry_pending()
        assert sm.state == MCState.MISSING_CLOCKIN_RETRY_PENDING

    def test_retry_pending_only_from_prompted(self, sm: MissingClockinStateMachine) -> None:
        sm.evaluate(shift_active=False, attendance_active=False, tracker_allowed=True)
        sm.set_retry_pending()
        assert sm.state == MCState.IDLE

    def test_retry_pending_survives_evaluate(self, sm: MissingClockinStateMachine) -> None:
        sm.evaluate(
            shift_active=True, attendance_active=False, tracker_allowed=True, shift_id="x"
        )
        sm.set_retry_pending()
        assert sm.evaluate(
            shift_active=True, attendance_active=False, tracker_allowed=True, shift_id="x"
        ) == MCState.MISSING_CLOCKIN_RETRY_PENDING

    def test_retry_failed_restores_prompted(self, sm: MissingClockinStateMachine) -> None:
        sm.evaluate(
            shift_active=True, attendance_active=False, tracker_allowed=True, shift_id="x"
        )
        sm.set_retry_pending()
        sm.mark_retry_failed()
        assert sm.state == MCState.MISSING_CLOCKIN_PROMPTED

    def test_state_change_callback(self, tmp_path: Path) -> None:
        transitions: list[tuple[MCState, MCState]] = []
        sm = MissingClockinStateMachine(
            tmp_path / "opt.json",
            tmp_path / "sig.json",
            on_state_changed=lambda old, new, _ctx: transitions.append((old, new)),
        )
        sm.evaluate(
            shift_active=True, attendance_active=False, tracker_allowed=True, shift_id="x"
        )
        sm.set_opted_out("x")
        assert transitions == [
            (MCState.IDLE, MCState.MISSING_CLOCKIN_PROMPTED),
            (MCState.MISSING_CLOCKIN_PROMPTED, MCState.MISSING_CLOCKIN_OPTED_OUT),
        ]
