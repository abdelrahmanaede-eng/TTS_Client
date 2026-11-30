"""Authenticated HTTP client for documented TTS Tracker endpoints."""

from __future__ import annotations

import json
import logging
import threading
import urllib.parse
from dataclasses import dataclass
from datetime import date, datetime, timezone
from typing import Any, Callable, Literal, overload
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from tzlocal import get_localzone_name

from time_tracker.core.config import APP_VERSION
from time_tracker.system.tts_auth import (
    TRACKER_AUTH_TIMEOUT_SECONDS,
    TrackerAuthClient,
    TrackerAuthError,
    TrackerAuthSession,
    TrackerCredentialStoreError,
    problem_details,
    save_profile,
)

logger = logging.getLogger(__name__)


def parse_utc_iso(value: str | None, field_name: str) -> datetime | None:
    """Parse an API UTC timestamp without accepting timezone-ambiguous strings."""
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        raise TrackerApiError(200, "invalid_response", f"{field_name} must be a UTC ISO-8601 string or null.")
    text = value.strip()
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError as exc:
        raise TrackerApiError(200, "invalid_response", f"{field_name} must be an ISO-8601 timestamp.") from exc
    if parsed.tzinfo is None:
        raise TrackerApiError(200, "invalid_response", f"{field_name} must include an explicit timezone.")
    return parsed.astimezone(timezone.utc)


