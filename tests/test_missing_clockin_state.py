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
            remote_session_active=True,
            tracker_allowed=True,
            attendance_id="att-001",
            project_name="Project A",
        ) == MCState.REMOTE_ACTIVE

    def test_remote_clock_in_outside_shift_still_shows_the_card(
        self, sm: MissingClockinStateMachine
    ) -> None:
        """A 00:17 clock-in needs the same card as one at 10:17 (§92).

        The shift window gates the *missing clock-in prompt*, not the card
        that confirms the Server opened a remote session. Recording follows
        the session, so the confirmation must follow it too.
        """
        assert sm.evaluate(
            shift_active=False,
            attendance_active=True,
            remote_session_active=True,
            tracker_allowed=True,
            attendance_id="att-night",
            project_name="ai model",
            started_at_utc="2026-12-13T22:17:00+00:00",
        ) == MCState.REMOTE_ACTIVE
        info = sm.remote_active_info
        assert info is not None
        assert info.attendance_id == "att-night"
        assert info.started_at_utc == "2026-12-13T22:17:00+00:00"

    def test_remote_session_outlives_the_shift_window(
        self, sm: MissingClockinStateMachine
    ) -> None:
        """At 17:01 an open session is still open: keep its card (§92)."""
        sm.evaluate(
            shift_active=True,
            attendance_active=True,
            remote_session_active=True,
            tracker_allowed=True,
            attendance_id="att-late",
            project_name="ai model",
        )
        assert sm.evaluate(
            shift_active=False,
            attendance_active=True,
            remote_session_active=True,
            tracker_allowed=True,
            attendance_id="att-late",
            project_name="ai model",
        ) == MCState.REMOTE_ACTIVE
        # Closing it *after* the window ends is what finishes the flow.
        assert sm.evaluate(
            shift_active=False,
            attendance_active=False,
            remote_session_active=False,
            tracker_allowed=True,
        ) == MCState.SHIFT_ENDED

    def test_on_site_clock_in_outside_shift_stays_silent(
        self, sm: MissingClockinStateMachine
    ) -> None:
        """No remote session, no shift: no green card and no prompt."""
        assert sm.evaluate(
            shift_active=False,
            attendance_active=True,
            remote_session_active=False,
            tracker_allowed=True,
            attendance_id="att-onsite-night",
        ) == MCState.IDLE
        assert sm.remote_active_info is None

    def test_on_site_attendance_is_not_remote_active(
        self, sm: MissingClockinStateMachine
    ) -> None:
        """An on-site clock-in is an attendance, not a remote session.

        ``/state`` answers CLOCKED_IN for every kind of session, so an on-site
        clock-in used to paint the green "You are now working Remote" banner
        while nothing was recorded. It must be silent instead: no banner, and no
        clock-in prompt either — the employee did clock in.
        """
        assert sm.evaluate(
            shift_active=True,
            attendance_active=True,
            remote_session_active=False,
            tracker_allowed=True,
            attendance_id="att-onsite",
            project_name="AI TEAM",
        ) == MCState.NON_REMOTE_ACTIVE
        assert sm.remote_active_info is None, "nothing to show as a remote session"

    def test_switching_to_on_site_drops_the_remote_record(
        self, sm: MissingClockinStateMachine
    ) -> None:
        """Switching to an on-site project must not leave a stale remote banner."""
        sm.evaluate(
            shift_active=True,
            attendance_active=True,
            remote_session_active=True,
            tracker_allowed=True,
            attendance_id="att-remote",
            project_name="ai model",
        )
        assert sm.remote_active_info is not None

        assert sm.evaluate(
            shift_active=True,
            attendance_active=True,
            remote_session_active=False,
            tracker_allowed=True,
            attendance_id="att-onsite",
        ) == MCState.NON_REMOTE_ACTIVE
        assert sm.remote_active_info is None

    def test_remote_record_keeps_the_session_check_in(self, sm: MissingClockinStateMachine) -> None:
        """The banner's duration must measure the session, not the banner."""
        sm.evaluate(
            shift_active=True,
            attendance_active=True,
            remote_session_active=True,
            tracker_allowed=True,
            attendance_id="att-001",
            project_name="Project A",
            started_at_utc="2026-12-07T07:49:00+00:00",
        )
        info = sm.remote_active_info
        assert info is not None
        assert info.started_at_utc == "2026-12-07T07:49:00+00:00"

    def test_remote_record_without_a_project_name_still_exists(
        self, sm: MissingClockinStateMachine
    ) -> None:
        # A SessionChanged with projectName:null must not lose the session: the
        # tray resolves the name from the project cache instead of printing
        # "Project: None".
        sm.evaluate(
            shift_active=True,
            attendance_active=True,
            remote_session_active=True,
            tracker_allowed=True,
            attendance_id="att-137",
            started_at_utc="2026-12-07T07:49:00+00:00",
        )
        info = sm.remote_active_info
        assert info is not None
        assert info.attendance_id == "att-137"
        assert info.project_name is None

    def test_tracker_not_allowed_still_prompts(self, sm: MissingClockinStateMachine) -> None:
        # Decision 1a (2026-12-12): trackerAllowed is no longer a gate, so a
        # shift with no attendance asks for the clock-in on every project.
        assert sm.evaluate(
            shift_active=True, attendance_active=False, tracker_allowed=False
        ) == MCState.MISSING_CLOCKIN_PROMPTED

    def test_a_blocked_project_claims_remote_work_like_any_other(
        self, sm: MissingClockinStateMachine
    ) -> None:
        """Decision 1a: every remote session is recorded, so it shows the card.

        This reverses the 2026-12-12 rule that hid the card when
        ``Project.TrackerAllowed`` read false: the Desktop now records the
        session, so the green card is no longer a promise it breaks.
        """
        assert sm.evaluate(
            shift_active=True,
            attendance_active=True,
            remote_session_active=True,
            tracker_allowed=False,
            attendance_id="att-139",
            project_name="ERP Project",
        ) == MCState.REMOTE_ACTIVE
        info = sm.remote_active_info
        assert info is not None, "a recorded session has something to show"
        assert info.attendance_id == "att-139"
        assert info.project_name == "ERP Project"

    def test_switching_to_a_blocked_project_keeps_the_remote_record(
        self, sm: MissingClockinStateMachine
    ) -> None:
        """Decision 1a: the card follows the session across a project switch."""
        assert sm.evaluate(
            shift_active=True,
            attendance_active=True,
            remote_session_active=True,
            tracker_allowed=True,
            attendance_id="att-137",
            project_name="ai model",
        ) == MCState.REMOTE_ACTIVE
        assert sm.remote_active_info is not None

        assert sm.evaluate(
            shift_active=True,
            attendance_active=True,
            remote_session_active=True,
            tracker_allowed=False,
            attendance_id="att-139",
            project_name="ERP Project",
        ) == MCState.REMOTE_ACTIVE
        info = sm.remote_active_info
        assert info is not None
        assert info.attendance_id == "att-139"
        assert info.project_name == "ERP Project"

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
            remote_session_active=True,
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


