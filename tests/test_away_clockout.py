"""Away clock-out — FR-08 (desktop side).

The employee clocks in on the mobile. The Desktop is the only device that can
see the machine being abandoned, so it is the one that closes the attendance
after the away grace (ten minutes) — through the same endpoint the phone uses.
"""

from __future__ import annotations

import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from time_tracker.core.away_clockout import (
    AUTO_CLOCKOUT_GRACE_SECONDS,
    AUTO_CLOCKOUT_MAX_ATTEMPTS,
    AUTO_CLOCKOUT_REASON,
    AwayClockOutGuard,
    AwaySnapshot,
)
from time_tracker.core.config import Config
from time_tracker.core.database import Database
from time_tracker.core.tracker import ActivityTracker
from time_tracker.localization.i18n import t
from time_tracker.system import tts_api
from time_tracker.ui import tray as tray_module
from time_tracker.ui.tray import TrayApp

BASE = 1_000_000.0
#: The grace period under test. Pinned to ten minutes in one place; every
#: other case is written relative to it, so a later change is one number.
GRACE = AUTO_CLOCKOUT_GRACE_SECONDS


def _snap(
    idle: float,
    *,
    now: float = BASE,
    locked: bool = False,
    clocked_in: bool = True,
    attendance_id: str | None = "900",
    started: float | None = None,
) -> AwaySnapshot:
    # Unless a test says otherwise the attendance already existed an hour ago,
    # so OS idle time is free to count from before it.
    started_wall = (now - 3600.0) if started is None else started
    return AwaySnapshot(
        clocked_in=clocked_in,
        attendance_id=attendance_id,
        idle_seconds=idle,
        workstation_locked=locked,
        now_wall=now,
        attendance_started_wall=started_wall,
    )


