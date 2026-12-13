"""Durable Remote Work Segment collection and trackerAllowed discard."""

from __future__ import annotations

import json
import tempfile
from datetime import datetime, timezone
from pathlib import Path

from time_tracker.core.config import Config
from time_tracker.core.database import Database
from time_tracker.core.remote_capture import RemoteSegmentCollector

BASE = 1_764_000_000  # 2025-11-24T10:40:00Z


def _iso(epoch: int) -> str:
    return datetime.fromtimestamp(epoch, tz=timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _db(tmp_path: Path) -> Database:
    return Database(tmp_path / "data.db")


def _open_session(db: Database, *, allowed: bool = True, check_in: int = BASE) -> None:
    db.save_remote_work_session(
        attendance_id="900",
        project_id="25",
        project_name="ERP Project",
        check_in_utc=_iso(check_in),
        is_open=True,
        tracker_allowed=allowed,
        source="hello",
    )


def _record(db: Database, epoch: int, app: str = "chrome.exe") -> None:
    db.record_input_event(
        epoch,
        app_name=app,
        source="input",
        remote_attendance_id="900",
        remote_project_id="25",
        remote_project_name="ERP Project",
    )


def test_collects_and_queues_segments_once(tmp_path: Path) -> None:
    db = _db(tmp_path)
    _open_session(db)
    _record(db, BASE)
    _record(db, BASE + 10)
    _record(db, BASE + 20)

    collector = RemoteSegmentCollector(db, grace_seconds=180)
    session = db.get_active_remote_work_session()
    assert session is not None

    assert collector.collect(BASE + 300, session) == 1
    rows = db.get_due_remote_segment_outbox()
    assert len(rows) == 1
    assert rows[0]["application"] == "chrome.exe"
    assert rows[0]["attendance_id"] == "900"

    # The persisted cursor prevents a restart from duplicating the Segment.
    assert collector.collect(BASE + 900, session) == 0
    assert len(db.get_due_remote_segment_outbox()) == 1


def test_application_change_creates_two_segments(tmp_path: Path) -> None:
    db = _db(tmp_path)
    _open_session(db)
    _record(db, BASE, "chrome.exe")
    _record(db, BASE + 10, "code.exe")

    collector = RemoteSegmentCollector(db, grace_seconds=180)
    session = db.get_active_remote_work_session()
    assert collector.collect(BASE + 600, session) == 2
    apps = sorted(row["application"] for row in db.get_due_remote_segment_outbox())
    assert apps == ["chrome.exe", "code.exe"]


def test_successive_collection_passes_never_overlap(tmp_path: Path) -> None:
    db = _db(tmp_path)
    _open_session(db)
    for offset in range(0, 301, 30):
        _record(db, BASE + offset)

    collector = RemoteSegmentCollector(db, grace_seconds=180)
    session = db.get_active_remote_work_session()
    assert collector.collect(BASE + 400, session) == 1

    _record(db, BASE + 250)
    assert collector.collect(BASE + 700, session) == 1

    rows = sorted(db.get_due_remote_segment_outbox(), key=lambda row: row["original_start_epoch"])
    assert len(rows) == 2
    assert rows[0]["original_end_epoch"] <= rows[1]["original_start_epoch"]


def test_a_meeting_window_marks_every_segment_even_with_another_app_in_front(
    tmp_path: Path,
) -> None:
    """The activity-state row follows the call; the app row follows the app.

    The owner left a Meet call open while using other windows and saw only the
    one minute where Meet was in front marked as a meeting. Every Segment
    inside the open session must carry ``isMeeting: true`` while keeping its
    real ``application``/``context``.
    """
    db = _db(tmp_path)
    _open_session(db)
    db.start_session("meeting", "auto", BASE, note="اجتماع · Google Meet على chrome.exe")
    _record(db, BASE, "Code.exe")
    _record(db, BASE + 30, "WhatsApp.Root.exe")

    collector = RemoteSegmentCollector(db, grace_seconds=180, include_context=True)
    session = db.get_active_remote_work_session()
    assert collector.collect(BASE + 300, session) >= 1

    rows = sorted(
        db.get_due_remote_segment_outbox(), key=lambda row: row["original_start_epoch"]
    )
    assert rows
    for row in rows:
        payload = json.loads(row["payload_json"])
        assert payload["isMeeting"] is True
        assert payload["meetingProvider"] == "Google Meet"
    assert {row["application"] for row in rows} == {"Code.exe", "WhatsApp.Root.exe"}


def test_no_meeting_session_means_no_meeting_flag(tmp_path: Path) -> None:
    db = _db(tmp_path)
    _open_session(db)
    _record(db, BASE, "Code.exe")

    collector = RemoteSegmentCollector(db, grace_seconds=180, include_context=True)
    session = db.get_active_remote_work_session()
    assert collector.collect(BASE + 300, session) == 1
    [row] = db.get_due_remote_segment_outbox()
    payload = json.loads(row["payload_json"])
    assert payload.get("isMeeting", False) is False
    assert "meetingProvider" not in payload


def test_meeting_flag_is_not_sent_to_a_server_without_activity_context(tmp_path: Path) -> None:
    """``activityContextEnabled`` is the capability gate for the new fields."""
    db = _db(tmp_path)
    _open_session(db)
    db.start_session("meeting", "auto", BASE, note="Meeting · Google Meet on chrome.exe")
    _record(db, BASE, "Code.exe")

    collector = RemoteSegmentCollector(db, grace_seconds=180, include_context=False)
    session = db.get_active_remote_work_session()
    assert collector.collect(BASE + 300, session) == 1
    [row] = db.get_due_remote_segment_outbox()
    payload = json.loads(row["payload_json"])
    assert "isMeeting" not in payload
    assert "meetingProvider" not in payload


def test_a_prohibited_session_still_collects(tmp_path: Path) -> None:
    """Decision 1a: ``trackerAllowed`` no longer gates Segment collection.

    The flag used to drop every Segment for the session, which left a remote
    employee with a clock running and nothing recorded. Since decision 1a the
    collector records the session like any other; the column is still stored so
    the tray can report it.
    """
    db = _db(tmp_path)
    _open_session(db, allowed=False)
    _record(db, BASE)

    collector = RemoteSegmentCollector(db, grace_seconds=180)
    session = db.get_active_remote_work_session()
    assert collector.collect(BASE + 600, session) == 1
    rows = db.get_due_remote_segment_outbox()
    assert len(rows) == 1
    assert rows[0]["attendance_id"] == "900"


def test_discard_removes_held_evidence_and_events_for_the_session(tmp_path: Path) -> None:
    db = _db(tmp_path)
    _open_session(db)
    _record(db, BASE)
    db.record_input_event(BASE + 1, app_name="local-only.exe")
    collector = RemoteSegmentCollector(db, grace_seconds=180)
    session = db.get_active_remote_work_session()
    assert collector.collect(BASE + 600, session) == 1

    removed = collector.discard("900")
    assert removed >= 2
    assert db.get_due_remote_segment_outbox() == []
    assert db.get_due_remote_event_outbox() == []
    # Only evidence attributed to the prohibited attendance is discarded.
    details = db.get_input_events_with_remote_details(BASE, BASE + 2)
    assert len(details) == 1
    assert details[0][1] == "local-only.exe"
    assert details[0][4] is None


def test_raw_events_enter_the_durable_outbox(tmp_path: Path) -> None:
    db = _db(tmp_path)
    _open_session(db)
    _record(db, BASE)
    _record(db, BASE + 10)
    rows = db.get_due_remote_event_outbox()
    assert [row["event_ts"] for row in rows] == [BASE, BASE + 10]


def test_closed_session_flush_uses_original_event_instants(tmp_path: Path) -> None:
    db = _db(tmp_path)
    _open_session(db)
    _record(db, BASE)
    _record(db, BASE + 10)
    db.clear_active_remote_work_sessions(source="signalr")

    collector = RemoteSegmentCollector(db, grace_seconds=180)
    assert collector.flush(BASE + 50, "900") == 1
    rows = db.get_due_remote_segment_outbox()
    assert rows[0]["original_start_epoch"] == BASE
    # INT-035: the tail is clipped at ``now`` (BASE + 50), never at
    # ``last_input + grace`` (BASE + 190), which would end in the future.
    assert rows[0]["original_end_epoch"] == BASE + 50


def test_a_flushed_segment_never_ends_in_the_future(tmp_path: Path) -> None:
    """INT-035: a 900 s idle threshold used to end the Segment 900 s ahead."""
    db = _db(tmp_path)
    _open_session(db)
    _record(db, BASE)
    _record(db, BASE + 10)

    collector = RemoteSegmentCollector(db, grace_seconds=900)
    assert collector.flush(BASE + 20, "900") == 1
    [row] = db.get_due_remote_segment_outbox()

    assert row["original_end_epoch"] <= BASE + 20
    payload = json.loads(row["payload_json"])
    ended = datetime.fromisoformat(str(payload["endedAtUtc"]).replace("Z", "+00:00"))
    assert ended.timestamp() <= BASE + 20


def test_segment_is_split_at_server_24_hour_limit(tmp_path: Path) -> None:
    db = _db(tmp_path)
    _open_session(db)
    for offset in range(0, 50 * 60 * 60, 60):
        _record(db, BASE + offset)

    collector = RemoteSegmentCollector(db, grace_seconds=180)
    session = db.get_active_remote_work_session()
    assert collector.collect(BASE + 50 * 60 * 60, session) >= 1
    rows = db.get_due_remote_segment_outbox()
    assert len(rows) >= 2
    assert all(row["original_end_epoch"] - row["original_start_epoch"] <= 24 * 60 * 60 for row in rows)


def test_config_defaults_do_not_change_for_collection() -> None:
    # Guard: the collector uses the existing local grace period only as a
    # boundary heuristic; it never rewrites local settings.
    config = Config()
    # The local fallback mirrors the Server default (180 s); the collector only
    # uses it as a boundary heuristic and must never rewrite it.
    assert config.grace_period_seconds == 180


def test_temporary_directory_is_isolated() -> None:
    with tempfile.TemporaryDirectory() as folder:
        db = Database(Path(folder) / "data.db")
        assert db.get_due_remote_segment_outbox() == []