class TestDismiss:
    """The ✕ button hides the prompt without declining to record."""

    def test_dismiss_hides_banner_for_the_shift(self, sm: MissingClockinStateMachine) -> None:
        sm.evaluate(
            shift_active=True, attendance_active=False, tracker_allowed=True, shift_id="s1"
        )
        sm.set_dismissed("s1")
        assert sm.state == MCState.MISSING_CLOCKIN_DISMISSED
        # The next poll must not bring the banner back.
        assert sm.evaluate(
            shift_active=True, attendance_active=False, tracker_allowed=True, shift_id="s1"
        ) == MCState.MISSING_CLOCKIN_DISMISSED

    def test_dismiss_saved_to_disk(self, sm: MissingClockinStateMachine) -> None:
        sm.set_dismissed("s1")
        assert sm._dismiss_path.exists()
        data = json.loads(sm._dismiss_path.read_text(encoding="utf-8"))
        assert data["shiftId"] == "s1"
        assert data["dismissedAtUtc"]

    def test_dismiss_survives_restart(self, tmp_path: Path) -> None:
        path = tmp_path / "opt.json"
        MissingClockinStateMachine(path, tmp_path / "sig.json").set_dismissed("s1")
        restarted = MissingClockinStateMachine(path, tmp_path / "sig.json")
        assert restarted.evaluate(
            shift_active=True, attendance_active=False, tracker_allowed=True, shift_id="s1"
        ) == MCState.MISSING_CLOCKIN_DISMISSED

    def test_clock_in_clears_dismissal(self, sm: MissingClockinStateMachine) -> None:
        # "Not now" must not outlive the clock-in it was waiting for.
        sm.set_dismissed("s1")
        assert sm.evaluate(
            shift_active=True,
            attendance_active=True,
            remote_session_active=True,
            tracker_allowed=True,
            shift_id="s1",
            attendance_id="att-1",
            project_name="P",
        ) == MCState.REMOTE_ACTIVE
        assert not sm._dismiss_path.exists()
        assert sm.evaluate(
            shift_active=True, attendance_active=False, tracker_allowed=True, shift_id="s1"
        ) == MCState.MISSING_CLOCKIN_PROMPTED

    def test_shift_end_clears_dismissal(self, sm: MissingClockinStateMachine) -> None:
        sm.evaluate(
            shift_active=True, attendance_active=False, tracker_allowed=True, shift_id="s1"
        )
        sm.set_dismissed("s1")
        assert sm.evaluate(
            shift_active=False, attendance_active=False, tracker_allowed=True, shift_id="s1"
        ) == MCState.SHIFT_ENDED
        assert not sm._dismiss_path.exists()

    def test_opt_out_supersedes_dismissal(self, sm: MissingClockinStateMachine) -> None:
        sm.set_dismissed("s1")
        sm.set_opted_out("s1")
        assert sm.state == MCState.MISSING_CLOCKIN_OPTED_OUT
        assert not sm._dismiss_path.exists()

    def test_reopen_restores_prompted(self, sm: MissingClockinStateMachine) -> None:
        # The tray menu must always be able to bring the flow back.
        sm.evaluate(
            shift_active=True, attendance_active=False, tracker_allowed=True, shift_id="s1"
        )
        sm.set_dismissed("s1")
        sm.reopen("s1")
        assert sm.state == MCState.MISSING_CLOCKIN_PROMPTED
        assert not sm._dismiss_path.exists()

    def test_reopen_undoes_opt_out(self, sm: MissingClockinStateMachine) -> None:
        sm.set_opted_out("s1")
        sm.reopen("s1")
        assert sm.state == MCState.MISSING_CLOCKIN_PROMPTED
        assert not sm._opt_out_path.exists()
        assert sm.evaluate(
            shift_active=True, attendance_active=False, tracker_allowed=True, shift_id="s1"
        ) == MCState.MISSING_CLOCKIN_PROMPTED

    def test_unknown_shift_record_keeps_banner_hidden(
        self, sm: MissingClockinStateMachine
    ) -> None:
        # The snapshot may carry no shift key when the employee dismisses; the
        # prompt must not reappear on the next poll just because the key is now
        # available.
        sm.set_dismissed("unknown")
        assert sm.evaluate(
            shift_active=True, attendance_active=False, tracker_allowed=True, shift_id="s1"
        ) == MCState.MISSING_CLOCKIN_DISMISSED