class TestAwayGuard:
    def test_grace_period_is_ten_minutes(self) -> None:
        # The owner asked for ten on 2026-12-09; it used to be five.
        assert AUTO_CLOCKOUT_GRACE_SECONDS == 600
        assert AUTO_CLOCKOUT_REASON == "Auto clock-out: no activity on the Desktop for 10 minutes"

    def test_does_not_fire_before_the_grace_period(self) -> None:
        guard = AwayClockOutGuard()
        assert guard.observe(_snap(0)) is False
        # Five minutes used to close the session; nine and a half no longer do.
        assert guard.observe(_snap(300)) is False
        assert guard.observe(_snap(GRACE - 1)) is False
        assert guard.away_seconds == GRACE - 1

    def test_fires_at_the_grace_period_exactly_once(self) -> None:
        guard = AwayClockOutGuard()
        assert guard.observe(_snap(GRACE)) is True
        # The clock-out is still in flight; a second tick must not send another.
        assert guard.observe(_snap(GRACE + 5)) is False
        assert guard.observe(_snap(GRACE * 2)) is False

    def test_a_lock_is_measured_from_the_lock_not_from_the_idle_floor(self) -> None:
        # Windows forces idle to ~30 min while locked; measuring from that value
        # would close the session the instant the employee pressed Win+L.
        guard = AwayClockOutGuard()
        assert guard.observe(_snap(1800, locked=True, now=BASE)) is False
        assert guard.observe(_snap(1800, locked=True, now=BASE + GRACE - 1)) is False
        assert guard.observe(_snap(1800, locked=True, now=BASE + GRACE)) is True

    def test_returning_resets_the_away_time(self) -> None:
        guard = AwayClockOutGuard()
        assert guard.observe(_snap(GRACE - 10)) is False
        assert guard.observe(_snap(0)) is False
        assert guard.away_seconds == 0
        assert guard.observe(_snap(GRACE - 1)) is False

    def test_not_clocked_in_never_fires(self) -> None:
        guard = AwayClockOutGuard()
        assert guard.observe(_snap(9000, clocked_in=False)) is False
        assert guard.away_seconds == 0

    def test_a_new_attendance_can_fire_again(self) -> None:
        guard = AwayClockOutGuard()
        assert guard.observe(_snap(GRACE, attendance_id="900")) is True
        assert guard.observe(_snap(GRACE, attendance_id="901")) is True

    def test_a_new_attendance_does_not_inherit_the_previous_gap(self) -> None:
        # Clocking in again after lunch must not look like a four-hour absence
        # just because the guard had not been observed since the last close.
        guard = AwayClockOutGuard()
        assert guard.observe(_snap(GRACE, attendance_id="900", now=BASE)) is True
        assert guard.observe(_snap(0, attendance_id="901", now=BASE + 7200)) is False
        assert guard.away_seconds == 0

    def test_allow_retry_lets_a_failed_attempt_through(self) -> None:
        guard = AwayClockOutGuard()
        assert guard.observe(_snap(GRACE)) is True
        guard.allow_retry()
        assert guard.observe(_snap(GRACE + 60)) is True

    def test_a_sleep_gap_counts_as_away_time(self) -> None:
        # While the machine is suspended the watch thread does not run, so the
        # gap between two observations is the only evidence of the absence.
        guard = AwayClockOutGuard()
        assert guard.observe(_snap(0, now=BASE)) is False
        # A five-minute sleep is shorter than the grace: nothing is closed.
        assert guard.observe(_snap(5, now=BASE + 300)) is False
        assert guard.observe(_snap(5, now=BASE + 300 + GRACE)) is True

    def test_unlocking_after_a_failed_close_is_not_a_new_absence(self) -> None:
        # A long lock that failed to close must not be re-read as "the machine
        # slept" the moment the employee unlocks and starts typing again.
        guard = AwayClockOutGuard()
        assert guard.observe(_snap(0, now=BASE)) is False
        assert guard.observe(_snap(1800, locked=True, now=BASE + 5)) is False
        assert guard.observe(_snap(1800, locked=True, now=BASE + GRACE + 10)) is True
        guard.allow_retry()
        assert guard.observe(_snap(0, locked=False, now=BASE + GRACE + 15)) is False
        assert guard.away_seconds == 0

    def test_reset_forgets_everything(self) -> None:
        guard = AwayClockOutGuard()
        assert guard.observe(_snap(GRACE)) is True
        guard.reset()
        assert guard.observe(_snap(0)) is False

    def test_note_present_restarts_the_timer_but_keeps_the_close(self) -> None:
        guard = AwayClockOutGuard()
        assert guard.observe(_snap(GRACE)) is True
        guard.note_present()
        assert guard.away_seconds == 0
        # The attendance was already reported: still no second clock-out.
        assert guard.observe(_snap(GRACE + 100)) is False

    def test_a_new_attendance_cannot_be_closed_before_it_existed(self) -> None:
        # Field report 2026-12-14: the employee clocked in from the phone while
        # the PC had been untouched for 38 minutes; the guard closed attendance
        # 188 two seconds after it opened. Idle time that predates the clock-in
        # must not count as away time for the new session.
        guard = AwayClockOutGuard()
        assert guard.observe(_snap(2311, now=BASE, attendance_id="188", started=BASE - 2)) is False
        assert guard.away_seconds == 2
        assert (
            guard.observe(_snap(2316, now=BASE + 5, attendance_id="188", started=BASE - 2))
            is False
        )
        # Ten minutes after the clock-in with no input, it closes normally.
        assert (
            guard.observe(
                _snap(2311 + GRACE, now=BASE - 2 + GRACE, attendance_id="188", started=BASE - 2)
            )
            is True
        )

    def test_missing_start_time_falls_back_to_the_first_observation(self) -> None:
        # No checkInUtc from the Server: still never close on the very first
        # tick from idle time accumulated before the clock-in.
        guard = AwayClockOutGuard()
        first = AwaySnapshot(
            clocked_in=True,
            attendance_id="900",
            idle_seconds=GRACE + 100,
            workstation_locked=False,
            now_wall=BASE,
        )
        assert guard.observe(first) is False
        assert guard.away_seconds == 0
        later = AwaySnapshot(
            clocked_in=True,
            attendance_id="900",
            idle_seconds=GRACE + 100 + GRACE,
            workstation_locked=False,
            now_wall=BASE + GRACE,
        )
        assert guard.observe(later) is True

    def test_note_present_caps_idle_time_accumulated_during_a_meeting(self) -> None:
        # A 30-minute call leaves GetLastInputInfo at 1800s; the first tick
        # after the call must not treat the whole call as an absence.
        guard = AwayClockOutGuard()
        assert guard.observe(_snap(0, now=BASE)) is False
        guard.note_present(BASE + GRACE * 3 - 5)
        assert guard.observe(_snap(1800, now=BASE + GRACE * 3)) is False
        assert guard.away_seconds == 5


