"""HTTP transport for Remote Work evidence and optional finality metadata."""

from __future__ import annotations

import json

import pytest

from time_tracker.system import tts_api
from time_tracker.system.tts_auth import TrackerAuthProfile, TrackerAuthSession


class _Response:
    def __init__(self, value: object) -> None:
        self._body = json.dumps(value).encode("utf-8")

    def __enter__(self) -> _Response:
        return self

    def __exit__(self, *_args: object) -> None:
        return None

    def read(self) -> bytes:
        return self._body


def _session() -> TrackerAuthSession:
    profile = TrackerAuthProfile(
        "tenant",
        "employee@example.com",
        "device-id",
        "device-token",
        "https://apiv2.bussma.com",
    )
    return TrackerAuthSession(profile, "access-token", None, "employee-1", "Employee One", profile.email)


def test_segment_upload_uses_the_approved_payload_and_parses_results(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, object] = {}
    response = {
        "ok": True,
        "batchId": "batch-1",
        "serverTimeUtc": "2026-11-27T07:30:00Z",
        "results": [
            {
                "segmentId": "segment-1",
                "status": "saved",
                "attendanceId": 123,
                "projectId": 25,
                "code": None,
            },
            {
                "segmentId": "segment-2",
                "status": "refused",
                "attendanceId": 123,
                "projectId": 25,
                "code": "tracker_not_allowed",
            },
        ],
        "session": {
            "attendanceId": 123,
            "projectId": 25,
            "projectName": "ERP Project",
            "checkInUtc": "2026-11-27T07:00:00Z",
            "open": True,
            "trackerAllowed": True,
        },
    }

    def fake_urlopen(request: object, timeout: int) -> _Response:
        captured["request"] = request
        return _Response(response)

    monkeypatch.setattr(tts_api, "urlopen", fake_urlopen)

    segments = [
        {
            "segmentId": "segment-1",
            "attendanceId": 123,
            "application": "chrome.exe",
            "startedAtUtc": "2026-11-27T07:00:00.000Z",
            "endedAtUtc": "2026-11-27T07:30:00.000Z",
        }
    ]
    result = tts_api.TrackerApiClient(_session()).upload_activity_segments("batch-1", segments)

    request = captured["request"]
    assert request.full_url == "https://apiv2.bussma.com/api/Attendance/tracker/activity-segments"
    assert request.get_method() == "POST"
    assert json.loads(request.data) == {"batchId": "batch-1", "segments": segments}
    assert [item.status for item in result.results] == ["saved", "refused"]
    assert result.results[1].code == "tracker_not_allowed"
    assert result.session is not None and result.session.tracker_allowed is True
    assert result.server_time_utc == "2026-11-27T07:30:00.000Z"


def test_event_upload_uses_unix_seconds_and_parses_per_event_results(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, object] = {}
    response = {
        "batchId": "batch-2",
        "results": [
            {"ts": 1764226800, "status": "saved", "code": None},
            {"ts": 1764226860, "status": "outside", "code": None},
        ],
        "serverTimeUtc": "2026-11-27T07:30:00Z",
    }

    def fake_urlopen(request: object, timeout: int) -> _Response:
        captured["request"] = request
        return _Response(response)

    monkeypatch.setattr(tts_api, "urlopen", fake_urlopen)

    events = [{"ts": 1764226800, "app": "chrome.exe", "source": "input"}]
    result = tts_api.TrackerApiClient(_session()).upload_events("batch-2", events)

    request = captured["request"]
    assert request.full_url == "https://apiv2.bussma.com/api/Attendance/tracker/events"
    assert json.loads(request.data) == {"batchId": "batch-2", "events": events}
    assert [item.ts for item in result.results] == [1764226800, 1764226860]
    assert result.results[1].status == "outside"


def test_hello_finality_metadata_is_optional_and_tolerated() -> None:
    base = {
        "session": None,
        "settings": None,
        "shift": None,
        "holidays": [],
        "serverTimeUtc": "2026-11-27T07:30:00Z",
    }
    without = tts_api.parse_hello(dict(base))
    assert without.is_final is None
    assert without.final_at_utc is None
    assert without.result_version is None

    with_finality = tts_api.parse_hello(
        {
            **base,
            "isFinal": True,
            "finalAtUtc": "2026-11-28T15:30:00Z",
            "resultVersion": 4,
        }
    )
    assert with_finality.is_final is True
    assert with_finality.final_at_utc == "2026-11-28T15:30:00.000Z"
    assert with_finality.result_version == 4