class TestSnooze:
    """✕ hides the prompt for 30 minutes, not for the rest of the shift."""

    def test_snooze_still_hidden_inside_the_window(
        self, sm: MissingClockinStateMachine
    ) -> None:
        sm.evaluate(
            shift_active=True, attendance_active=False, tracker_allowed=True, shift_id="s1"
        )
        sm.set_dismissed("s1", snooze_minutes=30)
        assert sm.evaluate(
            shift_active=True, attendance_active=False, tracker_allowed=True, shift_id="s1"
        ) == MCState.MISSING_CLOCKIN_DISMISSED

    def test_snooze_until_is_persisted(self, sm: MissingClockinStateMachine) -> None:
        sm.set_dismissed("s1", snooze_minutes=30)
        data = json.loads(sm._dismiss_path.read_text(encoding="utf-8"))
        assert data["snoozeUntilUtc"]

    def test_permanent_dismissal_has_no_snooze_field(
        self, sm: MissingClockinStateMachine
    ) -> None:
        sm.set_dismissed("s1")
        data = json.loads(sm._dismiss_path.read_text(encoding="utf-8"))
        assert "snoozeUntilUtc" not in data

    def test_expired_snooze_brings_the_prompt_back(self, tmp_path: Path) -> None:
        path = tmp_path / "dismissed.json"
        path.write_text(
            json.dumps(
                {
                    "shiftId": "s1",
                    "dismissedAtUtc": "2026-12-07T08:00:00+00:00",
                    "snoozeUntilUtc": "2026-12-07T08:30:00+00:00",
                }
            ),
            encoding="utf-8",
        )
        machine = MissingClockinStateMachine(
            tmp_path / "opt.json", tmp_path / "sig.json", dismiss_path=path
        )
        assert machine.evaluate(
            shift_active=True, attendance_active=False, tracker_allowed=True, shift_id="s1"
        ) == MCState.MISSING_CLOCKIN_PROMPTED
        # The stale record must be dropped, not left to expire again.
        assert not path.exists()

    def test_unreadable_snooze_stays_hidden(self, tmp_path: Path) -> None:
        path = tmp_path / "dismissed.json"
        path.write_text(
            json.dumps(
                {
                    "shiftId": "s1",
                    "dismissedAtUtc": "2026-12-07T08:00:00+00:00",
                    "snoozeUntilUtc": "not-a-timestamp",
                }
            ),
            encoding="utf-8",
        )
        machine = MissingClockinStateMachine(
            tmp_path / "opt.json", tmp_path / "sig.json", dismiss_path=path
        )
        assert machine.evaluate(
            shift_active=True, attendance_active=False, tracker_allowed=True, shift_id="s1"
        ) == MCState.MISSING_CLOCKIN_DISMISSED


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