def _make_tray(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[TrayApp, list[tuple[str, str]]]:
    monkeypatch.setattr(tray_module, "get_opt_out_state_path", lambda: tmp_path / "opt.json")
    monkeypatch.setattr(tray_module, "get_missing_clockin_signal_path", lambda: tmp_path / "sig.json")
    monkeypatch.setattr(
        tray_module, "get_missing_clockin_dismissed_path", lambda: tmp_path / "dismissed.json"
    )
    db = Database(tmp_path / "data.db")
    config = Config(language="en")
    tracker = ActivityTracker(db, config)
    app = TrayApp(db, config, tracker, auth_session=MagicMock(), api_client=MagicMock())
    notifications: list[tuple[str, str]] = []
    app._on_notification = lambda msg, title="": notifications.append((msg, title))
    app._remote_collector = MagicMock()
    app._remote_uploader = None
    app._refresh_capture_authority = lambda: True  # type: ignore[method-assign]
    app._on_server_state_change = lambda: None  # type: ignore[method-assign]
    return app, notifications


def _open_hub_session(
    app: TrayApp,
    attendance_id: str = "900",
    *,
    tracker_allowed: bool = True,
    check_in_utc: str | None = "2026-01-01T00:00:00Z",
) -> None:
    """Make the hub report an open remote session this Desktop records.

    Only that session may be closed from here (INT-001); ``/state`` alone is
    never enough.
    """
    session = tts_api.TrackerWorkSession(
        attendance_id=attendance_id,
        project_id="123",
        project_name="Remote Project",
        check_in_utc=check_in_utc,
        is_open=True,
        tracker_allowed=tracker_allowed,
    )
    with app._server_state_lock:
        app._server_snapshot = tts_api.TrackerHelloData(session, None, None, (), None)
        app._server_load_state = "ready"
    app.tracker.set_remote_work_snapshot(
        attendance_id=attendance_id,
        project_id="123",
        project_name="Remote Project",
        active=True,
        tracker_allowed=tracker_allowed,
    )


class TestTrayAutoClockOut:
    def test_worker_clocks_out_and_records_the_auto_close(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        app, notifications = _make_tray(tmp_path, monkeypatch)
        app.api_client.clock_out_remote.return_value = tts_api.TrackerClockOutResult(
            success=True, attendance_id="900", clock_out_at_utc="2026-12-07T10:00:00Z", message=None
        )

        app._auto_clockout_worker("900", AUTO_CLOCKOUT_GRACE_SECONDS)

        app.api_client.clock_out_remote.assert_called_once_with(
            900, reason=AUTO_CLOCKOUT_REASON, departure="break"
        )
        assert app._mc_state_machine._auto_closed is not None
        assert app._mc_state_machine._auto_closed.attendance_id == "900"
        assert notifications == [
            (
                t("notif_auto_clockout_away", "en", minutes=GRACE // 60),
                t("notif_auto_clockout_title", "en"),
            )
        ]
        # The generic "mobile clock-out" toast must stay silent: this was not
        # the employee's decision and it already has its own wording.
        assert "900" in app._clockout_notifications_seen

    def test_worker_releases_the_in_progress_flag_on_failure(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        app, notifications = _make_tray(tmp_path, monkeypatch)
        app.api_client.clock_out_remote.side_effect = tts_api.TrackerApiError(
            None, "network_error", "offline"
        )
        app._auto_clockout_in_progress = True

        app._auto_clockout_worker("900", 300)

        assert app._auto_clockout_in_progress is False
        assert notifications == [
            (
                t("notif_auto_clockout_failed", "en"),
                t("notif_auto_clockout_title", "en"),
            )
        ]
        assert app._mc_state_machine._auto_closed is None

    def test_worker_ignores_a_non_numeric_attendance_id(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        app, notifications = _make_tray(tmp_path, monkeypatch)
        app._auto_clockout_worker("att-abc", 300)
        app.api_client.clock_out_remote.assert_not_called()
        assert notifications == []

    def test_the_watch_asks_the_worker_once_the_grace_passes(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        app, _notifications = _make_tray(tmp_path, monkeypatch)
        app.tracker._clocked_in = True
        app.tracker._idle_seconds = AUTO_CLOCKOUT_GRACE_SECONDS + 1
        app.tracker._workstation_locked = False
        app._attendance_state = SimpleNamespace(attendance_id="900", attendance_active=True)
        _open_hub_session(app)

        fired = threading.Event()
        seen: list[tuple[str, int]] = []

        def fake_worker(attendance_id: str, away_seconds: int) -> None:
            seen.append((attendance_id, away_seconds))
            fired.set()

        app._auto_clockout_worker = fake_worker  # type: ignore[method-assign]

        app._evaluate_away_clockout()

        assert fired.wait(timeout=2.0)
        assert seen == [("900", AUTO_CLOCKOUT_GRACE_SECONDS + 1)]

    def test_the_watch_stays_quiet_while_the_employee_is_here(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        app, _notifications = _make_tray(tmp_path, monkeypatch)
        app.tracker._clocked_in = True
        app.tracker._idle_seconds = 30.0
        app.tracker._workstation_locked = False
        app._attendance_state = SimpleNamespace(attendance_id="900", attendance_active=True)

        called: list[object] = []
        app._auto_clockout_worker = lambda *a, **k: called.append(a)  # type: ignore[method-assign]

        app._evaluate_away_clockout()

        assert called == []
        assert app._auto_clockout_in_progress is False

    def test_a_second_attempt_waits_for_the_backoff(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        app, _notifications = _make_tray(tmp_path, monkeypatch)
        app.tracker._clocked_in = True
        app.tracker._idle_seconds = AUTO_CLOCKOUT_GRACE_SECONDS + 1
        app.tracker._workstation_locked = False
        app._attendance_state = SimpleNamespace(attendance_id="900", attendance_active=True)
        _open_hub_session(app)

        calls: list[str] = []
        done = threading.Event()

        def fake_worker(attendance_id: str, away_seconds: int) -> None:
            calls.append(attendance_id)
            app._auto_clockout_in_progress = False
            done.set()

        app._auto_clockout_worker = fake_worker  # type: ignore[method-assign]

        app._evaluate_away_clockout()
        assert done.wait(timeout=2.0)
        # A failed attempt re-arms the guard; the backoff must still hold it.
        app._away_clockout_guard.allow_retry()
        app._evaluate_away_clockout()

        assert calls == ["900"]

    def test_an_active_meeting_keeps_the_session_open(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # A Teams/Zoom call is idle by input but the employee is at the machine.
        app, _notifications = _make_tray(tmp_path, monkeypatch)
        app.tracker._clocked_in = True
        app.tracker._idle_seconds = 900.0
        app.tracker._workstation_locked = False
        app.tracker.is_meeting_active = lambda: True  # type: ignore[method-assign]
        app._attendance_state = SimpleNamespace(attendance_id="900", attendance_active=True)

        called: list[object] = []
        app._auto_clockout_worker = lambda *a, **k: called.append(a)  # type: ignore[method-assign]

        app._evaluate_away_clockout()

        assert called == []
        assert app._away_clockout_guard.away_seconds == 0

    def test_a_fresh_clock_in_with_old_pc_idle_is_not_closed(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Field report 2026-12-14: clock-in from the phone, then a clock-out
        # 2-4 seconds later because the PC had been idle for 38/13 minutes.
        app, _notifications = _make_tray(tmp_path, monkeypatch)
        app.tracker._clocked_in = True
        app.tracker._idle_seconds = 2311.0
        app.tracker._workstation_locked = False
        app._attendance_state = SimpleNamespace(attendance_id="187", attendance_active=True)
        check_in = (datetime.now(timezone.utc) - timedelta(seconds=2)).strftime(
            "%Y-%m-%dT%H:%M:%SZ"
        )
        _open_hub_session(app, "188", check_in_utc=check_in)

        called: list[object] = []
        app._auto_clockout_worker = lambda *a, **k: called.append(a)  # type: ignore[method-assign]

        app._evaluate_away_clockout()

        assert called == []
        assert app._away_clockout_guard.away_seconds <= 5

    def test_a_permanent_rejection_is_not_retried(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 2026-12-08 log: "One or more validation errors occurred" retried every
        # minute for ~40 minutes. A 4xx will never succeed with the same body.
        app, _notifications = _make_tray(tmp_path, monkeypatch)
        app.api_client.clock_out_remote.side_effect = tts_api.TrackerApiError(
            400, "http_error", "One or more validation errors occurred."
        )
        now = time.time()
        snapshot = _snap(
            AUTO_CLOCKOUT_GRACE_SECONDS + 1,
            now=now,
            attendance_id="900",
            started=now - 3600,
        )
        assert app._away_clockout_guard.observe(snapshot) is True

        app._auto_clockout_worker("900", AUTO_CLOCKOUT_GRACE_SECONDS)

        app.api_client.clock_out_remote.assert_called_once()
        assert app._away_clockout_guard.observe(snapshot) is False
        assert app._auto_clockout_attempts.get("900") is None

    def test_transient_failures_are_capped(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        app, _notifications = _make_tray(tmp_path, monkeypatch)
        app.api_client.clock_out_remote.side_effect = tts_api.TrackerApiError(
            None, "network_error", "offline"
        )
        now = time.time()
        snapshot = _snap(
            AUTO_CLOCKOUT_GRACE_SECONDS + 1,
            now=now,
            attendance_id="900",
            started=now - 3600,
        )
        assert app._away_clockout_guard.observe(snapshot) is True

        for _ in range(AUTO_CLOCKOUT_MAX_ATTEMPTS - 1):
            app._auto_clockout_worker("900", AUTO_CLOCKOUT_GRACE_SECONDS)
            # A transient failure re-arms the guard for the next attempt.
            assert app._away_clockout_guard.observe(snapshot) is True
        app._auto_clockout_worker("900", AUTO_CLOCKOUT_GRACE_SECONDS)

        assert app._away_clockout_guard.observe(snapshot) is False
        assert app.api_client.clock_out_remote.call_count == AUTO_CLOCKOUT_MAX_ATTEMPTS

    def test_an_auto_close_raises_the_prompt_for_the_return(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        app, notifications = _make_tray(tmp_path, monkeypatch)
        ui_calls: list[object] = []
        monkeypatch.setattr(
            tray_module, "dispatch_to_ui", lambda func, *a, **k: ui_calls.append(func)
        )
        app.api_client.clock_out_remote.return_value = tts_api.TrackerClockOutResult(
            success=True, attendance_id="900", clock_out_at_utc="2026-12-07T10:00:00Z", message=None
        )
        # A real refresh would hit the (mocked) Server; feed the state machine
        # directly with what the next /state poll would return. The Server says
        # nothing about the reason, which is exactly why the local record exists.
        app._refresh_capture_authority = lambda: app._sync_missing_clockin_state(  # type: ignore[method-assign]
            result=SimpleNamespace(shift_active=True, attendance_active=False, overtime_active=False),
            hello_is_authoritative=True,
            attendance_is_authoritative=True,
            snapshot=None,
            attendance_state=SimpleNamespace(
                attendance_id="900",
                clock_out_at_utc=datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                close_reason=None,
            ),
        )
        shown: list[dict] = []
        app._show_missing_clockin_banner = (  # type: ignore[method-assign]
            lambda *a, **k: shown.append(k)
        )

        app._auto_clockout_worker("900", AUTO_CLOCKOUT_GRACE_SECONDS)
        for queued in list(ui_calls):
            if callable(queued):
                queued()

        assert app._mc_state_machine.state.value == "MISSING_CLOCKIN_PROMPTED"
        assert shown, "the return must raise the Missing Clock-in banner"
        assert shown[0].get("auto_closed") is True
        # One explanation, not two: the "you opened TTS without clocking in"
        # toast would describe an automatic close wrongly.
        assert notifications == [
            (
                t("notif_auto_clockout_away", "en", minutes=GRACE // 60),
                t("notif_auto_clockout_title", "en"),
            )
        ]


class TestQuitClockOut:
    """Quitting closes the session instead of leaving it to the Server's sweep."""

    def test_an_on_site_session_is_never_closed_from_here(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """INT-001: ``/state`` says CLOCKED_IN, but the hub has no session."""
        app, _notifications = _make_tray(tmp_path, monkeypatch)
        app.tracker._clocked_in = True
        app.tracker._idle_seconds = AUTO_CLOCKOUT_GRACE_SECONDS + 1
        app.tracker._workstation_locked = False
        # An on-site punch: /state answers CLOCKED_IN with an attendanceId,
        # which is exactly what used to be closed by mistake.
        app._attendance_state = SimpleNamespace(attendance_id="137", attendance_active=True)

        called: list[object] = []
        app._auto_clockout_worker = lambda *a, **k: called.append(a)  # type: ignore[method-assign]

        app._evaluate_away_clockout()
        app._clock_out_before_quit()

        assert called == []
        app.api_client.clock_out_remote.assert_not_called()

    def test_a_mission_session_is_never_closed_from_here(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        app, _notifications = _make_tray(tmp_path, monkeypatch)
        app.tracker._clocked_in = True
        app._attendance_state = SimpleNamespace(attendance_id="138", attendance_active=True)

        assert app._active_attendance_id() is None
        app._clock_out_before_quit()
        app.api_client.clock_out_remote.assert_not_called()

    def test_a_hub_session_with_tracking_off_is_not_closed(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Decision 1a: every remote session is tracked and can be closed regardless of trackerAllowed."""
        app, _notifications = _make_tray(tmp_path, monkeypatch)
        _open_hub_session(app, "139", tracker_allowed=False)

        assert app._active_attendance_id() == "139"

    def test_the_hub_session_is_the_one_that_is_closed(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        app, _notifications = _make_tray(tmp_path, monkeypatch)
        _open_hub_session(app, "900")
        # /state names a different session; the hub's id must win, and it is
        # the only one this Desktop may close.
        app._attendance_state = SimpleNamespace(attendance_id="137", attendance_active=True)

        assert app._active_attendance_id() == "900"

    def test_quit_closes_the_open_attendance(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        app, _notifications = _make_tray(tmp_path, monkeypatch)
        app.api_client.clock_out_remote.return_value = tts_api.TrackerClockOutResult(
            success=True, attendance_id="137", clock_out_at_utc="2026-12-07T13:56:00Z", message=None
        )
        app._active_attendance_id = lambda: "137"  # type: ignore[method-assign]
        finished: list[bool] = []
        app._finish_quit = lambda: finished.append(True)  # type: ignore[method-assign]

        app._quit()

        app.api_client.clock_out_remote.assert_called_once_with(
            137,
            reason=tray_module.QUIT_CLOCKOUT_REASON,
            departure="break",
            # F3: the quit says so, so the attendance record can tell it from a
            # button the employee pressed.
            clock_out_source=tts_api.DESKTOP_QUIT_CLOCKOUT_SOURCE,
            timeout=tray_module.QUIT_CLOCKOUT_TIMEOUT_SECONDS,
        )
        # The close is ours, so the next start explains it instead of looking
        # like a finished day.
        assert app._mc_state_machine._auto_closed is not None
        assert app._mc_state_machine._auto_closed.attendance_id == "137"
        assert app._mc_state_machine._auto_closed.reason == "quit"
        assert finished == [True], "the quit must finish even after the clock-out"

    def test_quit_still_finishes_when_the_server_refuses(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        app, _notifications = _make_tray(tmp_path, monkeypatch)
        app.api_client.clock_out_remote.side_effect = tts_api.TrackerApiError(
            400, "http_error", "userId: The UserId field is required."
        )
        app._active_attendance_id = lambda: "137"  # type: ignore[method-assign]
        finished: list[bool] = []
        app._finish_quit = lambda: finished.append(True)  # type: ignore[method-assign]

        app._quit()

        assert finished == [True], "a refused clock-out must never block the quit"
        assert app._mc_state_machine._auto_closed is None

    def test_quit_does_not_clock_out_without_an_attendance(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        app, _notifications = _make_tray(tmp_path, monkeypatch)
        app._active_attendance_id = lambda: None  # type: ignore[method-assign]
        app._finish_quit = lambda: None  # type: ignore[method-assign]

        app._quit()

        app.api_client.clock_out_remote.assert_not_called()

    def test_quitting_during_overtime_closes_the_session_as_a_quit(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Quitting during overtime used to borrow the menu's Stop wording and
        # its unbounded call, so the next start could not explain the close.
        app, _notifications = _make_tray(tmp_path, monkeypatch)
        app.api_client.clock_out_remote.return_value = tts_api.TrackerClockOutResult(
            success=True, attendance_id="900", clock_out_at_utc="2026-12-07T13:56:00Z", message=None
        )
        app._active_overtime = lambda: ("900", "456")  # type: ignore[method-assign]
        app._sync_remote_work_snapshot = lambda session, source: None  # type: ignore[method-assign]
        finished: list[bool] = []
        app._finish_quit = lambda: finished.append(True)  # type: ignore[method-assign]

        app._quit_after_overtime_stop()

        app.api_client.clock_out_remote.assert_called_once_with(
            900,
            reason=tray_module.QUIT_CLOCKOUT_REASON,
            timeout=tray_module.QUIT_CLOCKOUT_TIMEOUT_SECONDS,
        )
        assert app._mc_state_machine._auto_closed is not None
        assert app._mc_state_machine._auto_closed.attendance_id == "900"
        assert app._mc_state_machine._auto_closed.reason == "quit"
        assert finished == [True], "the quit must finish even after the clock-out"

    def test_a_failed_overtime_stop_still_tries_the_bounded_quit_clock_out(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        app, _notifications = _make_tray(tmp_path, monkeypatch)
        app.api_client.clock_out_remote.return_value = tts_api.TrackerClockOutResult(
            success=True, attendance_id="900", clock_out_at_utc="2026-12-07T13:56:00Z", message=None
        )
        app._active_overtime = lambda: ("900", "456")  # type: ignore[method-assign]
        app._stop_overtime_worker = lambda *a, **k: False  # type: ignore[method-assign]
        app._active_attendance_id = lambda: "900"  # type: ignore[method-assign]
        finished: list[bool] = []
        app._finish_quit = lambda: finished.append(True)  # type: ignore[method-assign]

        app._quit_after_overtime_stop()

        # The overtime stop said it did not close anything, so the quit's own
        # clock-out runs: the session must not be left to the Server's sweep.
        app.api_client.clock_out_remote.assert_called_once_with(
            900,
            reason=tray_module.QUIT_CLOCKOUT_REASON,
            departure="break",
            # F3: the quit says so, so the attendance record can tell it from a
            # button the employee pressed.
            clock_out_source=tts_api.DESKTOP_QUIT_CLOCKOUT_SOURCE,
            timeout=tray_module.QUIT_CLOCKOUT_TIMEOUT_SECONDS,
        )
        assert finished == [True]