def _format_utc_iso(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


class TrackerApiError(RuntimeError):
    def __init__(self, status_code: int | None, code: str, message: str) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message

    @property
    def is_temporary(self) -> bool:
        return (
            self.code == "network_error"
            or self.status_code == 429
            or (self.status_code is not None and self.status_code >= 500)
        )


class TrackerReauthenticationRequired(TrackerApiError):
    pass


@dataclass(frozen=True)
class TrackerWorkSession:
    attendance_id: str | None
    project_id: str | None
    project_name: str | None
    check_in_utc: str | None
    is_open: bool
    tracker_allowed: bool


@dataclass(frozen=True)
class TrackerServerSettings:
    tracking_enabled: bool
    app_tracking: bool
    idle_threshold_seconds: int
    presence_check_minutes: int


@dataclass(frozen=True)
class TrackerAttendanceState:
    state: str
    attendance_id: str | None
    clock_out_at_utc: str | None
    can_clock_in_with_overtime: bool
    overtime_request_id: str | None
    evaluated_at_utc: str | None

    @property
    def attendance_active(self) -> bool:
        return self.attendance_id is not None and self.clock_out_at_utc is None


@dataclass(frozen=True)
class TrackerDayTimeline:
    employee_id: str
    work_date: str
    is_final: bool | None
    final_at_utc: str | None
    result_version: int | str | None
    payload: dict[str, Any]


@dataclass(frozen=True)
class TrackerEmployeeDashboard:
    employee_id: str
    employee_name: str | None
    employee_code: str | None
    from_date: str
    to_date: str
    kpis: dict[str, Any]
    days: tuple[dict[str, Any], ...]
    projects: tuple[dict[str, Any], ...]
    apps: tuple[dict[str, Any], ...]
    payload: dict[str, Any]


@dataclass(frozen=True)
class TrackerClientDashboard:
    selected_date: str
    available_dates: tuple[str, ...]
    days: dict[str, dict[str, Any]]
    comparison: dict[str, Any]
    time_zone_id: str | None
    payload: dict[str, Any]


@dataclass(frozen=True)
class TrackerShift:
    date: str | None
    start: str | None
    end: str | None
    time_zone_id: str | None
    is_day_off: bool
    start_utc: str | None
    end_utc: str | None


@dataclass(frozen=True)
class TrackerHoliday:
    start_date: str
    end_date: str
    name: str


@dataclass(frozen=True)
class TrackerHelloData:
    session: TrackerWorkSession | None
    settings: TrackerServerSettings | None
    shift: TrackerShift | None
    holidays: tuple[TrackerHoliday, ...]
    server_time_utc: str | None
    # Optional finality metadata (contract Appendix C.5). The Server contract
    # defines these on Hello/timeline/dashboard responses; when they are absent
    # the Desktop simply keeps its current local behavior.
    is_final: bool | None = None
    final_at_utc: str | None = None
    result_version: int | str | None = None


@dataclass(frozen=True)
class TrackerSegmentResult:
    segment_id: str
    status: str
    attendance_id: str | None
    project_id: str | None
    code: str | None
    session_check_in_utc: str | None = None
    session_check_out_utc: str | None = None


@dataclass(frozen=True)
class TrackerSegmentBatchResult:
    batch_id: str
    results: tuple[TrackerSegmentResult, ...]
    session: TrackerWorkSession | None = None
    server_time_utc: str | None = None


@dataclass(frozen=True)
class TrackerEventResult:
    ts: int
    status: str
    code: str | None


@dataclass(frozen=True)
class TrackerEventBatchResult:
    batch_id: str
    results: tuple[TrackerEventResult, ...]
    server_time_utc: str | None = None


def local_time_zone_id() -> str:
    try:
        value = get_localzone_name()
        if not isinstance(value, str) or not value:
            raise ValueError("The local time zone name is empty.")
        ZoneInfo(value)
    except (OSError, ValueError, ZoneInfoNotFoundError) as exc:
        raise TrackerApiError(None, "timezone_unavailable", "Could not determine the local IANA time zone.") from exc
    if not value:
        raise TrackerApiError(None, "timezone_unavailable", "Could not determine the local IANA time zone.")
    return value


class TrackerApiClient:
    """Uses the access token in memory and refreshes it once after an HTTP 401."""

    def __init__(
        self,
        session: TrackerAuthSession,
        *,
        on_relogin_required: Callable[[], None] | None = None,
        timeout: int = TRACKER_AUTH_TIMEOUT_SECONDS,
    ) -> None:
        self._session = session
        self._session_lock = threading.RLock()
        self._refresh_lock = threading.Lock()
        self._relogin_notified = False
        self._on_relogin_required = on_relogin_required
        self.timeout = timeout

    @property
    def session(self) -> TrackerAuthSession:
        with self._session_lock:
            return self._session

    def set_relogin_handler(self, handler: Callable[[], None] | None) -> None:
        with self._session_lock:
            self._on_relogin_required = handler

    def replace_session(self, session: TrackerAuthSession) -> None:
        with self._session_lock:
            self._session = session
            self._relogin_notified = False

    def hello(self) -> TrackerHelloData:
        payload = self._authorized_request(
            "POST",
            "/api/Attendance/tracker/hello",
            {"clientVersion": APP_VERSION, "timeZoneId": local_time_zone_id()},
        )
        return parse_hello(payload)

    def get_current_session(self) -> TrackerWorkSession | None:
        payload = self._authorized_request("GET", "/api/Attendance/tracker/current")
        return parse_session(payload)

    def get_attendance_state(self) -> TrackerAttendanceState:
        payload = self._authorized_request("GET", "/api/Attendance/state")
        return parse_attendance_state(payload)

    def get_tracker_timeline(self, work_date: date) -> TrackerDayTimeline:
        if not isinstance(work_date, date) or isinstance(work_date, datetime):
            raise TypeError("work_date must be a date.")
        payload = self._authorized_request(
            "GET",
            f"/api/Attendance/tracker/timeline?date={work_date.isoformat()}",
        )
        return parse_tracker_timeline(payload)

    def get_tracker_employee_dashboard(
        self,
        from_date: date,
        to_date: date,
    ) -> TrackerEmployeeDashboard:
        if not isinstance(from_date, date) or isinstance(from_date, datetime):
            raise TypeError("from_date must be a date.")
        if not isinstance(to_date, date) or isinstance(to_date, datetime):
            raise TypeError("to_date must be a date.")
        if from_date > to_date or (to_date - from_date).days > 61:
            raise ValueError("Dashboard range must be 62 days or fewer.")
        payload = self._authorized_request(
            "GET",
            (
                "/api/Attendance/tracker/dashboard/employee/me"
                f"?from={from_date.isoformat()}&to={to_date.isoformat()}"
            ),
        )
        return parse_tracker_employee_dashboard(payload)

    def get_client_dashboard(
        self,
        target_date: date | None = None,
        time_zone_id: str | None = None,
    ) -> TrackerClientDashboard:
        """Fetch the Server-computed desktop dashboard payload."""
        if target_date is not None and (not isinstance(target_date, date) or isinstance(target_date, datetime)):
            raise TypeError("target_date must be a date or None.")
        params: dict[str, str] = {}
        if target_date is not None:
            params["date"] = target_date.isoformat()
        tz = time_zone_id
        if tz is None:
            try:
                tz = local_time_zone_id()
            except TrackerApiError:
                tz = None
        if tz:
            params["timeZoneId"] = tz
        query = f"?{urllib.parse.urlencode(params)}" if params else ""
        payload = self._authorized_request(
            "GET",
            f"/api/Attendance/tracker/dashboard/client{query}",
        )
        return parse_tracker_client_dashboard(payload)

    def upload_activity_segments(
        self, batch_id: str, segments: list[dict[str, Any]]
    ) -> TrackerSegmentBatchResult:
        """Upload Remote Work Segments (approved HTTP transport, Appendix B/C)."""
        payload = self._authorized_request(
            "POST",
            "/api/Attendance/tracker/activity-segments",
            {"batchId": str(batch_id), "segments": list(segments)},
        )
        return parse_segment_batch_result(payload)

    def upload_events(self, batch_id: str, events: list[dict[str, Any]]) -> TrackerEventBatchResult:
        """Upload raw input events (Unix seconds) to the legacy endpoint."""
        payload = self._authorized_request(
            "POST",
            "/api/Attendance/tracker/events",
            {"batchId": str(batch_id), "events": list(events)},
        )
        return parse_event_batch_result(payload)

    def _authorized_request(
        self,
        method: str,
        route: str,
        payload: dict[str, Any] | None = None,
    ) -> Any:
        session = self.session
        try:
            return self._request_once(method, route, payload, session)
        except TrackerApiError as exc:
            if exc.status_code != 401:
                raise

        refreshed = self.refresh_access_token(
            force=True,
            expected_access_token=session.access_token,
        )
        return self._request_once(method, route, payload, refreshed)

    def refresh_access_token(
        self,
        *,
        force: bool = False,
        expected_access_token: str | None = None,
    ) -> TrackerAuthSession:
        """Refresh via the device token, coalescing concurrent requests."""
        if not force and expected_access_token is None:
            raise ValueError("An access-token refresh requires a rejection or force=True.")
        with self._refresh_lock:
            with self._session_lock:
                current = self._session
            if expected_access_token is not None and current.access_token != expected_access_token:
                return current

            try:
                refreshed = TrackerAuthClient(current.profile.server_url).refresh(current.profile)
            except TrackerAuthError as exc:
                if exc.status_code == 401 and exc.code == "tracker.relogin_required":
                    self._notify_relogin_required()
                    raise TrackerReauthenticationRequired(
                        exc.status_code,
                        exc.code,
                        exc.message,
                    ) from exc
                raise TrackerApiError(exc.status_code, exc.code, exc.message) from exc

            try:
                save_profile(refreshed.profile)
            except TrackerCredentialStoreError as exc:
                raise TrackerApiError(
                    None,
                    "secure_storage_error",
                    "Could not securely save the refreshed device credentials.",
                ) from exc

            with self._session_lock:
                self._session = refreshed
                self._relogin_notified = False
            return refreshed

    def notify_reauthentication_required(self) -> None:
        self._notify_relogin_required()

    def _notify_relogin_required(self) -> None:
        with self._session_lock:
            if self._relogin_notified:
                return
            self._relogin_notified = True
            handler = self._on_relogin_required
        if handler is not None:
            try:
                handler()
            except Exception:
                logger.exception("Could not open the TTS sign-in dialog after device revocation.")

    def _request_once(
        self,
        method: str,
        route: str,
        payload: dict[str, Any] | None,
        session: TrackerAuthSession,
    ) -> Any:
        body = json.dumps(payload).encode("utf-8") if payload is not None else None
        headers = {
            "Accept": "application/json",
            "Authorization": f"Bearer {session.access_token}",
            "X-Tenant": session.profile.tenant,
        }
        if body is not None:
            headers["Content-Type"] = "application/json"
        request = Request(
            session.profile.server_url.rstrip("/") + route,
            data=body,
            headers=headers,
            method=method,
        )
        try:
            with urlopen(request, timeout=self.timeout) as response:
                response_body = response.read()
        except HTTPError as exc:
            try:
                error_body = json.loads(exc.read().decode("utf-8"))
            except (UnicodeError, json.JSONDecodeError):
                error_body = {}
            code, message = problem_details(error_body)
            raise TrackerApiError(exc.code, code, message) from exc
        except (URLError, TimeoutError, OSError) as exc:
            raise TrackerApiError(None, "network_error", str(exc) or "The ERP server is unavailable.") from exc

        if not response_body:
            return None
        try:
            return json.loads(response_body.decode("utf-8"))
        except (UnicodeError, json.JSONDecodeError) as exc:
            raise TrackerApiError(200, "invalid_response", "The ERP server returned invalid JSON.") from exc


def parse_hello(payload: Any) -> TrackerHelloData:
    data = _require_object(payload, "Hello response")
    if "session" not in data or "settings" not in data or "shift" not in data or "holidays" not in data:
        raise _invalid_response("Hello response is missing documented fields.")

    holidays_value = data["holidays"]
    if not isinstance(holidays_value, list):
        raise _invalid_response("Hello response holidays must be a list.")
    holidays = tuple(_parse_holiday(value) for value in holidays_value)

    server_time = data.get("serverTimeUtc")
    if server_time is not None and not isinstance(server_time, str):
        raise _invalid_response("Hello response serverTimeUtc must be a string or null.")
    server_time_parsed = parse_utc_iso(server_time, "Hello response serverTimeUtc")
    if server_time_parsed is not None:
        server_time = _format_utc_iso(server_time_parsed)

    return TrackerHelloData(
        session=parse_session(data["session"]),
        settings=parse_settings(data["settings"]),
        shift=_parse_shift(data["shift"]),
        holidays=holidays,
        server_time_utc=server_time,
        is_final=_optional_bool(data.get("isFinal")),
        final_at_utc=_optional_utc(data.get("finalAtUtc"), "Hello response finalAtUtc"),
        result_version=_optional_scalar(data.get("resultVersion")),
    )


def parse_session(value: Any) -> TrackerWorkSession | None:
    if value is None:
        return None
    data = _require_object(value, "session")
    attendance_id = _required_id(data, "attendanceId")
    project_id = _required_id(data, "projectId")
    project_name = _required_string(data, "projectName", nullable=True)
    check_in_utc = _required_string(data, "checkInUtc", nullable=True)
    check_in_parsed = parse_utc_iso(check_in_utc, "session checkInUtc")
    if check_in_parsed is not None:
        check_in_utc = _format_utc_iso(check_in_parsed)
    is_open = _required_bool(data, "open")
    tracker_allowed = _required_bool(data, "trackerAllowed")
    return TrackerWorkSession(
        attendance_id=attendance_id,
        project_id=project_id,
        project_name=project_name,
        check_in_utc=check_in_utc,
        is_open=is_open,
        tracker_allowed=tracker_allowed,
    )


def parse_settings(value: Any) -> TrackerServerSettings | None:
    if value is None:
        return None
    data = _require_object(value, "settings")
    return TrackerServerSettings(
        tracking_enabled=_required_bool(data, "trackingEnabled"),
        app_tracking=_required_bool(data, "appTracking"),
        idle_threshold_seconds=_required_int(data, "idleThresholdSeconds"),
        presence_check_minutes=_required_int(data, "presenceCheckMinutes"),
    )


def parse_attendance_state(payload: Any) -> TrackerAttendanceState:
    data = _require_object(payload, "Attendance state response")
    state = _required_string(data, "state")
    attendance_id = _required_id(data, "attendanceId")
    clock_out_at = _required_string(data, "clockOutAtUtc", nullable=True)
    parsed_clock_out = parse_utc_iso(clock_out_at, "Attendance state clockOutAtUtc")
    if parsed_clock_out is not None:
        clock_out_at = _format_utc_iso(parsed_clock_out)
    evaluated_at = _optional_utc(data.get("evaluatedAtUtc"), "Attendance state evaluatedAtUtc")
    return TrackerAttendanceState(
        state=state,
        attendance_id=attendance_id,
        clock_out_at_utc=clock_out_at,
        can_clock_in_with_overtime=_required_bool(data, "canClockInWithOvertime"),
        overtime_request_id=_required_id(data, "overtimeRequestId"),
        evaluated_at_utc=evaluated_at,
    )


def parse_tracker_timeline(payload: Any) -> TrackerDayTimeline:
    data = _require_object(payload, "Tracker timeline response")
    employee_id = _required_string(data, "employeeId")
    work_date = _required_string(data, "date")
    try:
        parsed_date = date.fromisoformat(work_date)
    except ValueError as exc:
        raise _invalid_response("Tracker timeline date must be YYYY-MM-DD.") from exc
    if parsed_date.isoformat() != work_date:
        raise _invalid_response("Tracker timeline date must be YYYY-MM-DD.")
    return TrackerDayTimeline(
        employee_id=employee_id,
        work_date=work_date,
        is_final=_optional_bool(data.get("isFinal")),
        final_at_utc=_optional_utc(data.get("finalAtUtc"), "Tracker timeline finalAtUtc"),
        result_version=_optional_scalar(data.get("resultVersion")),
        payload=data,
    )


def parse_tracker_employee_dashboard(payload: Any) -> TrackerEmployeeDashboard:
    data = _require_object(payload, "Tracker employee dashboard response")
    employee_id = _required_string(data, "employeeId")
    from_date = _required_string(data, "from")
    to_date = _required_string(data, "to")
    try:
        parsed_from = date.fromisoformat(from_date)
        parsed_to = date.fromisoformat(to_date)
    except ValueError as exc:
        raise _invalid_response("Tracker dashboard from/to must be YYYY-MM-DD.") from exc
    if parsed_from.isoformat() != from_date or parsed_to.isoformat() != to_date:
        raise _invalid_response("Tracker dashboard from/to must be YYYY-MM-DD.")
    if parsed_from > parsed_to or (parsed_to - parsed_from).days > 61:
        raise _invalid_response("Tracker dashboard range must be 62 days or fewer.")
    kpis = _require_object(data.get("kpis"), "Tracker employee dashboard kpis")
    days = data.get("days")
    projects = data.get("projects")
    apps = data.get("apps")
    if not isinstance(days, list) or not isinstance(projects, list) or not isinstance(apps, list):
        raise _invalid_response("Tracker employee dashboard lists must be arrays.")
    if not all(isinstance(day, dict) for day in days):
        raise _invalid_response("Tracker employee dashboard days must be objects.")
    if not all(isinstance(project, dict) for project in projects):
        raise _invalid_response("Tracker employee dashboard projects must be objects.")
    if not all(isinstance(app, dict) for app in apps):
        raise _invalid_response("Tracker employee dashboard apps must be objects.")
    employee_name = data.get("employeeName")
    employee_code = data.get("employeeCode")
    if employee_name is not None and not isinstance(employee_name, str):
        raise _invalid_response("Response field employeeName must be a string or null.")
    if employee_code is not None and not isinstance(employee_code, str):
        raise _invalid_response("Response field employeeCode must be a string or null.")
    return TrackerEmployeeDashboard(
        employee_id=employee_id,
        employee_name=employee_name,
        employee_code=employee_code,
        from_date=from_date,
        to_date=to_date,
        kpis=kpis,
        days=tuple(days),
        projects=tuple(projects),
        apps=tuple(apps),
        payload=data,
    )


def parse_tracker_client_dashboard(payload: Any) -> TrackerClientDashboard:
    """Validate the Server-computed desktop dashboard payload."""
    data = _require_object(payload, "Tracker client dashboard response")
    selected_date = _required_string(data, "selected_date")
    try:
        parsed_selected = date.fromisoformat(selected_date)
    except ValueError as exc:
        raise _invalid_response("Tracker client dashboard selected_date must be YYYY-MM-DD.") from exc
    if parsed_selected.isoformat() != selected_date:
        raise _invalid_response("Tracker client dashboard selected_date must be YYYY-MM-DD.")

    raw_days = data.get("days")
    if not isinstance(raw_days, dict):
        raise _invalid_response("Tracker client dashboard days must be an object.")
    days: dict[str, dict[str, Any]] = {}
    for key, value in raw_days.items():
        if not isinstance(key, str) or not isinstance(value, dict):
            raise _invalid_response("Tracker client dashboard days entries must map date strings to objects.")
        days[key] = value

    raw_available = data.get("available_dates")
    if not isinstance(raw_available, list) or not all(isinstance(item, str) for item in raw_available):
        raise _invalid_response("Tracker client dashboard available_dates must be a list of strings.")

    raw_comparison = data.get("comparison")
    if raw_comparison is None:
        comparison: dict[str, Any] = {}
    elif isinstance(raw_comparison, dict):
        comparison = raw_comparison
    else:
        raise _invalid_response("Tracker client dashboard comparison must be an object.")

    tz = data.get("time_zone_id")
    if tz is not None and not isinstance(tz, str):
        raise _invalid_response("Tracker client dashboard time_zone_id must be a string or null.")

    return TrackerClientDashboard(
        selected_date=selected_date,
        available_dates=tuple(raw_available),
        days=days,
        comparison=comparison,
        time_zone_id=tz,
        payload=data,
    )


def parse_day_final(payload: Any) -> dict[str, Any]:
    data = _require_object(payload, "DayFinal payload")
    work_date = _required_string(data, "workDate")
    try:
        parsed_date = date.fromisoformat(work_date)
    except ValueError as exc:
        raise _invalid_response("DayFinal workDate must be YYYY-MM-DD.") from exc
    if parsed_date.isoformat() != work_date:
        raise _invalid_response("DayFinal workDate must be YYYY-MM-DD.")
    final_at = _required_string(data, "finalAtUtc")
    parsed_final_at = parse_utc_iso(final_at, "DayFinal finalAtUtc")
    if parsed_final_at is None:
        raise _invalid_response("DayFinal finalAtUtc is required.")
    version = data.get("resultVersion")
    if isinstance(version, bool) or not isinstance(version, (int, str)) or not str(version).strip():
        raise _invalid_response("DayFinal resultVersion must be an integer or non-empty string.")
    return {
        "workDate": work_date,
        "finalAtUtc": _format_utc_iso(parsed_final_at),
        "resultVersion": version,
    }


def parse_segment_batch_result(payload: Any) -> TrackerSegmentBatchResult:
    """Parse the per-Segment acknowledgment returned by the Server."""
    data = _require_object(payload, "Segment batch response")
    # ``batchId`` is correlation metadata only; tolerate older Server replies.
    raw_batch_id = data.get("batchId")
    batch_id = str(raw_batch_id) if isinstance(raw_batch_id, str) else ""
    results_value = data.get("results")
    if not isinstance(results_value, list):
        raise _invalid_response("Segment batch response results must be a list.")
    results: list[TrackerSegmentResult] = []
    for value in results_value:
        item = _require_object(value, "Segment result")
        results.append(
            TrackerSegmentResult(
                segment_id=str(_required_string(item, "segmentId")),
                status=str(_required_string(item, "status")),
                attendance_id=_required_id(item, "attendanceId"),
                project_id=_required_id(item, "projectId"),
                code=_required_string(item, "code", nullable=True),
                session_check_in_utc=_optional_utc(
                    item.get("sessionCheckInUtc"), "Segment result sessionCheckInUtc"
                ),
                session_check_out_utc=_optional_utc(
                    item.get("sessionCheckOutUtc"), "Segment result sessionCheckOutUtc"
                ),
            )
        )
    return TrackerSegmentBatchResult(
        batch_id=batch_id,
        results=tuple(results),
        session=parse_session(data.get("session")),
        server_time_utc=_optional_utc(data.get("serverTimeUtc"), "Segment batch serverTimeUtc"),
    )


def parse_event_batch_result(payload: Any) -> TrackerEventBatchResult:
    """Parse the per-event acknowledgment of the legacy raw-event endpoint."""
    data = _require_object(payload, "Event batch response")
    raw_batch_id = data.get("batchId")
    batch_id = str(raw_batch_id) if isinstance(raw_batch_id, str) else ""
    results_value = data.get("results")
    if not isinstance(results_value, list):
        raise _invalid_response("Event batch response results must be a list.")
    results: list[TrackerEventResult] = []
    for value in results_value:
        item = _require_object(value, "Event result")
        results.append(
            TrackerEventResult(
                ts=_required_int(item, "ts"),
                status=str(_required_string(item, "status")),
                code=_required_string(item, "code", nullable=True),
            )
        )
    return TrackerEventBatchResult(
        batch_id=batch_id,
        results=tuple(results),
        server_time_utc=_optional_utc(data.get("serverTimeUtc"), "Event batch serverTimeUtc"),
    )


def _optional_bool(value: Any) -> bool | None:
    return value if isinstance(value, bool) else None


def _optional_scalar(value: Any) -> int | str | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, str)):
        return value
    return None


