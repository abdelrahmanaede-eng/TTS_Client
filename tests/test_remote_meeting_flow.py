"""The remote meeting prompt: asked once per call, never twice.

A detected meeting in a remote session asks whether the call belongs to the
current project. The Server can clock the session out and hand the same
attendance straight back (2026-12-13: session 174 closed with
``reason=employeeClockOut`` and reopened seven seconds later), and the tracker
correctly resumes the meeting — but the employee must not be asked the same
question again in the middle of the call.
"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock

import pytest

from time_tracker.core.config import Config
from time_tracker.core.database import Database
from time_tracker.core.meeting_detect import MeetingSignal
from time_tracker.core.tracker import ActivityTracker
from time_tracker.ui import tray as tray_module
from time_tracker.ui.tray import TrayApp

SIGNAL = MeetingSignal(provider="Google Meet", app_name="chrome.exe", surface="browser")


def _make_app(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[TrayApp, list[tuple], MagicMock]:
    monkeypatch.setattr(
        tray_module, "get_opt_out_state_path", lambda: tmp_path / "opt.json"
    )
    monkeypatch.setattr(
        tray_module, "get_missing_clockin_signal_path", lambda: tmp_path / "sig.json"
    )
    monkeypatch.setattr(
        tray_module, "get_missing_clockin_dismissed_path", lambda: tmp_path / "dis.json"
    )
    db = Database(tmp_path / "data.db")
    config = Config(language="en")
    tracker = ActivityTracker(db, config)
    app = TrayApp(db, config, tracker, auth_session=MagicMock(), api_client=MagicMock())

    dialogs: list[tuple] = []
    monkeypatch.setattr(
        tray_module,
        "show_remote_meeting_start_dialog_async",
        lambda *args, **kwargs: dialogs.append(args),
    )
    monkeypatch.setattr(
        app,
        "_load_auto_clockin_options",
        lambda callback: callback([(25, "ai model"), (26, "ERP Project")], None),
    )
    return app, dialogs, tracker


def _open_remote_session(app: TrayApp, tracker: ActivityTracker, attendance_id: str) -> None:
    app.db.save_remote_work_session(
        attendance_id=attendance_id,
        project_id="25",
        project_name="ai model",
        check_in_utc="2026-12-13T13:49:00Z",
        is_open=True,
        tracker_allowed=True,
        source="hello",
    )
    tracker.set_remote_work_snapshot(
        attendance_id=attendance_id,
        project_id="25",
        project_name="ai model",
        active=True,
        tracker_allowed=True,
    )


def test_the_same_session_coming_back_does_not_ask_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, dialogs, tracker = _make_app(tmp_path, monkeypatch)
    _open_remote_session(app, tracker, "174")

    app._on_meeting_started(SIGNAL, 1_000)
    assert len(dialogs) == 1
    assert app._remote_meeting_state is not None

    # The Server bounced the session and the tracker detected the call again.
    app._on_meeting_started(SIGNAL, 1_007)
    assert len(dialogs) == 1, "one call, one question"


def test_a_new_attendance_is_a_new_call_and_is_asked_about(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, dialogs, tracker = _make_app(tmp_path, monkeypatch)
    _open_remote_session(app, tracker, "174")
    app._on_meeting_started(SIGNAL, 1_000)
    assert len(dialogs) == 1

    # A different session (the employee clocked out and in again) is a new call.
    app.db.clear_active_remote_work_sessions(source="test")
    _open_remote_session(app, tracker, "175")
    app._on_meeting_started(SIGNAL, 2_000)

    assert len(dialogs) == 2


def test_a_start_with_no_remote_session_asks_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, dialogs, _tracker = _make_app(tmp_path, monkeypatch)

    app._on_meeting_started(SIGNAL, 1_000)

    assert dialogs == []
    assert app._remote_meeting_state is None
