"""The remote meeting prompt: asked once per call, never twice.

A detected meeting in a remote session asks whether the call belongs to the
current project. The Server can clock the session out and hand the same
attendance straight back (2026-12-13: session 174 closed with
``reason=employeeClockOut`` and reopened seven seconds later), and the tracker
correctly resumes the meeting — but the employee must not be asked the same
question again in the middle of the call.

Picking "another project" and then the project the employee is already on
must never clock out and straight back in on that same project: that is not
a project switch, it just manufactures a fresh attendance/session.
"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock

import pytest

from time_tracker.core.config import Config
from time_tracker.core.database import Database
from time_tracker.core.meeting_detect import MeetingSignal
from time_tracker.core.tracker import ActivityTracker
from time_tracker.ui import dialogs as dialogs_module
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
        lambda *args, **kwargs: dialogs.append((*args, kwargs)),
    )
    monkeypatch.setattr(
        app,
        "_load_auto_clockin_options",
        lambda callback, *args, **kwargs: callback(
            [(25, "ai model"), (26, "ERP Project")], None
        ),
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


def _run_switch_workers_synchronously(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make the meeting callback's background worker finish inside the test."""

    class _SyncThread:
        def __init__(self, *args: object, target=None, **kwargs: object) -> None:
            self._target = target

        def start(self) -> None:
            if self._target is not None:
                self._target()

    monkeypatch.setattr(tray_module.threading, "Thread", _SyncThread)


def test_the_other_project_picker_hides_the_active_project() -> None:
    options = [(25, "ai model"), (26, "ERP Project"), (27, "ai model")]

    assert dialogs_module.remote_meeting_other_projects("ai model", options, 25) == [
        (26, "ERP Project"),
        (27, "ai model"),  # same name, different id — still a real alternative
    ]
    assert dialogs_module.remote_meeting_other_projects("ai model", options) == [
        (26, "ERP Project")
    ]


