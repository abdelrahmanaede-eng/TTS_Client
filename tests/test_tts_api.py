from __future__ import annotations

import io
import json
from datetime import date
from urllib.error import HTTPError, URLError

import pytest

from time_tracker.system import tts_api
from time_tracker.core.config import APP_VERSION
from time_tracker.system.tts_auth import (
    TrackerAuthError,
    TrackerAuthProfile,
    TrackerAuthSession,
)


class _Response:
    def __init__(self, value: object) -> None:
        self._body = json.dumps(value).encode("utf-8")

    def __enter__(self) -> _Response:
        return self

    def __exit__(self, *_args: object) -> None:
        return None

    def read(self) -> bytes:
        return self._body


def _session(access_token: str = "access-token", device_token: str = "device-token") -> TrackerAuthSession:
    profile = TrackerAuthProfile(
        "tenant",
        "employee@example.com",
        "device-id",
        device_token,
        "https://apiv2.bussma.com",
    )
    return TrackerAuthSession(profile, access_token, None, "employee-1", "Employee One", profile.email)


def test_hello_sends_documented_payload_and_parses_server_state(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, object] = {}
    response = {
        "session": {
            "attendanceId": "attendance-1",
            "projectId": 42,
            "projectName": "ERP Project",
            "checkInUtc": "2026-11-26T08:00:00Z",
            "open": True,
            "trackerAllowed": True,
        },
        "settings": {
            "trackingEnabled": True,
            "appTracking": False,
            "idleThresholdSeconds": 180,
            "presenceCheckMinutes": 3,
        },
        "shift": {
            "date": "2026-11-26",
            "start": "09:30",
            "end": "17:30",
            "timeZoneId": "Africa/Cairo",
            "isDayOff": False,
            "startUtc": "2026-11-26T07:30:00Z",
            "endUtc": "2026-11-26T15:30:00Z",
        },
        "holidays": [{"startDate": "2026-12-01", "endDate": "2026-12-01", "name": "Holiday"}],
        "serverTimeUtc": "2026-11-26T08:00:00Z",
    }

    def fake_urlopen(request: object, timeout: int) -> _Response:
        captured["request"] = request
        captured["timeout"] = timeout
        return _Response(response)

    monkeypatch.setattr(tts_api, "urlopen", fake_urlopen)
    monkeypatch.setattr(tts_api, "local_time_zone_id", lambda: "Africa/Cairo")

    result = tts_api.TrackerApiClient(_session()).hello()

    request = captured["request"]
    assert request.full_url == "https://apiv2.bussma.com/api/Attendance/tracker/hello"
    assert request.get_method() == "POST"
    assert request.get_header("Authorization") == "Bearer access-token"
    assert request.get_header("X-tenant") == "tenant"
    assert json.loads(request.data) == {"clientVersion": APP_VERSION, "timeZoneId": "Africa/Cairo"}
    assert result.session is not None
    assert result.session.project_name == "ERP Project"
    assert result.settings is not None
    assert result.settings.app_tracking is False
    assert result.shift is not None and result.shift.start_utc == "2026-11-26T07:30:00Z"
    assert result.holidays[0].name == "Holiday"


def test_get_current_session_uses_documented_http_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, object] = {}

    def fake_urlopen(request: object, timeout: int) -> _Response:
        captured["request"] = request
        return _Response(None)

    monkeypatch.setattr(tts_api, "urlopen", fake_urlopen)

    result = tts_api.TrackerApiClient(_session()).get_current_session()

    request = captured["request"]
    assert request.full_url == "https://apiv2.bussma.com/api/Attendance/tracker/current"
    assert request.get_method() == "GET"
    assert request.data is None
    assert result is None


def test_get_attendance_state_parses_active_clock_in_and_overtime(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, object] = {}
    response = {
        "state": "CLOCKED_IN",
        "attendanceId": 123,
        "clockOutAtUtc": None,
        "canClockInWithOvertime": True,
        "overtimeRequestId": 456,
        "evaluatedAtUtc": "2026-11-29T11:00:00Z",
    }

    def fake_urlopen(request: object, timeout: int) -> _Response:
        captured["request"] = request
        return _Response(response)

    monkeypatch.setattr(tts_api, "urlopen", fake_urlopen)
    state = tts_api.TrackerApiClient(_session()).get_attendance_state()

    request = captured["request"]
    assert request.full_url == "https://apiv2.bussma.com/api/Attendance/state"
    assert request.get_method() == "GET"
    assert state.attendance_active is True
    assert state.can_clock_in_with_overtime is True
    assert state.overtime_request_id == "456"


def test_get_tracker_timeline_fetches_the_requested_day_and_parses_finality(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, object] = {}
    response = {
        "employeeId": "employee-1",
        "date": "2026-11-28",
        "rawDataAvailable": True,
        "sessions": [],
        "spans": [],
        "apps": [],
        "clientSessions": [],
        "segments": [],
        "isFinal": True,
        "finalAtUtc": "2026-11-29T08:00:00Z",
        "resultVersion": 7,
    }

    def fake_urlopen(request: object, timeout: int) -> _Response:
        captured["request"] = request
        return _Response(response)

    monkeypatch.setattr(tts_api, "urlopen", fake_urlopen)
    timeline = tts_api.TrackerApiClient(_session()).get_tracker_timeline(date(2026, 11, 28))

    request = captured["request"]
    assert request.full_url == "https://apiv2.bussma.com/api/Attendance/tracker/timeline?date=2026-11-28"
    assert timeline.work_date == "2026-11-28"
    assert timeline.is_final is True
    assert timeline.result_version == 7
    assert timeline.segments == (), "empty segments list should produce empty tuple"
    assert timeline.meetings == (), "an older Server omits meetings[] entirely"