def _optional_utc(value: Any, field_name: str) -> str | None:
    """Normalize an optional UTC field, ignoring unusable values."""
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = parse_utc_iso(value, field_name)
    except TrackerApiError:
        return None
    return _format_utc_iso(parsed) if parsed is not None else None


def _parse_shift(value: Any) -> TrackerShift | None:
    if value is None:
        return None
    data = _require_object(value, "shift")
    return TrackerShift(
        date=_required_string(data, "date", nullable=True),
        start=_required_string(data, "start", nullable=True),
        end=_required_string(data, "end", nullable=True),
        time_zone_id=_required_string(data, "timeZoneId", nullable=True),
        is_day_off=_required_bool(data, "isDayOff"),
        start_utc=_required_string(data, "startUtc", nullable=True),
        end_utc=_required_string(data, "endUtc", nullable=True),
    )


def _parse_holiday(value: Any) -> TrackerHoliday:
    data = _require_object(value, "holiday")
    return TrackerHoliday(
        start_date=_required_string(data, "startDate"),
        end_date=_required_string(data, "endDate"),
        name=_required_string(data, "name"),
    )


def _require_object(value: Any, label: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise _invalid_response(f"{label} must be an object.")
    return value


@overload
def _required_string(data: dict[str, Any], key: str) -> str: ...


@overload
def _required_string(data: dict[str, Any], key: str, *, nullable: Literal[True]) -> str | None: ...


def _required_string(
    data: dict[str, Any],
    key: str,
    *,
    nullable: bool = False,
) -> str | None:
    if key not in data:
        raise _invalid_response(f"Response is missing {key}.")
    value = data[key]
    if nullable and value is None:
        return None
    if not isinstance(value, str):
        raise _invalid_response(f"Response field {key} must be a string.")
    return value


def _required_id(data: dict[str, Any], key: str) -> str | None:
    if key not in data:
        raise _invalid_response(f"Response is missing {key}.")
    value = data[key]
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (str, int)):
        raise _invalid_response(f"Response field {key} must be a string, integer, or null.")
    return str(value)


def _required_bool(data: dict[str, Any], key: str) -> bool:
    if key not in data or not isinstance(data[key], bool):
        raise _invalid_response(f"Response field {key} must be a boolean.")
    return data[key]


def _required_int(data: dict[str, Any], key: str) -> int:
    if key not in data or isinstance(data[key], bool) or not isinstance(data[key], int):
        raise _invalid_response(f"Response field {key} must be an integer.")
    return data[key]


def _invalid_response(message: str) -> TrackerApiError:
    return TrackerApiError(200, "invalid_response", message)