def test_picking_the_current_project_does_not_clock_out_and_in(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, dialogs, tracker = _make_app(tmp_path, monkeypatch)
    _open_remote_session(app, tracker, "174")
    _run_switch_workers_synchronously(monkeypatch)
    clock_out = MagicMock(return_value=True)
    clock_in = MagicMock(return_value="999")
    monkeypatch.setattr(app, "_meeting_clock_out_remote", clock_out)
    monkeypatch.setattr(app, "_meeting_clock_in_remote", clock_in)

    app._on_meeting_started(SIGNAL, 1_000)
    assert len(dialogs) == 1
    assert dialogs[0][3]["current_project_id"] == 25

    # Even if a stale dialog or a direct callback offers project 25 again,
    # it is the project already clocked in — no attendance churn.
    dialogs[0][2]("switch", 25, "ai model")

    clock_out.assert_not_called()
    clock_in.assert_not_called()
    assert app._remote_meeting_state is not None
    assert app._remote_meeting_state["mode"] == "same"


def test_picking_a_different_project_still_switches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, dialogs, tracker = _make_app(tmp_path, monkeypatch)
    _open_remote_session(app, tracker, "174")
    _run_switch_workers_synchronously(monkeypatch)
    clock_out = MagicMock(return_value=True)
    clock_in = MagicMock(return_value="999")
    monkeypatch.setattr(app, "_meeting_clock_out_remote", clock_out)
    monkeypatch.setattr(app, "_meeting_clock_in_remote", clock_in)

    app._on_meeting_started(SIGNAL, 1_000)
    dialogs[0][2]("switch", 26, "ERP Project")

    clock_out.assert_called_once_with("174", "Switching to meeting on project ERP Project")
    clock_in.assert_called_once_with(26, "ERP Project")
    assert app._remote_meeting_state is not None
    assert app._remote_meeting_state["mode"] == "switched"
    assert app._remote_meeting_state["curr_project_id"] == 26


def test_returning_to_the_same_project_at_meeting_end_does_not_restart_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, _dialogs, tracker = _make_app(tmp_path, monkeypatch)
    _open_remote_session(app, tracker, "174")
    _run_switch_workers_synchronously(monkeypatch)
    end_dialogs: list[tuple] = []
    monkeypatch.setattr(
        tray_module,
        "show_remote_meeting_end_dialog_async",
        lambda *args, **kwargs: end_dialogs.append((args, kwargs)),
    )
    clock_out = MagicMock(return_value=True)
    clock_in = MagicMock(return_value="999")
    monkeypatch.setattr(app, "_meeting_clock_out_remote", clock_out)
    monkeypatch.setattr(app, "_meeting_clock_in_remote", clock_in)
    app._remote_meeting_state = {
        "mode": "switched",
        "orig_attendance_id": "174",
        "orig_project_id": 25,
        "orig_project_name": "ai model",
        "curr_attendance_id": "174",
        "curr_project_id": 25,
        "curr_project_name": "ai model",
    }

    app._on_meeting_ended(SIGNAL, 2_000)
    assert len(end_dialogs) == 1
    assert end_dialogs[0][1]["prev_project_id"] == 25
    assert end_dialogs[0][1]["curr_project_id"] == 25
    end_dialogs[0][1]["on_result"]("return_prev", None, None)

    clock_out.assert_not_called()
    clock_in.assert_not_called()


def test_end_dialog_collapses_a_same_project_switch() -> None:
    assert (
        dialogs_module.remote_meeting_end_mode("switched", "ai model", "ai model", 25, 25)
        == "same"
    )
    assert (
        dialogs_module.remote_meeting_end_mode("switched", "ai model", "ERP Project", 25, 26)
        == "switched"
    )
    # Older sessions may not carry ids — names still collapse the duplicate.
    assert (
        dialogs_module.remote_meeting_end_mode("switched", "ai model", "ai model")
        == "same"
    )
    assert (
        dialogs_module.remote_meeting_end_mode("unlisted", "ai model", None, 25, None)
        == "unlisted"
    )


def test_meeting_prompts_offer_every_project_not_only_home_workable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The pickers must list all the employee's projects, TTS plan or not."""
    app, dialogs, tracker = _make_app(tmp_path, monkeypatch)
    captured: dict[str, object] = {}

    def _loader(
        callback: object, apply_tts_filter: bool = True, **_kwargs: object
    ) -> None:
        captured["apply_tts_filter"] = apply_tts_filter
        callback([(25, "ai model"), (26, "ERP Project")], None)  # type: ignore[operator]

    monkeypatch.setattr(app, "_load_auto_clockin_options", _loader)
    _open_remote_session(app, tracker, "174")

    app._on_meeting_started(SIGNAL, 1_000)
    assert captured["apply_tts_filter"] is False

    end_dialogs: list[tuple] = []
    monkeypatch.setattr(
        tray_module,
        "show_remote_meeting_end_dialog_async",
        lambda *args, **kwargs: end_dialogs.append((args, kwargs)),
    )
    app._on_meeting_ended(SIGNAL, 2_000)
    assert end_dialogs, "the end dialog was shown"
    assert captured["apply_tts_filter"] is False


def test_choosing_another_project_at_meeting_end_clocks_out_then_in(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The end picker on a live session must switch, not double clock-in."""
    app, _dialogs, tracker = _make_app(tmp_path, monkeypatch)
    _open_remote_session(app, tracker, "174")
    _run_switch_workers_synchronously(monkeypatch)
    end_dialogs: list[tuple] = []
    monkeypatch.setattr(
        tray_module,
        "show_remote_meeting_end_dialog_async",
        lambda *args, **kwargs: end_dialogs.append((args, kwargs)),
    )
    clock_out = MagicMock(return_value=True)
    clock_in = MagicMock(return_value="999")
    monkeypatch.setattr(app, "_meeting_clock_out_remote", clock_out)
    monkeypatch.setattr(app, "_meeting_clock_in_remote", clock_in)
    app._remote_meeting_state = {
        "mode": "switched",
        "orig_attendance_id": "174",
        "orig_project_id": 25,
        "orig_project_name": "ai model",
        "curr_attendance_id": "999",
        "curr_project_id": 26,
        "curr_project_name": "ERP Project",
    }

    app._on_meeting_ended(SIGNAL, 2_000)
    assert len(end_dialogs) == 1
    end_dialogs[0][1]["on_result"]("project", 27, "Mobile App")

    clock_out.assert_called_once_with(
        "999", "Meeting ended, switching to project Mobile App"
    )
    clock_in.assert_called_once_with(27, "Mobile App")


def test_choosing_the_active_project_at_meeting_end_does_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, _dialogs, tracker = _make_app(tmp_path, monkeypatch)
    _open_remote_session(app, tracker, "174")
    _run_switch_workers_synchronously(monkeypatch)
    end_dialogs: list[tuple] = []
    monkeypatch.setattr(
        tray_module,
        "show_remote_meeting_end_dialog_async",
        lambda *args, **kwargs: end_dialogs.append((args, kwargs)),
    )
    clock_out = MagicMock(return_value=True)
    clock_in = MagicMock(return_value="999")
    monkeypatch.setattr(app, "_meeting_clock_out_remote", clock_out)
    monkeypatch.setattr(app, "_meeting_clock_in_remote", clock_in)
    app._remote_meeting_state = {
        "mode": "same",
        "orig_attendance_id": "174",
        "orig_project_id": 25,
        "orig_project_name": "ai model",
        "curr_attendance_id": "174",
        "curr_project_id": 25,
        "curr_project_name": "ai model",
    }

    app._on_meeting_ended(SIGNAL, 2_000)
    end_dialogs[0][1]["on_result"]("project", 25, "ai model")

    clock_out.assert_not_called()
    clock_in.assert_not_called()