def test_timeline_parses_pr212_attendance_meetings(monkeypatch: pytest.MonkeyPatch) -> None:
    response = {
        "employeeId": "employee-1",
        "date": "2026-12-13",
        "segments": [],
        "meetings": [
            {
                "attendanceId": 91,
                "projectId": 25,
                "startUtc": "2026-12-13T09:00:00.000Z",
                "endUtc": "2026-12-13T09:30:00.000Z",
            },
            {  # malformed: no end, must be skipped without failing the day
                "attendanceId": 92,
                "startUtc": "2026-12-13T10:00:00Z",
            },
        ],
    }
    monkeypatch.setattr(tts_api, "urlopen", lambda request, timeout: _Response(response))

    timeline = tts_api.TrackerApiClient(_session()).get_tracker_timeline(date(2026, 12, 13))

    assert len(timeline.meetings) == 1
    meeting = timeline.meetings[0]
    assert meeting.attendance_id == "91"
    assert meeting.project_id == "25"
    assert meeting.started_at_utc == "2026-12-13T09:00:00.000Z"
    assert meeting.ended_ts - meeting.started_ts == 1800


def test_timeline_normalises_every_server_segment_type() -> None:
    """INT-001: the Server's own vocabulary must map to styled template names."""
    segment_types = {
        "remote": "work",
        "Remote": "work",
        "worked": "work",
        "active": "work",
        "idle": "inactive",
        "inactive": "inactive",
        "meeting": "meeting",
        "overtime": "overtime",
        "break": "break",
        "pause": "break",
        "something-new": "unknown",
    }
    for wire_type, expected in segment_types.items():
        segment = tts_api._parse_timeline_segment(
            {
                "type": wire_type,
                "startedAtUtc": "2026-11-28T09:00:00Z",
                "endedAtUtc": "2026-11-28T10:00:00Z",
            }
        )
        assert segment is not None, wire_type
        assert segment.segment_type == expected, f"{wire_type} -> {segment.segment_type}"