class TestAutomaticClose:
    """A close the employee did not ask for must not silence the prompt.

    FR-08: the away guard closes an attendance after five minutes without
    input, and the Server closes one when the machine disappears. Either way the
    shift is still running with no attendance — the exact state the banner
    exists for. Only an employee clock-out (or the Server's end-of-day close)
    ends the flow.
    """

    def test_employee_clock_out_stays_silent(self, sm: MissingClockinStateMachine) -> None:
        assert sm.evaluate(
            shift_active=True,
            attendance_active=False,
            tracker_allowed=True,
            shift_id="2026-12-07",
            clocked_out=True,
            close_reason="employeeClockOut",
            closed_attendance_id="900",
        ) == MCState.CLOCKED_OUT

    @pytest.mark.parametrize("reason", ["autoClockOut", "auto_clock_out", "AUTO-CLOCK-OUT"])
    def test_server_auto_close_asks_again(
        self, sm: MissingClockinStateMachine, reason: str
    ) -> None:
        assert sm.evaluate(
            shift_active=True,
            attendance_active=False,
            tracker_allowed=True,
            shift_id="2026-12-07",
            clocked_out=True,
            close_reason=reason,
            closed_attendance_id="900",
        ) == MCState.MISSING_CLOCKIN_PROMPTED

    def test_day_final_close_stays_silent(self, sm: MissingClockinStateMachine) -> None:
        # ``missedClockOut`` is the end-of-day close: the day is over, so
        # asking for a clock-in would be wrong.
        assert sm.evaluate(
            shift_active=True,
            attendance_active=False,
            tracker_allowed=True,
            shift_id="2026-12-07",
            clocked_out=True,
            close_reason="missedClockOut",
            closed_attendance_id="900",
        ) == MCState.CLOCKED_OUT

    def test_desktop_auto_close_is_remembered_without_a_reason(
        self, sm: MissingClockinStateMachine
    ) -> None:
        # The Desktop calls the same clock-out endpoint as the phone, so the
        # Server may label it as an employee clock-out. The local record keeps
        # the distinction.
        sm.mark_auto_closed("900")
        assert sm.evaluate(
            shift_active=True,
            attendance_active=False,
            tracker_allowed=True,
            shift_id="2026-12-07",
            clocked_out=True,
            close_reason=None,
            closed_attendance_id="900",
        ) == MCState.MISSING_CLOCKIN_PROMPTED
        assert (sm._auto_close_path).exists()

    def test_auto_close_record_does_not_leak_to_another_attendance(
        self, sm: MissingClockinStateMachine
    ) -> None:
        sm.mark_auto_closed("900")
        assert sm.evaluate(
            shift_active=True,
            attendance_active=False,
            tracker_allowed=True,
            shift_id="2026-12-07",
            clocked_out=True,
            close_reason="employeeClockOut",
            closed_attendance_id="901",
        ) == MCState.CLOCKED_OUT

    def test_auto_close_marks_the_transition_context(
        self, tmp_path: Path
    ) -> None:
        contexts: list[dict] = []
        sm = MissingClockinStateMachine(
            tmp_path / "opt.json",
            tmp_path / "sig.json",
            on_state_changed=lambda _old, _new, ctx: contexts.append(ctx),
        )
        sm.evaluate(
            shift_active=True,
            attendance_active=False,
            tracker_allowed=True,
            shift_id="2026-12-07",
            clocked_out=True,
            close_reason="autoClockOut",
            closed_attendance_id="900",
        )
        assert contexts[-1]["auto_closed"] is True

    def test_a_new_clock_in_clears_the_auto_close_record(
        self, sm: MissingClockinStateMachine
    ) -> None:
        sm.mark_auto_closed("900")
        sm.evaluate(
            shift_active=True,
            attendance_active=True,
            remote_session_active=True,
            tracker_allowed=True,
            shift_id="2026-12-07",
            attendance_id="901",
            project_name="Project A",
        )
        assert sm._auto_closed is None
        assert not sm._auto_close_path.exists()

    def test_shift_end_clears_the_auto_close_record(
        self, sm: MissingClockinStateMachine
    ) -> None:
        sm.evaluate(
            shift_active=True,
            attendance_active=False,
            tracker_allowed=True,
            shift_id="2026-12-07",
            clocked_out=True,
            close_reason="autoClockOut",
            closed_attendance_id="900",
        )
        sm.mark_auto_closed("900")
        assert sm.evaluate(
            shift_active=False,
            attendance_active=False,
            tracker_allowed=True,
            shift_id="2026-12-07",
        ) == MCState.SHIFT_ENDED
        assert sm._auto_closed is None

    def test_a_dismissal_still_hides_the_prompt_after_an_auto_close(
        self, sm: MissingClockinStateMachine
    ) -> None:
        sm.evaluate(
            shift_active=True,
            attendance_active=False,
            tracker_allowed=True,
            shift_id="2026-12-07",
            clocked_out=True,
            close_reason="autoClockOut",
            closed_attendance_id="900",
        )
        sm.set_dismissed("2026-12-07")
        assert sm.evaluate(
            shift_active=True,
            attendance_active=False,
            tracker_allowed=True,
            shift_id="2026-12-07",
            clocked_out=True,
            close_reason="autoClockOut",
            closed_attendance_id="900",
        ) == MCState.MISSING_CLOCKIN_DISMISSED

    def test_a_quit_close_is_explained_as_a_quit(self, tmp_path: Path) -> None:
        """The prompt must not tell someone who quit that they were idle.

        ``closeReason`` from the Server only says "the system closed it"; the
        local record is the only thing that knows the employee closed the app.
        """
        contexts: list[dict] = []
        sm = MissingClockinStateMachine(
            tmp_path / "opt.json",
            tmp_path / "sig.json",
            on_state_changed=lambda _old, _new, ctx: contexts.append(ctx),
        )
        sm.mark_auto_closed("137", reason="quit")

        sm.evaluate(
            shift_active=True,
            attendance_active=False,
            tracker_allowed=True,
            shift_id="2026-12-07",
            clocked_out=True,
            close_reason="employeeClockOut",
            closed_attendance_id="137",
        )

        assert sm.state == MCState.MISSING_CLOCKIN_PROMPTED
        assert contexts[-1]["auto_closed"] is True
        assert contexts[-1]["auto_close_reason"] == "quit"

    def test_the_away_guard_close_keeps_the_away_wording(self, tmp_path: Path) -> None:
        contexts: list[dict] = []
        sm = MissingClockinStateMachine(
            tmp_path / "opt.json",
            tmp_path / "sig.json",
            on_state_changed=lambda _old, _new, ctx: contexts.append(ctx),
        )
        sm.mark_auto_closed("137")

        sm.evaluate(
            shift_active=True,
            attendance_active=False,
            tracker_allowed=True,
            shift_id="2026-12-07",
            clocked_out=True,
            close_reason="employeeClockOut",
            closed_attendance_id="137",
        )

        assert contexts[-1]["auto_close_reason"] == "away"

    def test_the_close_reason_survives_a_restart(self, tmp_path: Path) -> None:
        path = tmp_path / "opt.json"
        MissingClockinStateMachine(path, tmp_path / "sig.json").mark_auto_closed(
            "137", reason="quit"
        )

        restarted = MissingClockinStateMachine(path, tmp_path / "sig.json")

        assert restarted._auto_closed is not None
        assert restarted._auto_closed.reason == "quit"
