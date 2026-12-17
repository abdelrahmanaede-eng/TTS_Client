"""Regression tests for the 2026-12-17 quit hang and the errors around it.

The log of session 053e14ae showed:
* Quit stopped the tracker and then stalled; every later Quit click was a
  silent no-op because ``_quit_in_progress`` stayed set and the tray loop never
  exited (no watchdog, no hard-exit fallback).
* ``refresh_access_token`` raised a bare ``ValueError`` for a profile without a
  device token, which killed the TrackerSignalR thread on 2026-12-10.
* The dashboard handler logged ``WinError 10053`` (the browser closing the
  loopback connection) as ERROR with a traceback.
"""

from __future__ import annotations

import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from time_tracker.core.config import Config
from time_tracker.core.database import Database
from time_tracker.core.tracker import ActivityTracker
from time_tracker.reporting import visualizer
from time_tracker.system.tts_api import (
    TrackerApiClient,
    TrackerReauthenticationRequired,
)
from time_tracker.system.tts_auth import TrackerAuthProfile, TrackerAuthSession
from time_tracker.system.tts_signalr import TrackerSignalRClient
from time_tracker.ui import tray as tray_module
from time_tracker.ui.tray import TrayApp


def _make_tray(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> TrayApp:
    monkeypatch.setattr(tray_module, "get_opt_out_state_path", lambda: tmp_path / "opt.json")
    monkeypatch.setattr(tray_module, "get_missing_clockin_signal_path", lambda: tmp_path / "sig.json")
    monkeypatch.setattr(
        tray_module, "get_missing_clockin_dismissed_path", lambda: tmp_path / "dismissed.json"
    )
    db = Database(tmp_path / "data.db")
    config = Config(language="en")
    tracker = ActivityTracker(db, config)
    app = TrayApp(db, config, tracker, auth_session=MagicMock(), api_client=MagicMock())
    app._on_notification = lambda msg, title="": None
    return app


class TestQuitNeverHangs:
    def test_a_second_quit_click_forces_exit_when_teardown_is_stuck(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        app = _make_tray(tmp_path, monkeypatch)
        app._icon = MagicMock()
        forced: list[str] = []
        app._force_exit = lambda reason: forced.append(reason)  # type: ignore[method-assign]
        app._quit_in_progress = True
        app._quit_started_monotonic = time.monotonic() - (
            tray_module.QUIT_RETRY_FORCE_EXIT_AFTER_SECONDS + 1
        )

        app._quit()

        assert forced and "Quit requested again" in forced[0]

    def test_a_second_quit_click_during_a_healthy_teardown_is_ignored(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        app = _make_tray(tmp_path, monkeypatch)
        app._icon = MagicMock()
        forced: list[str] = []
        app._force_exit = lambda reason: forced.append(reason)  # type: ignore[method-assign]
        app._quit_in_progress = True
        app._quit_started_monotonic = time.monotonic()

        app._quit()

        assert forced == []

    def test_finish_quit_arms_the_watchdog_and_survives_an_icon_error(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        app = _make_tray(tmp_path, monkeypatch)
        app._icon = MagicMock()
        app._icon.stop.side_effect = RuntimeError("icon stop failed")

        app._finish_quit()

        app._icon.stop.assert_called_once()
        assert app._quit_watchdog is not None
        app._quit_watchdog.cancel()
        app._quit_watchdog = None

    def test_finish_quit_without_an_icon_does_not_arm_the_watchdog(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        app = _make_tray(tmp_path, monkeypatch)
        app._icon = None

        app._finish_quit()

        assert app._quit_watchdog is None

    def test_the_watchdog_timeout_forces_exit(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        app = _make_tray(tmp_path, monkeypatch)
        forced: list[str] = []
        app._force_exit = lambda reason: forced.append(reason)  # type: ignore[method-assign]

        app._on_quit_watchdog_timeout()

        assert forced
        assert str(tray_module.QUIT_TEARDOWN_WATCHDOG_SECONDS) in forced[0]

    def test_dumping_stacks_logs_the_calling_thread(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        import logging

        with caplog.at_level(logging.CRITICAL, logger=tray_module.logger.name):
            TrayApp._dump_all_thread_stacks("test reason")

        assert any("test reason" in r.getMessage() for r in caplog.records)


class TestSignalRRefreshSurvivesBadToken:
    def _client(self) -> tuple[TrackerApiClient, TrackerAuthSession]:
        profile = TrackerAuthProfile(
            "tenant", "employee@example.com", "device-id", "", "https://apiv2.bussma.com"
        )
        session = TrackerAuthSession(profile, "access-token", None, "employee-1", "Employee One", profile.email)
        return TrackerApiClient(session), session

    def test_a_missing_device_token_asks_for_reauth_instead_of_raising_value_error(self) -> None:
        client, _session = self._client()

        with pytest.raises(TrackerReauthenticationRequired):
            client.refresh_access_token(force=True, expected_access_token="access-token")

    def test_the_signalr_worker_restarts_after_an_unexpected_error(self) -> None:
        client = TrackerSignalRClient(
            MagicMock(),
            on_hello=lambda hello: None,
            on_session_changed=lambda session: None,
            on_settings_changed=lambda settings: None,
            on_relogin_required=lambda reason: None,
            on_status_changed=lambda status: None,
        )
        calls: list[int] = []

        def flaky_run() -> None:
            calls.append(1)
            if len(calls) == 1:
                raise ValueError("boom")

        client._run = flaky_run  # type: ignore[method-assign]
        client._stop_event.wait = lambda timeout: False  # type: ignore[method-assign]

        client._run_guarded()

        assert len(calls) == 2


class TestDashboardClientDisconnect:
    def test_a_browser_disconnect_is_recognised(self) -> None:
        assert visualizer._is_client_disconnect(ConnectionAbortedError(10053, "aborted"))
        assert visualizer._is_client_disconnect(ConnectionResetError(10054, "reset"))
        assert visualizer._is_client_disconnect(BrokenPipeError())
        assert not visualizer._is_client_disconnect(RuntimeError("boom"))