def test_timeline_parses_meeting_and_worked_segments(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    response = {
        "employeeId": "employee-1",
        "date": "2026-11-28",
        "segments": [
            {
                "type": "worked",
                "startedAtUtc": "2026-11-28T07:00:00Z",
                "endedAtUtc": "2026-11-28T09:00:00Z",
                "application": "VS Code",
            },
            {
                "type": "meeting",
                "startedAtUtc": "2026-11-28T09:00:00Z",
                "endedAtUtc": "2026-11-28T10:00:00Z",
                "application": "Microsoft Teams",
                "note": "Sprint planning",
            },
            {
                "type": "idle",
                "startedAtUtc": "2026-11-28T10:00:00Z",
                "endedAtUtc": "2026-11-28T10:15:00Z",
            },
            # Segment with alternate key names and capitalised type
            {
                "segmentType": "Meeting",
                "startUtc": "2026-11-28T14:00:00Z",
                "endUtc": "2026-11-28T14:30:00Z",
                "application": "Zoom",
            },
            # Bad segment (no timestamps) — must be skipped silently
            {"type": "worked"},
        ],
    }

    def fake_urlopen(request: object, timeout: int) -> _Response:
        return _Response(response)

    monkeypatch.setattr(tts_api, "urlopen", fake_urlopen)
    timeline = tts_api.TrackerApiClient(_session()).get_tracker_timeline(date(2026, 11, 28))

    assert len(timeline.segments) == 4, f"Expected 4 parseable segments, got {len(timeline.segments)}"

    worked = timeline.segments[0]
    assert worked.segment_type == "work"
    assert worked.application == "VS Code"
    assert worked.started_ts > 0
    assert worked.ended_ts > worked.started_ts

    meeting = timeline.segments[1]
    assert meeting.segment_type == "meeting"
    assert meeting.application == "Microsoft Teams"
    assert meeting.note == "Sprint planning"

    idle = timeline.segments[2]
    assert idle.segment_type == "inactive"
    assert idle.application is None

    zoom = timeline.segments[3]
    assert zoom.segment_type == "meeting"
    assert zoom.application == "Zoom"


def test_timeline_segment_carries_the_context_label() -> None:
    """The Desktop sends ``context`` with every Segment; the timeline read
    echoes it back in some Server builds. Dropping it left the dashboard with
    "chrome.exe" and no way to tell which tab the block was."""
    with_context = tts_api._parse_timeline_segment(
        {
            "type": "worked",
            "startedAtUtc": "2026-11-28T09:00:00Z",
            "endedAtUtc": "2026-11-28T09:30:00Z",
            "application": "chrome.exe",
            "context": "YouTube",
        }
    )
    assert with_context is not None
    assert with_context.context == "YouTube"

    capitalised = tts_api._parse_timeline_segment(
        {
            "type": "meeting",
            "startedAtUtc": "2026-11-28T09:30:00Z",
            "endedAtUtc": "2026-11-28T10:00:00Z",
            "application": "chrome.exe",
            "Context": "Google Meet",
        }
    )
    assert capitalised is not None
    assert capitalised.context == "Google Meet"

    without = tts_api._parse_timeline_segment(
        {
            "type": "worked",
            "startedAtUtc": "2026-11-28T10:00:00Z",
            "endedAtUtc": "2026-11-28T10:30:00Z",
            "application": "Code.exe",
        }
    )
    assert without is not None
    assert without.context is None


def test_day_final_parser_requires_all_authoritative_fields() -> None:
    payload = {
        "workDate": "2026-11-28",
        "finalAtUtc": "2026-11-29T08:00:00Z",
        "resultVersion": 7,
    }
    assert tts_api.parse_day_final(payload)["resultVersion"] == 7

    with pytest.raises(tts_api.TrackerApiError):
        tts_api.parse_day_final({"workDate": "2026-11-28", "resultVersion": 7})


def test_get_official_employee_dashboard_fetches_supported_server_route(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, object] = {}
    response = {
        "employeeId": "employee-1",
        "employeeName": "Employee",
        "employeeCode": "E-1",
        "from": "2026-11-28",
        "to": "2026-11-28",
        "kpis": {
            "activeMinutes": 420,
            "idleMinutes": 30,
            "shiftMinutes": 480,
            "shiftCoveredPercent": 87.5,
            "activeRatioPercent": 93.3,
            "meetingMinutes": 15,
            "breakMinutes": 20,
            "overtimeMinutes": 60,
            "daysWorked": 1,
            "employeesActive": 1,
        },
        "days": [{"date": "2026-11-28", "activeMinutes": 420, "idleMinutes": 30}],
        "projects": [],
        "apps": [{"app": "chrome.exe", "minutes": 300, "percent": 71.4}],
    }

    def fake_urlopen(request: object, timeout: int) -> _Response:
        captured["request"] = request
        return _Response(response)

    monkeypatch.setattr(tts_api, "urlopen", fake_urlopen)
    dashboard = tts_api.TrackerApiClient(_session()).get_tracker_employee_dashboard(
        date(2026, 11, 28),
        date(2026, 11, 28),
    )

    request = captured["request"]
    assert request.full_url == (
        "https://apiv2.bussma.com/api/Attendance/tracker/dashboard/employee/me"
        "?from=2026-11-28&to=2026-11-28"
    )
    assert dashboard.kpis["activeMinutes"] == 420
    assert dashboard.days[0]["date"] == "2026-11-28"
    assert dashboard.apps[0]["app"] == "chrome.exe"


def test_official_employee_dashboard_parser_accepts_empty_arrays() -> None:
    dashboard = tts_api.parse_tracker_employee_dashboard({
        "employeeId": "employee-1",
        "employeeName": None,
        "employeeCode": None,
        "from": "2026-11-28",
        "to": "2026-11-28",
        "kpis": {},
        "days": [],
        "projects": [],
        "apps": [],
    })
    assert dashboard.employee_name is None
    assert dashboard.days == ()
    assert dashboard.projects == ()
    assert dashboard.apps == ()


def test_official_employee_dashboard_parser_rejects_invalid_lists() -> None:
    payload = {
        "employeeId": "employee-1",
        "from": "2026-11-28",
        "to": "2026-11-28",
        "kpis": {},
        "days": "not-an-array",
        "projects": [],
        "apps": [],
    }
    with pytest.raises(tts_api.TrackerApiError):
        tts_api.parse_tracker_employee_dashboard(payload)


def test_parse_utc_iso_normalizes_offset_and_rejects_naive_time() -> None:
    parsed = tts_api.parse_utc_iso("2026-11-27T09:30:00+02:00", "session checkInUtc")
    assert parsed is not None
    assert parsed.isoformat() == "2026-11-27T07:30:00+00:00"

    with pytest.raises(tts_api.TrackerApiError) as raised:
        tts_api.parse_utc_iso("2026-11-27T09:30:00", "session checkInUtc")
    assert raised.value.code == "invalid_response"


def test_unauthorized_request_refreshes_secure_device_token_and_retries(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    requests: list[object] = []
    saved_profiles: list[TrackerAuthProfile] = []
    refreshed_session = _session("new-access-token", "new-device-token")

    def fake_urlopen(request: object, timeout: int) -> _Response:
        requests.append(request)
        if len(requests) == 1:
            raise HTTPError(
                request.full_url,
                401,
                "Unauthorized",
                None,
                io.BytesIO(b'{"code":"unauthorized","detail":"Access token expired."}'),
            )
        return _Response(None)

    class _AuthClient:
        def __init__(self, server_url: str) -> None:
            assert server_url == "https://apiv2.bussma.com"

        def refresh(self, profile: TrackerAuthProfile) -> TrackerAuthSession:
            assert profile.device_token == "device-token"
            return refreshed_session

    monkeypatch.setattr(tts_api, "urlopen", fake_urlopen)
    monkeypatch.setattr(tts_api, "TrackerAuthClient", _AuthClient)
    monkeypatch.setattr(tts_api, "save_profile", saved_profiles.append)

    client = tts_api.TrackerApiClient(_session())
    assert client.get_current_session() is None

    assert requests[0].get_header("Authorization") == "Bearer access-token"
    assert requests[1].get_header("Authorization") == "Bearer new-access-token"
    assert saved_profiles == [refreshed_session.profile]
    assert client.session == refreshed_session


def test_revoked_device_invokes_reauthentication_handler(monkeypatch: pytest.MonkeyPatch) -> None:
    notifications: list[str] = []

    def fake_urlopen(request: object, timeout: int) -> None:
        raise HTTPError(
            request.full_url,
            401,
            "Unauthorized",
            None,
            io.BytesIO(b'{"code":"unauthorized","detail":"Access token expired."}'),
        )

    class _AuthClient:
        def __init__(self, server_url: str) -> None:
            pass

        def refresh(self, profile: TrackerAuthProfile) -> TrackerAuthSession:
            raise TrackerAuthError(401, "tracker.relogin_required", "Sign in again.")

    monkeypatch.setattr(tts_api, "urlopen", fake_urlopen)
    monkeypatch.setattr(tts_api, "TrackerAuthClient", _AuthClient)

    client = tts_api.TrackerApiClient(_session(), on_relogin_required=lambda: notifications.append("required"))

    with pytest.raises(tts_api.TrackerReauthenticationRequired):
        client.get_current_session()

    assert notifications == ["required"]


def test_network_failure_is_reported_as_temporary(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_urlopen(request: object, timeout: int) -> None:
        raise URLError("offline")

    monkeypatch.setattr(tts_api, "urlopen", fake_urlopen)

    with pytest.raises(tts_api.TrackerApiError) as raised:
        tts_api.TrackerApiClient(_session()).get_current_session()

    assert raised.value.code == "network_error"
    assert raised.value.is_temporary


def test_client_dashboard_endpoint_parses_server_payload(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, object] = {}
    response = {
        "selected_date": "2026-11-28",
        "available_dates": ["2026-11-28"],
        "days": {
            "2026-11-28": {
                "date_str": "2026-11-28",
                "worked_hours": 6.5,
                "worked_formatted": "6h 30m",
                "target_hours": 8.0,
                "progress_pct": 81.25,
                "remaining_hours": 1.5,
                "remaining_formatted": "1h 30m",
            }
        },
        "comparison": {"week": {"current": {"worked_hours": 30.0}}},
        "time_zone_id": "Africa/Cairo",
    }

    def fake_urlopen(request: object, timeout: int) -> _Response:
        captured["request"] = request
        return _Response(response)

    monkeypatch.setattr(tts_api, "urlopen", fake_urlopen)
    dashboard = tts_api.TrackerApiClient(_session()).get_client_dashboard(
        date(2026, 11, 28),
        time_zone_id="Africa/Cairo",
    )

    request = captured["request"]
    assert request.full_url == (
        "https://apiv2.bussma.com/api/Attendance/tracker/dashboard/client"
        "?date=2026-11-28&timeZoneId=Africa%2FCairo"
    )
    assert dashboard.selected_date == "2026-11-28"
    assert dashboard.time_zone_id == "Africa/Cairo"
    assert dashboard.days["2026-11-28"]["worked_hours"] == 6.5
    assert dashboard.comparison["week"]["current"]["worked_hours"] == 30.0


def test_client_dashboard_does_not_impose_the_device_time_zone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The Server owns the day boundary; the device zone must not override it.

    Sending ``timeZoneId`` unconditionally made the Server compute live (no
    stored summaries) and could disagree with the Admin dashboard on a device
    set to another zone.
    """
    captured: dict[str, object] = {}
    response = {
        "selected_date": "2026-11-28",
        "available_dates": ["2026-11-28"],
        "days": {"2026-11-28": {"date_str": "2026-11-28", "worked_hours": 1.0}},
        "comparison": {},
        "time_zone_id": "Africa/Cairo",
    }

    def fake_urlopen(request: object, timeout: int) -> _Response:
        captured["request"] = request
        return _Response(response)

    monkeypatch.setattr(tts_api, "urlopen", fake_urlopen)
    # If the client ever falls back to the device zone again, this makes it visible.
    monkeypatch.setattr(tts_api, "local_time_zone_id", lambda: "Europe/Berlin")

    tts_api.TrackerApiClient(_session()).get_client_dashboard(date(2026, 11, 28))

    request = captured["request"]
    assert request.full_url == (
        "https://apiv2.bussma.com/api/Attendance/tracker/dashboard/client?date=2026-11-28"
    )
    assert "timeZoneId" not in request.full_url


def test_client_dashboard_parser_rejects_invalid_payload() -> None:
    with pytest.raises(tts_api.TrackerApiError) as raised:
        tts_api.parse_tracker_client_dashboard({"selected_date": "2026-11-28", "days": "bad"})
    assert raised.value.code == "invalid_response"


# =====================================================================
# FR-01.3: allowed projects + Desktop Remote Overtime endpoints
# =====================================================================

_OVERTIME_OPTIONS = [
    {
        "projectId": 123,
        "name": "Remote Project",
        "workType": "remote",
        "isFlexible": True,
        "workFromHomeAllowed": True,
        "flexibleOnSite": False,
        "wfhRequestId": 9,
        "pendingWfhRequestId": None,
        "wfhRequestAllowedNow": True,
    },
    {
        "projectId": 456,
        "name": "Office Project",
        "workType": "on_site",
        "isFlexible": False,
        "workFromHomeAllowed": False,
        "flexibleOnSite": True,
        "wfhRequestId": None,
        "pendingWfhRequestId": None,
        "wfhRequestAllowedNow": False,
    },
]


def _capture(monkeypatch: pytest.MonkeyPatch, response: object) -> dict[str, object]:
    captured: dict[str, object] = {}

    def fake_urlopen(request: object, timeout: int) -> _Response:
        captured["request"] = request
        return _Response(response)

    monkeypatch.setattr(tts_api, "urlopen", fake_urlopen)
    return captured


def test_get_clock_in_options_parses_the_dto_and_keeps_every_project(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No client-side work-type filter: the Server's list is the list (§70)."""
    captured = _capture(monkeypatch, _OVERTIME_OPTIONS)

    options = tts_api.TrackerApiClient(_session()).get_clock_in_options()

    request = captured["request"]
    # The route is per-employee and answers 400 without ?userId=.
    assert request.full_url == (
        "https://apiv2.bussma.com/api/Attendance/clock-in/options?userId=employee-1"
    )
    assert request.get_method() == "GET"
    assert request.get_header("Authorization") == "Bearer access-token"
    assert request.get_header("X-tenant") == "tenant"
    assert [option.project_id for option in options] == [123, 456]
    assert options[0] == tts_api.TrackerProjectOption(
        project_id=123,
        name="Remote Project",
        work_type="remote",
        is_flexible=True,
        work_from_home_allowed=True,
        flexible_on_site=False,
        wfh_request_id=9,
        pending_wfh_request_id=None,
        wfh_request_allowed_now=True,
    )


#: A remote project and an on-site project that both allow work from home, which
#: is the live shape for the demo tenant (2026-12-03): the Server accepts a
#: remote clock-in on the on-site project too, so ``remote_only`` alone keeps
#: both and only ``exclude_on_site`` separates them.
_REMOTE_AND_ON_SITE = [
    {
        "projectId": 15,
        "name": "ai model",
        "workType": "remote",
        "isFlexible": False,
        "workFromHomeAllowed": True,
        "flexibleOnSite": False,
        "wfhRequestId": None,
        "pendingWfhRequestId": None,
        "wfhRequestAllowedNow": False,
        "trackerAllowed": False,
    },
    {
        "projectId": 13,
        "name": "AI TEAM",
        "workType": "on_site",
        "isFlexible": False,
        "workFromHomeAllowed": True,
        "flexibleOnSite": False,
        "wfhRequestId": None,
        "pendingWfhRequestId": None,
        "wfhRequestAllowedNow": False,
        "trackerAllowed": False,
    },
]


def test_remote_only_alone_keeps_an_on_site_project_that_allows_work_from_home(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The Server accepts a remote clock-in there, so it is not filtered out."""
    _capture(monkeypatch, _REMOTE_AND_ON_SITE)

    options = tts_api.TrackerApiClient(_session()).get_clock_in_options()

    assert [option.project_id for option in options] == [15, 13]


def test_an_on_site_project_is_returned_like_any_other(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """DECISIONS §70: the client no longer filters projects by work type."""
    _capture(monkeypatch, _REMOTE_AND_ON_SITE)

    options = tts_api.TrackerApiClient(_session()).get_clock_in_options()

    assert [option.project_id for option in options] == [15, 13]
    assert [option.is_on_site for option in options] == [False, True]


def test_is_on_site_covers_the_plan_and_the_flexible_on_site_flag() -> None:
    def option(**overrides: object) -> tts_api.TrackerProjectOption:
        values: dict[str, object] = {
            "project_id": 1,
            "name": "p",
            "work_type": "remote",
            "is_flexible": False,
            "work_from_home_allowed": True,
            "flexible_on_site": False,
            "wfh_request_id": None,
            "pending_wfh_request_id": None,
        }
        values.update(overrides)
        return tts_api.TrackerProjectOption(**values)  # type: ignore[arg-type]

    assert option().is_on_site is False
    assert option(work_type="on_site").is_on_site is True
    assert option(work_type="ON_SITE").is_on_site is True
    assert option(work_type=" on_site ").is_on_site is True
    # A flexible plan that still works at the site is on site.
    assert option(is_flexible=True, flexible_on_site=True).is_on_site is True
    # A flexible plan that is not tied to the site is not.
    assert option(is_flexible=True, flexible_on_site=False).is_on_site is False
    # A Server that sends no work type at all is not read as on site.
    assert option(work_type="").is_on_site is False


def test_create_overtime_request_sends_documented_payload(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured = _capture(monkeypatch, {
        "id": 456,
        "category": "afterShift",
        "status": "pending",
        "reason": "Deploy hotfix",
        "createdAtUtc": "2026-11-30T14:00:00Z",
        "canClockIn": True,
        "attendanceId": None,
        "projectId": 123,
        "workDate": "2026-11-30",
        "workType": "remote",
    })

    result = tts_api.TrackerApiClient(_session()).create_overtime_request(123, "  Deploy hotfix  ")

    request = captured["request"]
    assert request.full_url == "https://apiv2.bussma.com/api/Attendance/overtime-requests"
    assert request.get_method() == "POST"
    assert json.loads(request.data) == {"reason": "Deploy hotfix", "projectId": 123}
    assert result.request_id == 456
    assert result.can_clock_in is True
    assert result.work_type == "remote"


def test_create_overtime_request_rejects_empty_reason_without_network() -> None:
    with pytest.raises(tts_api.TrackerApiError) as raised:
        tts_api.TrackerApiClient(_session()).create_overtime_request(123, "   ")
    assert raised.value.code == "overtime.reason_required"


@pytest.mark.parametrize("code", [
    "overtime.outside_window",
    "overtime.work_type_mismatch",
    "overtime.conflicting_attendance",
])
def test_overtime_server_error_codes_are_propagated(
    monkeypatch: pytest.MonkeyPatch, code: str
) -> None:
    def fake_urlopen(request: object, timeout: int) -> None:
        raise HTTPError(
            request.full_url,
            400,
            "Bad Request",
            None,
            io.BytesIO(json.dumps({"code": code, "detail": "Rejected"}).encode("utf-8")),
        )

    monkeypatch.setattr(tts_api, "urlopen", fake_urlopen)
    with pytest.raises(tts_api.TrackerApiError) as raised:
        tts_api.TrackerApiClient(_session()).create_overtime_request(123, "reason")
    assert raised.value.code == code
    assert raised.value.message == "Rejected"


def test_clock_in_remote_overtime_sends_payload_and_parses_attendance_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured = _capture(monkeypatch, {
        "success": True,
        "attendanceId": 900,
        "projectId": 123,
        "message": None,
    })

    result = tts_api.TrackerApiClient(_session()).clock_in_remote_overtime(123, 456)

    request = captured["request"]
    assert request.full_url == "https://apiv2.bussma.com/api/Attendance/WorkFromHome"
    assert request.get_method() == "POST"
    # `userId` is mandatory: the Server's DTO declares a non-nullable `UserId`,
    # so [ApiController] refuses a body without it (INT-005, DECISIONS §64).
    assert json.loads(request.data) == {
        "projectId": 123,
        "overtimeRequestId": 456,
        "userId": "employee-1",
    }
    assert result.success is True
    assert result.attendance_id == "900"


def test_clock_out_remote_sends_full_payload(monkeypatch: pytest.MonkeyPatch) -> None:
    captured = _capture(monkeypatch, {
        "success": True,
        "attendanceId": 900,
        "clockOutAtUtc": "2026-11-30T15:00:00Z",
    })

    result = tts_api.TrackerApiClient(_session()).clock_out_remote(900)

    request = captured["request"]
    assert request.full_url == "https://apiv2.bussma.com/api/Attendance/clock-out"
    assert request.get_method() == "POST"
    # No "departure": an overtime clock-out is never scored as early by the
    # Server, and claiming "leavingEarly" would mis-describe a regular session.
    assert json.loads(request.data) == {
        "attendanceId": 900,
        "isWorkFromHome": True,
        "latitude": 0,
        "longitude": 0,
        "reason": "Stopped overtime from TTS Desktop",
        # Mandatory: the Server's DTO declares a non-nullable `UserId`, so
        # [ApiController] refuses a body without it (DECISIONS §64).
        "userId": "employee-1",
    }
    assert result.success is True
    assert result.attendance_id == "900"
    assert result.clock_out_at_utc == "2026-11-30T15:00:00.000Z"


def test_clock_out_remote_omits_an_unknown_employee_id(monkeypatch: pytest.MonkeyPatch) -> None:
    # A session without a user id cannot invent one; the request still goes out
    # (and the Server will say why it was refused) instead of raising here.
    captured = _capture(monkeypatch, {"success": True, "attendanceId": 900})
    profile = TrackerAuthProfile(
        "tenant", "employee@example.com", "device-id", "device-token", "https://apiv2.bussma.com"
    )
    session = TrackerAuthSession(profile, "access-token", None, None, "Employee One", profile.email)

    tts_api.TrackerApiClient(session).clock_out_remote(900)

    assert "userId" not in json.loads(captured["request"].data)


def test_clock_out_remote_sends_a_departure_only_when_asked(monkeypatch: pytest.MonkeyPatch) -> None:
    captured = _capture(monkeypatch, {"success": True, "attendanceId": 900})

    tts_api.TrackerApiClient(_session()).clock_out_remote(900, departure="break")

    assert json.loads(captured["request"].data)["departure"] == "break"


def test_clock_out_remote_rejects_an_unknown_departure(monkeypatch: pytest.MonkeyPatch) -> None:
    captured = _capture(monkeypatch, {"success": True, "attendanceId": 900})

    with pytest.raises(ValueError):
        tts_api.TrackerApiClient(_session()).clock_out_remote(900, departure="lunch")

    assert "request" not in captured


def test_clock_out_remote_sends_the_server_departure_casing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Callers may pass any casing; the Server always receives its own token."""
    for passed, expected in (
        ("leavingearly", "leavingEarly"),
        ("LEAVINGEARLY", "leavingEarly"),
        ("movingproject", "movingProject"),
        ("break", "break"),
    ):
        captured = _capture(monkeypatch, {"success": True, "attendanceId": 900})
        tts_api.TrackerApiClient(_session()).clock_out_remote(900, departure=passed)
        assert json.loads(captured["request"].data)["departure"] == expected


# ---------------------------------------------------------------------------
# F3: a quit says so in clockOutSource, beside departure
# ---------------------------------------------------------------------------
def test_a_quit_clock_out_carries_its_source(monkeypatch: pytest.MonkeyPatch) -> None:
    captured = _capture(monkeypatch, {"success": True, "attendanceId": 900})

    tts_api.TrackerApiClient(_session()).clock_out_remote(
        900,
        reason="Auto clock-out: TTS Desktop closed",
        departure="break",
        clock_out_source=tts_api.DESKTOP_QUIT_CLOCKOUT_SOURCE,
    )

    body = json.loads(captured["request"].data)
    assert body["clockOutSource"] == "desktop_quit"
    # Top level, beside the departure that stays as it is (the Server reads both).
    assert body["departure"] == "break"
    assert body["reason"] == "Auto clock-out: TTS Desktop closed"


def test_a_clock_out_without_a_source_sends_no_field(monkeypatch: pytest.MonkeyPatch) -> None:
    """The away guard and the overtime close are not quits and say nothing."""
    captured = _capture(monkeypatch, {"success": True, "attendanceId": 900})

    tts_api.TrackerApiClient(_session()).clock_out_remote(900, departure="break")

    assert "clockOutSource" not in json.loads(captured["request"].data)


def test_an_unknown_clock_out_source_still_goes_out(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The Server saves `manual` for anything it does not read; it must not fail."""
    captured = _capture(monkeypatch, {"success": True, "attendanceId": 900})

    tts_api.TrackerApiClient(_session()).clock_out_remote(900, clock_out_source="desktop_crash")

    assert json.loads(captured["request"].data)["clockOutSource"] == "desktop_crash"
    assert "will save `manual`" in caplog.text


# ---------------------------------------------------------------------------
# INT-003: dashboard calls get a longer timeout than the rest of the API
# ---------------------------------------------------------------------------

_DASHBOARD_PAYLOAD = {
    "selected_date": "2026-11-28",
    "days": {"2026-11-28": {}},
    "available_dates": ["2026-11-28"],
    "comparison": {},
}


def test_dashboard_calls_use_the_extended_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    timeouts: list[int] = []

    def fake_urlopen(request: object, timeout: int) -> _Response:
        timeouts.append(timeout)
        return _Response(_DASHBOARD_PAYLOAD)

    monkeypatch.setattr(tts_api, "urlopen", fake_urlopen)
    client = tts_api.TrackerApiClient(_session())
    client.get_client_dashboard(date(2026, 11, 28), "Africa/Cairo")

    assert timeouts == [tts_api.TRACKER_DASHBOARD_TIMEOUT_SECONDS]
    assert tts_api.TRACKER_DASHBOARD_TIMEOUT_SECONDS > tts_api.TRACKER_AUTH_TIMEOUT_SECONDS


def test_non_dashboard_calls_keep_the_default_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    timeouts: list[int] = []

    def fake_urlopen(request: object, timeout: int) -> _Response:
        timeouts.append(timeout)
        return _Response(None)

    monkeypatch.setattr(tts_api, "urlopen", fake_urlopen)
    tts_api.TrackerApiClient(_session()).get_current_session()

    assert timeouts == [tts_api.TRACKER_AUTH_TIMEOUT_SECONDS]


# ---------------------------------------------------------------------------
# INT-004: Retry-After is surfaced on the error and honoured by the uploader
# ---------------------------------------------------------------------------


def test_rate_limited_error_exposes_retry_after(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_urlopen(request: object, timeout: int) -> None:
        import email.message

        headers = email.message.Message()
        headers["Retry-After"] = "42"
        raise HTTPError(
            request.full_url,
            429,
            "Too Many Requests",
            headers,
            io.BytesIO(b'{"code":"rate_limited","detail":"Too many requests."}'),
        )

    monkeypatch.setattr(tts_api, "urlopen", fake_urlopen)

    with pytest.raises(tts_api.TrackerApiError) as caught:
        tts_api.TrackerApiClient(_session()).get_current_session()

    assert caught.value.status_code == 429
    assert caught.value.is_temporary is True
    assert caught.value.retry_after_seconds == 42


def test_missing_retry_after_is_none(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_urlopen(request: object, timeout: int) -> None:
        raise HTTPError(
            request.full_url,
            429,
            "Too Many Requests",
            None,
            io.BytesIO(b'{"code":"rate_limited","detail":"Too many requests."}'),
        )

    monkeypatch.setattr(tts_api, "urlopen", fake_urlopen)

    with pytest.raises(tts_api.TrackerApiError) as caught:
        tts_api.TrackerApiClient(_session()).get_current_session()

    assert caught.value.retry_after_seconds is None


def test_retry_after_helper_ignores_the_http_date_form() -> None:
    import email.message

    headers = email.message.Message()
    headers["Retry-After"] = "Wed, 21 Oct 2026 07:28:00 GMT"
    assert tts_api._parse_retry_after(headers) is None

    headers["Retry-After"] = "-5"
    assert tts_api._parse_retry_after(headers) is None


# ---------------------------------------------------------------------------
# INT-002: POST client-sessions wire shape and per-item acknowledgements
# ---------------------------------------------------------------------------


def test_upload_client_sessions_sends_the_documented_wire_shape(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, object] = {}

    def fake_urlopen(request: object, timeout: int) -> _Response:
        captured["url"] = request.full_url  # type: ignore[attr-defined]
        captured["body"] = json.loads(request.data.decode("utf-8"))  # type: ignore[attr-defined]
        return _Response(
            {"results": [{"clientSessionId": "12", "status": "saved", "attendanceId": 900, "code": None}]}
        )

    monkeypatch.setattr(tts_api, "urlopen", fake_urlopen)
    item = {
        "clientSessionId": "12",
        "type": "break",
        "source": "tray",
        "startTs": 1_764_000_000,
        "endTs": 1_764_000_600,
        "note": None,
        "reason": None,
        "isPause": True,
    }
    result = tts_api.TrackerApiClient(_session()).upload_client_sessions([item])

    assert str(captured["url"]).endswith("/api/Attendance/tracker/client-sessions")
    body = captured["body"]
    assert isinstance(body, dict)
    assert set(body.keys()) == {"sessions"}
    assert body["sessions"] == [item]
    assert result.results[0].client_session_id == "12"
    assert result.results[0].status == "saved"
    assert result.results[0].attendance_id == "900"
    assert result.results[0].code is None


def test_meeting_client_session_sends_project_ids_and_parses_meeting_attendance_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, object] = {}

    def fake_urlopen(request: object, timeout: int) -> _Response:
        captured["body"] = json.loads(request.data.decode("utf-8"))  # type: ignore[attr-defined]
        return _Response(
            {
                "results": [
                    {
                        "clientSessionId": "pc1:9",
                        "status": "saved",
                        "attendanceId": 7,
                        "meetingAttendanceId": 431,
                        "code": None,
                    }
                ]
            }
        )

    monkeypatch.setattr(tts_api, "urlopen", fake_urlopen)
    item = {
        "clientSessionId": "pc1:9",
        "type": "meeting",
        "source": "tray",
        "startTs": 1_790_000_000,
        "endTs": 1_790_001_800,
        "note": None,
        "reason": None,
        "isPause": False,
        "remoteProjectId": 7,
        "meetingProjectId": 12,
    }
    result = tts_api.TrackerApiClient(_session()).upload_client_sessions([item])

    assert captured["body"]["sessions"] == [item]
    assert result.results[0].meeting_attendance_id == "431"


def test_client_session_result_parses_null_id_and_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        tts_api,
        "urlopen",
        lambda request, timeout: _Response(
            {"results": [{"clientSessionId": None, "status": "refused", "attendanceId": None, "code": "event_invalid"}]}
        ),
    )
    result = tts_api.TrackerApiClient(_session()).upload_client_sessions([])

    assert result.results[0].client_session_id is None
    assert result.results[0].status == "refused"
    assert result.results[0].attendance_id is None
    assert result.results[0].code == "event_invalid"
    assert result.results[0].meeting_attendance_id is None  # additive field absent on old servers


def test_client_session_batch_response_without_results_is_invalid(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(tts_api, "urlopen", lambda request, timeout: _Response({"unexpected": True}))

    with pytest.raises(tts_api.TrackerApiError) as caught:
        tts_api.TrackerApiClient(_session()).upload_client_sessions([])

    assert caught.value.code == "invalid_response"


# ---------------------------------------------------------------------------
# A clock-out for an already-closed attendance is a success, not a failure
# ---------------------------------------------------------------------------


def _raise_http_error(monkeypatch: pytest.MonkeyPatch, code: str, status: int = 400) -> None:
    def fake_urlopen(request: object, timeout: int) -> object:
        raise tts_api.HTTPError(
            "https://apiv2.bussma.com/api/Attendance/clock-out",
            status,
            "Bad Request",
            {},  # type: ignore[arg-type]
            io.BytesIO(json.dumps({"code": code, "detail": "no session"}).encode("utf-8")),
        )

    monkeypatch.setattr(tts_api, "urlopen", fake_urlopen)


@pytest.mark.parametrize(
    "code",
    ["AlreadyClockedOut", "already_clocked_out", "attendance.already_clocked_out"],
)
def test_clock_out_remote_treats_an_already_closed_attendance_as_success(
    monkeypatch: pytest.MonkeyPatch, code: str
) -> None:
    # The Server's no-contact rule may close the attendance first; reporting
    # that as a failure would show a sync error for a clock-out that happened.
    _raise_http_error(monkeypatch, code)

    result = tts_api.TrackerApiClient(_session()).clock_out_remote(900)

    assert result.success is True
    assert result.attendance_id == "900"
    assert result.clock_out_at_utc is None


def test_clock_out_remote_treats_no_open_attendance_as_success(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Without an attendanceId the Server answers NoOpenAttendance instead.
    _raise_http_error(monkeypatch, "NoOpenAttendance")

    assert tts_api.TrackerApiClient(_session()).clock_out_remote(900).success is True


def test_clock_out_remote_still_raises_for_real_failures(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _raise_http_error(monkeypatch, "EarlyReasonRequired", status=422)

    with pytest.raises(tts_api.TrackerApiError) as excinfo:
        tts_api.TrackerApiClient(_session()).clock_out_remote(900)

    assert excinfo.value.code == "EarlyReasonRequired"


def test_is_already_closed_error_matching() -> None:
    assert tts_api.is_already_closed_error("AlreadyClockedOut") is True
    assert tts_api.is_already_closed_error("NoOpenAttendance") is True
    assert tts_api.is_already_closed_error("tracker.no_open_attendance") is True
    assert tts_api.is_already_closed_error("EarlyReasonRequired") is False
    assert tts_api.is_already_closed_error("") is False
    assert tts_api.is_already_closed_error(None) is False


def test_clock_out_reads_the_server_succeeded_field(monkeypatch: pytest.MonkeyPatch) -> None:
    # The Server answers with ``succeeded``; reading only ``success`` defaulted
    # a ``succeeded: false`` answer to True and hid real failures.
    captured = _capture(monkeypatch, {
        "succeeded": True,
        "status": "AlreadyClockedOut",
        "attendanceId": 900,
        "clockOutAtUtc": "2026-11-30T15:00:00Z",
    })

    result = tts_api.TrackerApiClient(_session()).clock_out_remote(900)

    assert captured["request"] is not None
    assert result.success is True
    assert result.attendance_id == "900"
    assert result.clock_out_at_utc == "2026-11-30T15:00:00.000Z"


def test_clock_out_treats_no_open_attendance_200_as_success(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Without an attendanceId the Server answers 200 with succeeded=false and
    # status=NoOpenAttendance: the same "nothing to close" outcome.
    _capture(monkeypatch, {"succeeded": False, "status": "NoOpenAttendance"})

    assert tts_api.TrackerApiClient(_session()).clock_out_remote(900).success is True


def test_clock_out_does_not_swallow_a_real_200_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A 200 with succeeded=false for any other reason must stay a failure.
    _capture(monkeypatch, {"succeeded": False, "status": "EarlyReasonRequired"})

    result = tts_api.TrackerApiClient(_session()).clock_out_remote(900)

    assert result.success is False
    assert result.message == "EarlyReasonRequired"


# ---------------------------------------------------------------------------
# INT-038: the plans endpoint pages, and it defaults to 10 rows
# ---------------------------------------------------------------------------


def _plan_payload(index: int) -> dict[str, object]:
    return {
        "projectId": index,
        "projectName": f"Project {index}",
        "workType": "remote",
        "trackerAllowed": True,
        "clockIn": "09:00:00",
        "clockOut": "17:00:00",
    }


def test_attendance_plans_are_requested_with_the_largest_page(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured = _capture(monkeypatch, {"data": [_plan_payload(1)], "totalCount": 1})

    tts_api.TrackerApiClient(_session()).get_my_attendance_plans()

    assert "pageSize=100" in str(captured["request"].full_url)


def test_every_attendance_plan_is_read_across_pages(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Twelve plans used to come back as ten (INT-038)."""
    pages = {
        1: {"data": [_plan_payload(index) for index in range(1, 11)], "totalCount": 12},
        2: {"data": [_plan_payload(11), _plan_payload(12)], "totalCount": 12},
    }
    requested: list[str] = []

    def fake_urlopen(request: object, timeout: int) -> _Response:
        url = str(getattr(request, "full_url", ""))
        requested.append(url)
        page = int(url.split("page=")[1].split("&")[0])
        return _Response(pages[page])

    monkeypatch.setattr(tts_api, "urlopen", fake_urlopen)

    plans = tts_api.TrackerApiClient(_session()).get_my_attendance_plans()

    assert [plan.project_id for plan in plans] == [str(index) for index in range(1, 13)]
    assert len(requested) == 2


def test_attendance_plans_pagination_stops_on_duplicate_pages(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A Server repeating rows must not make the loop walk to the page cap."""
    duplicate_page = [_plan_payload(index) for index in range(1, 11)]
    requested: list[str] = []

    def fake_urlopen(request: object, timeout: int) -> _Response:
        url = str(getattr(request, "full_url", ""))
        requested.append(url)
        # totalCount never matches the deduplicated count.
        return _Response({"data": duplicate_page, "totalCount": 25})

    monkeypatch.setattr(tts_api, "urlopen", fake_urlopen)

    plans = tts_api.TrackerApiClient(_session()).get_my_attendance_plans()

    assert len(plans) == 10
    assert len(requested) == 2


def test_employee_display_name_is_read_from_the_signed_in_employee(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """F2: the tray needs the name, and the Server answers it for the employee."""
    captured: dict[str, object] = {}

    def fake_urlopen(request: object, timeout: int) -> _Response:
        captured["request"] = request
        return _Response({"id": "employee-1", "displayName": "  Rana Remote  ", "email": "x@y"})

    monkeypatch.setattr(tts_api, "urlopen", fake_urlopen)

    name = tts_api.TrackerApiClient(_session()).get_employee_display_name()

    request = captured["request"]
    assert request.full_url == "https://apiv2.bussma.com/api/employees/employee-1"
    assert request.get_method() == "GET"
    assert request.get_header("Authorization") == "Bearer access-token"
    assert request.get_header("X-tenant") == "tenant"
    assert name == "Rana Remote"


@pytest.mark.parametrize("payload", [{"displayName": ""}, {"displayName": None}, {"id": "employee-1"}, []])
def test_employee_display_name_is_none_when_the_server_has_none(
    monkeypatch: pytest.MonkeyPatch, payload: object
) -> None:
    monkeypatch.setattr(tts_api, "urlopen", lambda request, timeout: _Response(payload))

    assert tts_api.TrackerApiClient(_session()).get_employee_display_name() is None


def test_employee_display_name_is_not_requested_without_a_user_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A session with no employee id cannot be pointed at somebody else's record."""

    def fake_urlopen(request: object, timeout: int) -> _Response:  # pragma: no cover - must not run
        raise AssertionError("no request is sent without an employee id")

    monkeypatch.setattr(tts_api, "urlopen", fake_urlopen)
    session = _session()
    without_id = TrackerAuthSession(session.profile, "access-token", None, None, "Employee One", session.email)

    assert tts_api.TrackerApiClient(without_id).get_employee_display_name() is None


def test_list_my_overtime_requests_reads_the_employees_own_week(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The dashboard's Approvals card needs the requests and their status."""
    captured: dict[str, object] = {}
    response = [
        {"id": 105, "status": "Pending", "category": "OvertimeDayOff", "workDate": "2026-12-12"},
        {"id": 106, "status": "Approved", "category": "OvertimeDayOff", "workDate": "2026-12-12"},
        "not-a-row",
    ]

    def fake_urlopen(request: object, timeout: int) -> _Response:
        captured["request"] = request
        return _Response(response)

    monkeypatch.setattr(tts_api, "urlopen", fake_urlopen)

    rows = tts_api.TrackerApiClient(_session()).list_my_overtime_requests(
        date(2026, 12, 5), date(2026, 12, 12)
    )

    request = captured["request"]
    assert request.full_url == (
        "https://apiv2.bussma.com/api/Attendance/overtime-requests/me"
        "?from=2026-12-05&to=2026-12-12"
    )
    assert request.get_method() == "GET"
    # Unreadable entries are dropped, never raised.
    assert [row["id"] for row in rows] == [105, 106]


def test_list_my_overtime_requests_unwraps_a_wrapped_reply(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fake_urlopen(request: object, timeout: int) -> _Response:
        return _Response({"items": [{"id": 7, "status": "Rejected"}]})

    monkeypatch.setattr(tts_api, "urlopen", fake_urlopen)

    rows = tts_api.TrackerApiClient(_session()).list_my_overtime_requests(
        date(2026, 12, 12), date(2026, 12, 12)
    )
    assert rows == [{"id": 7, "status": "Rejected"}]
