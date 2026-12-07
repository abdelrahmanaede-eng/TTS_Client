"""Away clock-out — FR-08 (desktop side).

The employee clocks in on the mobile. The Desktop is the only device that can
see the machine being abandoned, so it is the one that closes the attendance
after the five-minute grace — through the same endpoint the phone uses.
"""

from __future__ import annotations

import threading
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from time_tracker.core.away_clockout import (
    AUTO_CLOCKOUT_GRACE_SECONDS,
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


def _snap(
    idle: float,
    *,
    now: float = BASE,
    locked: bool = False,
    clocked_in: bool = True,
    attendance_id: str | None = "900",
) -> AwaySnapshot:
    return AwaySnapshot(
        clocked_in=clocked_in,
        attendance_id=attendance_id,
        idle_seconds=idle,
        workstation_locked=locked,
        now_wall=now,
    )


class TestAwayGuard:
    def test_grace_period_is_five_minutes(self) -> None:
        assert AUTO_CLOCKOUT_GRACE_SECONDS == 300

    def test_does_not_fire_before_the_grace_period(self) -> None:
        guard = AwayClockOutGuard()
        assert guard.observe(_snap(0)) is False
        assert guard.observe(_snap(299)) is False
        assert guard.away_seconds == 299

    def test_fires_at_the_grace_period_exactly_once(self) -> None:
        guard = AwayClockOutGuard()
        assert guard.observe(_snap(300)) is True
        # The clock-out is still in flight; a second tick must not send another.
        assert guard.observe(_snap(305)) is False
        assert guard.observe(_snap(600)) is False

    def test_a_lock_is_measured_from_the_lock_not_from_the_idle_floor(self) -> None:
        # Windows forces idle to ~30 min while locked; measuring from that value
        # would close the session the instant the employee pressed Win+L.
        guard = AwayClockOutGuard()
        assert guard.observe(_snap(1800, locked=True, now=BASE)) is False
        assert guard.observe(_snap(1800, locked=True, now=BASE + 299)) is False
        assert guard.observe(_snap(1800, locked=True, now=BASE + 300)) is True

    def test_returning_resets_the_away_time(self) -> None:
        guard = AwayClockOutGuard()
        assert guard.observe(_snap(290)) is False
        assert guard.observe(_snap(0)) is False
        assert guard.away_seconds == 0
        assert guard.observe(_snap(299)) is False

    def test_not_clocked_in_never_fires(self) -> None:
        guard = AwayClockOutGuard()
        assert guard.observe(_snap(9000, clocked_in=False)) is False
        assert guard.away_seconds == 0

    def test_a_new_attendance_can_fire_again(self) -> None:
        guard = AwayClockOutGuard()
        assert guard.observe(_snap(300, attendance_id="900")) is True
        assert guard.observe(_snap(300, attendance_id="901")) is True

    def test_a_new_attendance_does_not_inherit_the_previous_gap(self) -> None:
        # Clocking in again after lunch must not look like a four-hour absence
        # just because the guard had not been observed since the last close.
        guard = AwayClockOutGuard()
        assert guard.observe(_snap(300, attendance_id="900", now=BASE)) is True
        assert guard.observe(_snap(0, attendance_id="901", now=BASE + 7200)) is False
        assert guard.away_seconds == 0

    def test_allow_retry_lets_a_failed_attempt_through(self) -> None:
        guard = AwayClockOutGuard()
        assert guard.observe(_snap(300)) is True
        guard.allow_retry()
        assert guard.observe(_snap(360)) is True

    def test_a_sleep_gap_counts_as_away_time(self) -> None:
        # While the machine is suspended the watch thread does not run, so the
        # gap between two observations is the only evidence of the absence.
        guard = AwayClockOutGuard()
        assert guard.observe(_snap(0, now=BASE)) is False
        assert guard.observe(_snap(5, now=BASE + 600)) is True

    def test_unlocking_after_a_failed_close_is_not_a_new_absence(self) -> None:
        # A long lock that failed to close must not be re-read as "the machine
        # slept" the moment the employee unlocks and starts typing again.
        guard = AwayClockOutGuard()
        assert guard.observe(_snap(0, now=BASE)) is False
        assert guard.observe(_snap(1800, locked=True, now=BASE + 5)) is False
        assert guard.observe(_snap(1800, locked=True, now=BASE + 310)) is True
        guard.allow_retry()
        assert guard.observe(_snap(0, locked=False, now=BASE + 315)) is False
        assert guard.away_seconds == 0

    def test_reset_forgets_everything(self) -> None:
        guard = AwayClockOutGuard()
        assert guard.observe(_snap(300)) is True
        guard.reset()
        assert guard.observe(_snap(0)) is False

    def test_note_present_restarts_the_timer_but_keeps_the_close(self) -> None:
        guard = AwayClockOutGuard()
        assert guard.observe(_snap(300)) is True
        guard.note_present()
        assert guard.away_seconds == 0
        # The attendance was already reported: still no second clock-out.
        assert guard.observe(_snap(400)) is False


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
                t("notif_auto_clockout_away", "en", minutes=5),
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

        app._auto_clockout_worker("900", 300)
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
                t("notif_auto_clockout_away", "en", minutes=5),
                t("notif_auto_clockout_title", "en"),
            )
        ]
