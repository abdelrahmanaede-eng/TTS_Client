"""Quit closes a phone-started meeting, not just the project's remote session.

The desktop cannot tell a TTS meeting from a remote session on the hub: the
current-session DTO has no ``isMeeting``. The Server does, so Quit asks it for
the running meeting and clocks out that ``attendanceId`` with the same call
the call-ended prompt uses (tracker device token -> ``clockOutSource: meeting``).
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from time_tracker.core.config import Config
from time_tracker.core.database import Database
from time_tracker.core.tracker import ActivityTracker
from time_tracker.system import tts_api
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
    app._remote_collector = MagicMock()
    app._remote_uploader = None
    app._refresh_capture_authority = lambda: True  # type: ignore[method-assign]
    app._on_server_state_change = lambda: None  # type: ignore[method-assign]
    app._on_notification = lambda msg, title="": None  # type: ignore[method-assign]
    app.api_client.clock_out_remote.return_value = tts_api.TrackerClockOutResult(
        success=True, attendance_id="412", clock_out_at_utc=None, message=None
    )
    return app


def _open_hub_session(app: TrayApp, attendance_id: str = "900") -> None:
    session = tts_api.TrackerWorkSession(
        attendance_id=attendance_id,
        project_id="123",
        project_name="Project",
        check_in_utc="2026-01-01T00:00:00Z",
        is_open=True,
        tracker_allowed=True,
    )
    with app._server_state_lock:
        app._server_snapshot = tts_api.TrackerHelloData(session, None, None, (), None)
        app._server_load_state = "ready"
    app.tracker.set_remote_work_snapshot(
        attendance_id=attendance_id,
        project_id="123",
        project_name="Project",
        active=True,
        tracker_allowed=True,
    )


def _meeting(attendance_id: int = 412, *, running: bool = True) -> tts_api.TrackerLiveMeeting:
    return tts_api.TrackerLiveMeeting(
        attendance_id=attendance_id,
        project_id="77",  # type: ignore[arg-type]
        project_name="Meeting project",
        tracking_method="tts",
        running=running,
    )


class TestParseLiveMeeting:
    def test_dto_and_no_content(self) -> None:
        parsed = tts_api.parse_live_meeting(
            {
                "id": 12,
                "projectId": 77,
                "projectName": "Meeting project",
                "attendanceId": 412,
                "running": True,
                "trackingMethod": "tts",
                "remoteAttendanceId": 900,
                "startUtc": "2026-12-15T10:00:00Z",
            }
        )
        assert parsed is not None
        assert parsed.attendance_id == 412
        assert parsed.project_id == 77
        assert parsed.remote_attendance_id == 900
        assert parsed.tracking_method == "tts"
        assert tts_api.parse_live_meeting(None) is None

    def test_a_meeting_without_an_attendance_session_is_ignored(self) -> None:
        """Under a minute: no row exists, so there is nothing to close."""
        assert tts_api.parse_live_meeting({"attendanceId": None, "running": True}) is None
        assert tts_api.parse_live_meeting({"attendanceId": 412, "running": "yes"}) is None


class TestQuitClosesTheMeeting:
    def test_meeting_is_closed_before_the_project_session(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        app = _make_tray(tmp_path, monkeypatch)
        _open_hub_session(app, "900")
        app.api_client.get_live_meeting.return_value = _meeting()
        finished: list[bool] = []
        app._finish_quit = lambda: finished.append(True)  # type: ignore[method-assign]

        app._quit()

        calls = app.api_client.clock_out_remote.call_args_list
        assert calls[0].args == (412,)
        # No "departure": a meeting is not an early leave from the project.
        assert calls[0].kwargs["reason"] == tray_module.QUIT_CLOCKOUT_MEETING_REASON
        assert calls[0].kwargs["clock_out_source"] == tts_api.DESKTOP_QUIT_CLOCKOUT_SOURCE
        assert "departure" not in calls[0].kwargs
        # The ordinary remote session is still closed by the quit.
        assert calls[1].args == (900,)
        assert calls[1].kwargs["departure"] == "break"
        assert finished == [True]
        assert {"412", "900"} <= app._clockout_notifications_seen

    def test_the_hub_meeting_is_not_closed_twice(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        app = _make_tray(tmp_path, monkeypatch)
        _open_hub_session(app, "412")
        app.api_client.get_live_meeting.return_value = _meeting()

        app._clock_out_before_quit()

        app.api_client.clock_out_remote.assert_called_once_with(
            412,
            reason=tray_module.QUIT_CLOCKOUT_REASON,
            departure="break",
            clock_out_source=tts_api.DESKTOP_QUIT_CLOCKOUT_SOURCE,
            timeout=tray_module.QUIT_CLOCKOUT_TIMEOUT_SECONDS,
        )

    def test_no_meeting_keeps_the_ordinary_quit(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        app = _make_tray(tmp_path, monkeypatch)
        _open_hub_session(app, "900")
        app.api_client.get_live_meeting.return_value = None

        app._clock_out_before_quit()

        app.api_client.clock_out_remote.assert_called_once()
        assert app.api_client.clock_out_remote.call_args.args == (900,)

    def test_a_failed_meeting_read_does_not_block_the_quit(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        app = _make_tray(tmp_path, monkeypatch)
        _open_hub_session(app, "900")
        app.api_client.get_live_meeting.side_effect = tts_api.TrackerApiError(
            None, "network_error", "offline"
        )

        app._clock_out_before_quit()

        app.api_client.clock_out_remote.assert_called_once()
        assert app.api_client.clock_out_remote.call_args.args == (900,)

    def test_a_refused_meeting_clock_out_still_closes_the_project(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        app = _make_tray(tmp_path, monkeypatch)
        _open_hub_session(app, "900")
        app.api_client.get_live_meeting.return_value = _meeting()
        app.api_client.clock_out_remote.side_effect = [
            tts_api.TrackerApiError(409, "attendance.live_meeting.not_open", "already ended"),
            tts_api.TrackerClockOutResult(
                success=True, attendance_id="900", clock_out_at_utc=None, message=None
            ),
        ]

        app._clock_out_before_quit()

        calls = app.api_client.clock_out_remote.call_args_list
        assert [call.args[0] for call in calls] == [412, 900]

    def test_quit_during_overtime_also_ends_the_meeting(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        app = _make_tray(tmp_path, monkeypatch)
        app.api_client.get_live_meeting.return_value = _meeting()
        app._active_overtime = lambda: ("900", "456")  # type: ignore[method-assign]
        app._sync_remote_work_snapshot = lambda session, source: None  # type: ignore[method-assign]
        app._stop_overtime_worker = lambda *a, **k: True  # type: ignore[method-assign]
        finished: list[bool] = []
        app._finish_quit = lambda: finished.append(True)  # type: ignore[method-assign]

        app._quit_after_overtime_stop()

        assert app.api_client.clock_out_remote.call_args.args == (412,)
        assert finished == [True]

    def test_the_running_meeting_is_read_only_once(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Both quit paths may run; the Server is not asked twice."""
        app = _make_tray(tmp_path, monkeypatch)
        _open_hub_session(app, "900")
        app.api_client.get_live_meeting.return_value = _meeting()

        app._clock_out_live_meeting_before_quit()
        app._clock_out_live_meeting_before_quit()
        app._clock_out_before_quit()

        app.api_client.get_live_meeting.assert_called_once()
