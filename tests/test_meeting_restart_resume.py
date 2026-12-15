"""Meeting continuity across app restarts, and local close before quit network."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock

from time_tracker.core.config import Config
from time_tracker.core.database import Database
from time_tracker.core.meeting_detect import MeetingSignal, MeetingTransition
from time_tracker.core.tracker import (
    MEETING_RESTART_RESUME_GRACE_SECONDS,
    ActivityTracker,
)
from time_tracker.system import tts_api
from time_tracker.ui import tray as tray_module
from time_tracker.ui.tray import TrayApp

AR_NOTE = "اجتماع · Google Meet على chrome.exe"
EN_NOTE = "Meeting · Google Meet on chrome.exe"


def _orphaned_meeting(tmp_path: Path, note: str = AR_NOTE) -> tuple[Database, int]:
    db = Database(tmp_path / "data.db")
    sid = db.start_session(
        "meeting", "auto", 1000, note=note, reason="auto_detected"
    )
    db.record_heartbeat(1100)
    assert db.cleanup_orphan_sessions() == 1
    return db, sid


def test_reopen_recent_meeting_session_continues_same_row(tmp_path: Path) -> None:
    db, sid = _orphaned_meeting(tmp_path)
    assert db.get_open_session("meeting") is None

    resumed = db.reopen_recent_meeting_session(
        provider="Google Meet",
        now_ts=1150,
        max_gap_seconds=MEETING_RESTART_RESUME_GRACE_SECONDS,
    )

    assert resumed is not None
    assert resumed["id"] == sid
    assert resumed["start_ts"] == 1000
    assert resumed["resumed_from_end_ts"] == 1100
    open_row = db.get_open_session("meeting")
    assert open_row is not None
    assert open_row["id"] == sid
    assert open_row["start_ts"] == 1000
    assert "Recovered" not in (open_row["note"] or "")
    assert "Google Meet" in (open_row["note"] or "")


def test_reopen_ignores_other_provider_and_old_gap(tmp_path: Path) -> None:
    db, _sid = _orphaned_meeting(tmp_path, EN_NOTE)
    assert db.reopen_recent_meeting_session(
        provider="Zoom", now_ts=1150, max_gap_seconds=300
    ) is None
    assert db.reopen_recent_meeting_session(
        provider="Google Meet", now_ts=1100 + 301, max_gap_seconds=300
    ) is None
    assert db.get_open_session("meeting") is None


def test_start_auto_meeting_resumes_recent_orphan_instead_of_new_row(tmp_path: Path) -> None:
    db, sid = _orphaned_meeting(tmp_path)
    tracker = ActivityTracker(db, Config(language="en"))
    signal = MeetingSignal(
        provider="Google Meet",
        app_name="chrome.exe",
        surface="browser",
        mic_confirmed=True,
    )

    tracker._start_auto_meeting(MeetingTransition("start", signal, 1150))

    sessions = db.get_sessions_between(0, 5000)
    assert len(sessions) == 1
    assert sessions[0]["id"] == sid
    assert sessions[0]["start_ts"] == 1000
    assert sessions[0]["end_ts"] is None
    assert "Recovered" not in (sessions[0]["note"] or "")


def test_start_auto_meeting_starts_new_row_after_resume_grace(tmp_path: Path) -> None:
    db, _sid = _orphaned_meeting(tmp_path)
    tracker = ActivityTracker(db, Config(language="en"))
    signal = MeetingSignal(
        provider="Google Meet",
        app_name="chrome.exe",
        surface="browser",
        mic_confirmed=True,
    )
    late_ts = 1100 + MEETING_RESTART_RESUME_GRACE_SECONDS + 1

    tracker._start_auto_meeting(MeetingTransition("start", signal, late_ts))

    sessions = db.get_sessions_between(0, 9000)
    assert len(sessions) == 2
    new_rows = [s for s in sessions if s["end_ts"] is None]
    assert len(new_rows) == 1
    assert new_rows[0]["start_ts"] == late_ts


def _make_tray(tmp_path: Path, monkeypatch) -> TrayApp:
    monkeypatch.setattr(tray_module, "get_opt_out_state_path", lambda: tmp_path / "opt.json")
    monkeypatch.setattr(
        tray_module, "get_missing_clockin_signal_path", lambda: tmp_path / "sig.json"
    )
    monkeypatch.setattr(
        tray_module, "get_missing_clockin_dismissed_path", lambda: tmp_path / "dismissed.json"
    )
    db = Database(tmp_path / "data.db")
    config = Config(language="en")
    tracker = ActivityTracker(db, config)
    app = TrayApp(db, config, tracker, auth_session=MagicMock(), api_client=MagicMock())
    app._on_notification = lambda msg, title="": None
    app._remote_collector = MagicMock()
    app._remote_uploader = None
    app._refresh_capture_authority = lambda: True
    app._on_server_state_change = lambda: None
    return app


def test_quit_stops_tracker_locally_before_network_clockout(tmp_path: Path, monkeypatch) -> None:
    app = _make_tray(tmp_path, monkeypatch)
    order: list[str] = []
    app.tracker.stop = lambda: order.append("tracker.stop")  # type: ignore[method-assign]
    app._active_attendance_id = lambda: "900"  # type: ignore[method-assign]
    app._record_quit_clockout = lambda *a, **k: None  # type: ignore[method-assign]
    ok = tts_api.TrackerClockOutResult(
        success=True,
        attendance_id="900",
        clock_out_at_utc="2026-12-15T12:00:00Z",
        message=None,
    )
    app.api_client.clock_out_remote.side_effect = lambda *a, **k: (
        order.append("clock_out"),
        ok,
    )[1]

    app._clock_out_before_quit()

    assert order[0] == "tracker.stop"
    assert "clock_out" in order
    # A second stop (``_finish_quit``) must not run tracker.stop again.
    app._stop_tracker_for_quit()
    assert order.count("tracker.stop") == 1
