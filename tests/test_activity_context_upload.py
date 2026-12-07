"""Server-side visibility of the browser tab / meeting label.

The Desktop already shows ``chrome.exe · YouTube`` locally. These tests cover
the second half: getting that label to the Server **without** ever sending a
payload an older Server cannot read, and without sending a window title.
"""

from __future__ import annotations

import json
import tempfile
from datetime import datetime, timezone
from pathlib import Path

from time_tracker.core.database import Database
from time_tracker.core.meeting_detect import meeting_provider_for
from time_tracker.core.remote_capture import RemoteSegmentCollector, segment_wire_payload
from time_tracker.system.tts_api import parse_settings

BASE = 1_764_000_000


def _iso(epoch: int) -> str:
    return (
        datetime.fromtimestamp(epoch, tz=timezone.utc)
        .isoformat(timespec="milliseconds")
        .replace("+00:00", "Z")
    )


def _db(tmp_path: Path) -> Database:
    db = Database(tmp_path / "data.db")
    db.save_remote_work_session(
        attendance_id="900",
        project_id="25",
        project_name="ERP Project",
        check_in_utc=_iso(BASE),
        is_open=True,
        tracker_allowed=True,
        source="hello",
    )
    return db


def _record(db: Database, epoch: int, app: str = "chrome.exe", context: str = "") -> None:
    db.record_input_event(
        epoch,
        app_name=app,
        source="input",
        remote_attendance_id="900",
        remote_project_id="25",
        remote_project_name="ERP Project",
        context=context,
    )


# ---------------------------------------------------------------------------
# Wire payload
# ---------------------------------------------------------------------------


def test_payload_without_context_is_byte_identical_to_the_old_contract() -> None:
    payload = segment_wire_payload(
        segment_id="s1",
        attendance_id="900",
        application="chrome.exe",
        start_utc="2025-11-24T10:40:00.000Z",
        end_utc="2025-11-24T10:45:00.000Z",
    )
    assert payload == {
        "segmentId": "s1",
        "attendanceId": 900,
        "application": "chrome.exe",
        "startedAtUtc": "2025-11-24T10:40:00.000Z",
        "endedAtUtc": "2025-11-24T10:45:00.000Z",
    }


def test_payload_carries_the_tab_label_when_present() -> None:
    payload = segment_wire_payload(
        segment_id="s1",
        attendance_id="900",
        application="chrome.exe",
        start_utc="2025-11-24T10:40:00.000Z",
        end_utc="2025-11-24T10:45:00.000Z",
        context="YouTube",
    )
    assert payload["context"] == "YouTube"
    assert payload["isMeeting"] is False
    assert "meetingProvider" not in payload


def test_payload_marks_a_meeting_with_its_provider() -> None:
    payload = segment_wire_payload(
        segment_id="s1",
        attendance_id="900",
        application="chrome.exe",
        start_utc="2025-11-24T10:40:00.000Z",
        end_utc="2025-11-24T10:45:00.000Z",
        context="Google Meet",
        is_meeting=True,
        meeting_provider="Google Meet",
    )
    assert payload["context"] == "Google Meet"
    assert payload["isMeeting"] is True
    assert payload["meetingProvider"] == "Google Meet"


def test_meeting_provider_vocabulary_is_closed() -> None:
    assert meeting_provider_for("Google Meet") == "Google Meet"
    assert meeting_provider_for("Zoom") == "Zoom"
    assert meeting_provider_for("YouTube") is None
    assert meeting_provider_for("How to schedule a Zoom meeting") is None
    assert meeting_provider_for("") is None
    assert meeting_provider_for(None) is None


# ---------------------------------------------------------------------------
# Collector honours the Server capability
# ---------------------------------------------------------------------------


def test_collector_sends_the_label_only_when_the_server_announces_it(tmp_path: Path) -> None:
    db = _db(tmp_path)
    _record(db, BASE, context="YouTube")
    _record(db, BASE + 10, context="YouTube")
    _record(db, BASE + 60, context="YouTube")
    _record(db, BASE + 200, context="Google Meet")
    _record(db, BASE + 210, context="Google Meet")

    off = RemoteSegmentCollector(db, grace_seconds=180)
    session = db.get_active_remote_work_session()
    assert off.collect(BASE + 900, session) == 1
    payload = json.loads(db.get_due_remote_segment_outbox()[0]["payload_json"])
    assert "context" not in payload

    db.set_setting("remote_segment_cursor_epoch", "0")
    for row in db.get_due_remote_segment_outbox():
        db.delete_remote_segment(row["segment_id"])

    on = RemoteSegmentCollector(db, grace_seconds=180, include_context=True)
    assert on.collect(BASE + 900, session) == 2
    payloads = [
        json.loads(row["payload_json"]) for row in db.get_due_remote_segment_outbox()
    ]
    labels = sorted(p["context"] for p in payloads)
    assert labels == ["Google Meet", "YouTube"]
    meeting = [p for p in payloads if p.get("isMeeting")]
    assert len(meeting) == 1
    assert meeting[0]["meetingProvider"] == "Google Meet"


def test_a_native_meeting_client_is_marked_as_a_meeting(tmp_path: Path) -> None:
    db = _db(tmp_path)
    _record(db, BASE, app="zoom.exe", context="Zoom")
    _record(db, BASE + 10, app="zoom.exe", context="Zoom")

    collector = RemoteSegmentCollector(db, grace_seconds=180, include_context=True)
    session = db.get_active_remote_work_session()
    assert collector.collect(BASE + 900, session) == 1
    payload = json.loads(db.get_due_remote_segment_outbox()[0]["payload_json"])
    assert payload["application"] == "zoom.exe"
    assert payload["isMeeting"] is True
    assert payload["meetingProvider"] == "Zoom"


def test_the_label_survives_a_stored_segment_lookup(tmp_path: Path) -> None:
    db = _db(tmp_path)
    _record(db, BASE, context="YouTube")
    collector = RemoteSegmentCollector(db, grace_seconds=180, include_context=True)
    session = db.get_active_remote_work_session()
    collector.collect(BASE + 900, session)

    row = db.get_due_remote_segment_outbox()[0]
    stored = db.get_remote_segment(row["segment_id"])
    assert stored is not None
    assert stored["context"] == "YouTube"


# ---------------------------------------------------------------------------
# Settings capability parsing
# ---------------------------------------------------------------------------


def _settings_payload(**extra: object) -> dict[str, object]:
    payload: dict[str, object] = {
        "trackingEnabled": True,
        "appTracking": True,
        "idleThresholdSeconds": 180,
        "presenceCheckMinutes": 3,
    }
    payload.update(extra)
    return payload


def test_an_older_server_keeps_working_without_the_capability_field() -> None:
    settings = parse_settings(_settings_payload())
    assert settings is not None
    assert settings.activity_context_enabled is False


def test_the_capability_is_read_leniently() -> None:
    assert parse_settings(_settings_payload(activityContextEnabled=True)).activity_context_enabled is True
    assert parse_settings(_settings_payload(activityContextEnabled=False)).activity_context_enabled is False
    # A non-boolean is ignored rather than trusted or rejected.
    assert parse_settings(_settings_payload(activityContextEnabled="yes")).activity_context_enabled is False
