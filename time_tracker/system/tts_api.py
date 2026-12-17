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

#: Dashboard endpoints are much heavier than the rest of the API: after a
#: server deploy the first call can recompute many days of aggregates live and
#: comfortably exceed the default 10s budget, which the UI would surface as a
#: spurious ``network_error`` (INT-003).
TRACKER_DASHBOARD_TIMEOUT_SECONDS = 45

#: ``GET api/projects/attendance-plans/me`` pages, and the endpoint defaults to
#: 10 rows — which silently dropped every plan past the tenth (INT-038). 100 is
#: the Server's maximum, so one request usually holds them all.
ATTENDANCE_PLAN_PAGE_SIZE = 100
#: Safety stop for the ``totalCount`` loop: 100 pages of 100 plans is far past
#: any real account, and a Server that never satisfies the count cannot hang the
#: caller.
ATTENDANCE_PLAN_MAX_PAGES = 100

#: The one ``clockOutSource`` the Server reads (E2E finding F3). Every Desktop
#: clock-out used to be stored as ``manual``, so a quit and a button press looked
#: identical in the attendance record. The Server honours this value only from a
#: desktop device token and keeps the close reason ``employeeClockOut``, so a
#: phone and an older Desktop keep working unchanged.
DESKTOP_QUIT_CLOCKOUT_SOURCE = "desktop_quit"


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


def _parse_retry_after(headers: Any) -> int | None:
    """Return ``Retry-After`` in whole seconds, or None when absent/unusable.

    Only the delay-seconds form is honoured; the HTTP-date form is ignored
    because the Server's limiter sends a plain number (INT-004).
    """
    if headers is None:
        return None
    try:
        raw = headers.get("Retry-After")
    except AttributeError:
        return None
    if raw is None:
        return None
    try:
        seconds = int(str(raw).strip())
    except (TypeError, ValueError):
        return None
    return seconds if seconds >= 0 else None


class TrackerApiError(RuntimeError):
    def __init__(
        self,
        status_code: int | None,
        code: str,
        message: str,
        *,
        retry_after_seconds: int | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message
        #: Parsed ``Retry-After`` header, when the Server sent one (INT-004).
        self.retry_after_seconds = retry_after_seconds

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
    #: Why the Server closed the session (``autoClockOut``, ``mobileClockOut``,
    #: ``projectSwitch``, ``adminOverride``, ``dayFinal``). ``None`` when the
    #: Server does not say, which keeps the previous client behaviour.
    close_reason: str | None = None


@dataclass(frozen=True)
class TrackerLiveMeeting:
    """The employee's running meeting from ``GET api/Attendance/live-meeting``.

    The hub reports a TTS-tracked meeting as the current session, but it does
    not say it is a meeting: the desktop cannot tell it from a remote session
    on the project. A running meeting has its own ``attendanceId`` on the
    Server, and a tracker-device clock-out naming that id ends the meeting
    (``clockOutSource: meeting``) instead of the project's remote session.
    Only the fields needed for that decision are parsed; everything else is
    ignored so an additive Server field cannot break the client.
    """

    attendance_id: int
    project_id: int | None = None
    project_name: str | None = None
    tracking_method: str | None = None
    remote_attendance_id: int | None = None
    meeting_name: str | None = None
    start_utc: str | None = None
    running: bool = True


@dataclass(frozen=True)
class TrackerServerSettings:
    tracking_enabled: bool
    app_tracking: bool
    idle_threshold_seconds: int
    presence_check_minutes: int
    #: Capability flag, not a policy: ``True`` means the Server understands the
    #: optional ``context`` / ``isMeeting`` / ``meetingProvider`` Segment fields.
    #: Parsed leniently and defaulted to ``False`` so an older Server — which
    #: never sends the field — keeps receiving exactly the payload it always got.
    activity_context_enabled: bool = False


@dataclass(frozen=True)
class TrackerAttendanceState:
    state: str
    attendance_id: str | None
    clock_out_at_utc: str | None
    can_clock_in_with_overtime: bool
    overtime_request_id: str | None
    evaluated_at_utc: str | None
    #: Same rationale as :attr:`TrackerWorkSession.close_reason`.
    close_reason: str | None = None

    @property
    def attendance_active(self) -> bool:
        return self.attendance_id is not None and self.clock_out_at_utc is None


@dataclass(frozen=True)
class TrackerProject:
    """One Server-owned project, as returned by ``GET /api/projects/by-employee``.

    This is the **only** project data the Desktop is allowed to hold. It is
    parsed leniently on purpose: only ``id`` and ``name`` are required, because
    they are the two fields the report attribution depends on. Everything else
    degrades to ``None`` instead of failing the whole sync — a single odd field
    must never stop an employee from seeing their project list.

    ``active is False`` means the Server archived the project (there is no
    ``isArchived`` field). ``status`` is a *different* concept: the project
    lifecycle (``New``/``InProgress``/``Completed``/``OnHold``/``Extended``),
    so a project can be ``active`` and ``Completed`` at the same time.
    """

    project_id: str
    name: str
    active: bool
    status: str | None = None
    organization_id: str | None = None
    organization_name: str | None = None
    business_unit_id: str | None = None
    business_unit_name: str | None = None
    work_from_home_allowed: bool | None = None
    tracker_allowed: bool | None = None
    updated_at: str | None = None


@dataclass(frozen=True)
class TrackerProjectOption:
    """One remote-eligible clock-in option returned by the TTS Server."""
    project_id: int
    name: str
    work_type: str
    is_flexible: bool
    work_from_home_allowed: bool
    flexible_on_site: bool
    wfh_request_id: int | None
    pending_wfh_request_id: int | None
    wfh_request_allowed_now: bool = False
    #: ``Project.TrackerAllowed`` — the project admin's switch for the desktop
    #: time tracker (TTS-11). Off means the Desktop may never record here, no
    #: matter what the session says. ``None`` when the Server does not send it.
    tracker_allowed: bool | None = None

    @property
    def is_on_site(self) -> bool:
        """True when this project is worked at the site, not remotely.

        ``workType`` is the member's plan on the project (``remote`` or
        ``on_site``); ``flexibleOnSite`` marks a flexible plan that still works
        at the site.

        **Descriptive only.** It used to be a filter (remote-only mode dropped
        these projects from every list); since DECISIONS §70 the Server decides
        what is recorded, so nothing refuses a project on this flag.
        """
        if self.flexible_on_site:
            return True
        return str(self.work_type or "").strip().casefold() == "on_site"


@dataclass(frozen=True)
class TrackerPlanDay:
    """One day of an attendance plan's week (``GET projects/attendance-plans/me``).

    ``clock_in``/``clock_out`` are local wall-clock times in the plan's
    ``time_zone_id`` ("14:00:00"), not UTC: the Server sends the plan as the
    employee reads it, and converting it is the client's job.
    """

    day: str | None
    day_index: int | None
    status: str | None
    is_working_day: bool
    clock_in: str | None
    clock_out: str | None


@dataclass(frozen=True)
class TrackerAttendancePlan:
    """The employee's attendance plan on one project.

    ``Hello.shift`` is a single shift for the whole employee, so on an account
    with an on-site project and a remote one it answers with whichever project
    the Server picked — not with the shift of the project this client records.
    This is the per-project answer, and the only one that can say *when the
    remote work day is*.
    """

    project_id: str
    project_name: str | None
    time_zone_id: str | None
    work_type: str
    tracker_allowed: bool | None
    plan_name: str | None
    plan_type: str | None
    clock_in: str | None
    clock_out: str | None
    working_days: tuple[str, ...]
    week: tuple[TrackerPlanDay, ...] = ()
    #: Where a ``workType: "flexible"`` plan is worked (``flexibleWorkType``).
    #: ``remote`` means the employee works away from the site on that plan, so a
    #: remote session there is legitimate (INT-006). ``None`` when the Server
    #: does not send it, which keeps the previous behaviour.
    flexible_work_type: str | None = None

    @property
    def is_remote(self) -> bool:
        return str(self.work_type or "").strip().casefold() == "remote"


@dataclass(frozen=True)
class TrackerOvertimeRequest:
    """An OvertimeRequestDto created by the Desktop on behalf of the employee."""
    request_id: int
    category: str
    status: str
    reason: str
    can_clock_in: bool
    project_id: int | None
    work_type: str | None


@dataclass(frozen=True)
class TrackerOvertimeDecision:
    """The Server's decision on an overtime request (``OvertimeRequestChanged``).

    FR-17.7: the Desktop can only announce a decision it was told about.
    ``status`` is the Server's request status (``Approved`` / ``Rejected``) and
    ``reason`` is the reviewer's note when the Server includes one.
    """
    request_id: str
    status: str
    reviewed_at_utc: str | None = None
    reason: str | None = None


@dataclass(frozen=True)
class TrackerSessionClosed:
    """A remote session the Server closed, and why.

    Sent twice by the Server: as the ``SessionClosed`` hub event and as
    ``Hello.lastClosedSession`` (closed within the last 24 hours). It is
    information only — the state change itself arrives as ``SessionChanged``
    (null) — but without it the employee is never told *why* recording stopped
    (mobile clock-out, automatic close, project switch, admin override).
    """
    attendance_id: str
    project_id: str | None = None
    project_name: str | None = None
    check_in_utc: str | None = None
    clock_out_utc: str | None = None
    #: ``employeeClockOut`` / ``autoClockOut`` / ``missedClockOut`` /
    #: ``projectSwitch`` / ``adminOverride``, or ``None`` when the Server is silent.
    close_reason: str | None = None
    #: Raw Server source (``manual``, ``shift_end``, ``day_final``, …).
    close_source: str | None = None


#: ``status`` values that mean "this project no longer takes attendance".
#:
#: ``ProjectArchived`` is returned once the Server honours ``Project.Active``
#: (server PR #178); ``ProjectEnded`` is the pre-existing equivalent for a
#: project that ran past its deadline. Both are terminal: the employee cannot
#: fix them by retrying, so the Desktop must say so instead of offering a
#: generic "clock-in blocked".
CLOSED_PROJECT_STATUSES: frozenset[str] = frozenset({"ProjectArchived", "ProjectEnded"})


@dataclass(frozen=True)
class TrackerClockInResult:
    """Result of an automatic Remote Work clock-in on an overtime request."""
    success: bool
    attendance_id: str | None
    project_id: str | None
    message: str | None
    # Server-side rejection reason. ``ProjectArchived`` (and the older
    # ``ProjectEnded``) mean the project stopped accepting attendance, so the
    # caller must not treat it as a transient failure worth retrying.
    status: str | None = None


@dataclass(frozen=True)
class TrackerClockOutResult:
    """Result of the automatic clock-out that closes an overtime session."""
    success: bool
    attendance_id: str | None
    clock_out_at_utc: str | None
    message: str | None


@dataclass(frozen=True)
class TimelineSegment:
    """One activity block returned inside a TrackerDayTimeline.

    ``segment_type`` is normalised to one of: ``work``, ``inactive``,
    ``meeting``, ``overtime``, ``break``, or ``unknown``. These are exactly
    the names the dashboard template styles (``block-<type>``), so a value
    never renders without a background or a tooltip label.

    The Server sends ``remote`` (its default), ``overtime`` and ``meeting``;
    ``remote`` maps to ``work`` (INT-001). ``started_at_utc`` and
    ``ended_at_utc`` are ISO-8601 UTC strings ending in ``Z``; ``started_ts``
    / ``ended_ts`` are the corresponding Unix-second integers (0 when the
    string cannot be parsed). ``application`` and ``note`` are optional
    strings from the server.
    """
    segment_type: str           # work | inactive | meeting | overtime | break | unknown
    started_at_utc: str
    ended_at_utc: str
    started_ts: int
    ended_ts: int
    application: str | None
    note: str | None
    raw: dict[str, Any]         # original server object for forward-compat
    #: The short label the Desktop sent beside the executable (``YouTube``,
    #: ``Google Meet``, ``owner/repo``). Additive and optional: a Server build
    #: that does not echo ``context`` back on the timeline read leaves it
    #: ``None``, and the dashboard then shows the bare application name.
    context: str | None = None


@dataclass(frozen=True)
class TimelineMeeting:
    """One attendance meeting returned in ``GET tracker/timeline.meetings[]``.

    Added by server PR #212 (2026-12-13). A meeting is not a Segment and not a
    client session: it is the phone's approved meeting log or an ended
    "Click here" meeting, and it can exist on a day with no remote session.
    Times are ISO UTC ending in ``Z``; unix seconds are derived for the ruler.
    """

    attendance_id: str | None
    project_id: str | None
    started_at_utc: str
    ended_at_utc: str
    started_ts: int
    ended_ts: int
    raw: dict[str, Any]


@dataclass(frozen=True)
class TrackerDayTimeline:
    employee_id: str
    work_date: str
    is_final: bool | None
    final_at_utc: str | None
    result_version: int | str | None
    segments: tuple[TimelineSegment, ...]
    payload: dict[str, Any]
    # Additive in server PR #212; empty for an older Server or a day with none.
    meetings: tuple[TimelineMeeting, ...] = ()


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
class TrackerDayStatus:
    """One entry of ``Hello.days``: a work date and its finality metadata.

    The Server publishes the recent work dates with ``isFinal``, ``finalAtUtc``
    and ``resultVersion`` so a client that was offline can tell which days
    became official while it was away and which ones changed afterwards.
    """

    work_date: str
    is_final: bool
    final_at_utc: str | None
    result_version: int | str | None

    def same_version_as(self, other: "TrackerDayStatus") -> bool:
        return (
            self.is_final == other.is_final
            and str(self.result_version) == str(other.result_version)
        )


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
    # Server-side reason why `shift` is None (contract §9.1): no_active_project,
    # no_schedule or unavailable. None when a shift is present. Forward-compatible:
    # older servers omit the field.
    shift_reason: str | None = None
    #: Recent work dates with their finality metadata (``Hello.days``). Empty
    #: when the Server omits the field, which keeps the previous behaviour.
    days: tuple[TrackerDayStatus, ...] = ()
    #: A session the Server closed in the last 24 hours (2026-12-02 contract).
    #: ``None`` when the Server omits it, so an older Server behaves as before.
    last_closed_session: TrackerSessionClosed | None = None
    #: Overtime decisions the employee may not have seen yet (approved/rejected).
    recent_overtime_decisions: tuple[TrackerOvertimeDecision, ...] = ()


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


@dataclass(frozen=True)
class TrackerClientSessionResult:
    """Per-item acknowledgement for POST client-sessions (INT-002).

    ``status`` is one of the Server's ``saved`` / ``unchanged`` / ``refused``;
    ``client_session_id`` is null on the Server only when the sent item had no
    usable id. ``attendance_id`` is the attendance session the item fell
    inside (the Server derives it). ``meeting_attendance_id`` is new: the
    Server sets it when a meeting row with ``meetingProjectId`` was saved as a
    meeting session. It is absent on older servers and on non-meeting rows.
    """

    client_session_id: str | None
    status: str
    attendance_id: str | None
    code: str | None
    meeting_attendance_id: str | None = None


@dataclass(frozen=True)
class TrackerClientSessionBatchResult:
    results: tuple[TrackerClientSessionResult, ...]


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

    def get_live_meeting(self, *, timeout: int | None = None) -> TrackerLiveMeeting | None:
        """The phone-started meeting still running, or ``None`` (HTTP 204).

        Used at shutdown, where the hub's current session may still name the
        remote session on another project even though the meeting is open: a
        clock-out of that id would close the project, not the meeting.
        """
        payload = self._authorized_request(
            "GET", "/api/Attendance/live-meeting", timeout=timeout
        )
        return parse_live_meeting(payload)

    def get_attendance_state(self) -> TrackerAttendanceState:
        payload = self._authorized_request("GET", "/api/Attendance/state")
        return parse_attendance_state(payload)

    def send_missing_clockin_signal(
        self,
        *,
        shift_id: str | None,
        project_id: str | None,
        device_id: str | None,
        client_version: str,
    ) -> bool:
        """POST /api/Attendance/tracker/signal — FR-05.1.

        Returns True on success (or 409 "already sent"), False on any other
        rejection. 409 is a success outcome, not a failure: it means an
        earlier attempt already recorded this Missing Clock-in.
        """
        body: dict[str, Any] = {
            "signalType": "MISSING_CLOCKIN",
            "attendanceStateId": None,
            "shiftId": shift_id,
            "projectId": project_id,
            "deviceId": device_id,
            "capturedAtUtc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "clientVersion": client_version,
        }
        try:
            self._authorized_request("POST", "/api/Attendance/tracker/signal", body)
            logger.info("Missing Clock-in signal sent (shiftId=%s)", shift_id)
            return True
        except TrackerApiError as exc:
            if exc.status_code == 409:
                logger.info("Missing Clock-in signal already sent (409); ignoring.")
                return True
            logger.warning(
                "Could not send Missing Clock-in signal: %s %s",
                exc.status_code,
                exc.message,
            )
            return False
        except Exception as exc:
            logger.warning("send_missing_clockin_signal unexpected error: %s", exc)
            return False

    def get_my_projects(self) -> list[TrackerProject]:
        """Fetch every project the signed-in employee is a member of.

        ``GET /api/projects/by-employee/{employeeId}`` — the employee id comes
        from the stored session, never from a caller-supplied argument, so this
        method cannot be pointed at somebody else's project list.

        The Server returns active **and** archived projects (there is no
        ``includeInactive`` switch, and none is needed); the caller filters on
        ``active``. Members whose membership was stopped are already excluded
        Server-side.
        """
        employee_id = _optional_id(self.session.user_id)
        if employee_id is None:
            raise TrackerApiError(
                None,
                "projects.missing_employee_id",
                "The signed-in session has no employee id; projects cannot be requested.",
            )
        payload = self._authorized_request(
            "GET",
            f"/api/projects/by-employee/{urllib.parse.quote(employee_id, safe='')}",
        )
        return parse_projects(payload)

    def get_employee_display_name(self) -> str | None:
        """The signed-in employee's own name, or ``None``.

        ``GET /api/employees/{userId}`` with the id from the session, never from
        a caller-supplied argument. The login reply carries the handle
        (``e2e.remote``) and the email but no name, so the tray had nothing
        better to show (E2E finding F2, 2026-12-11). ``displayName`` is the
        Server's own answer — first + last name, falling back to the handle —
        and the route answers the employee himself without an HR permission
        (``IsSelf``), so the tracker token is enough.

        The whole record is HR data; only the name is read, and only this name
        is kept.
        """
        employee_id = _optional_id(self.session.user_id)
        if employee_id is None:
            return None
        payload = self._authorized_request(
            "GET",
            f"/api/employees/{urllib.parse.quote(employee_id, safe='')}",
        )
        if not isinstance(payload, dict):
            return None
        name = payload.get("displayName")
        if not isinstance(name, str):
            return None
        return name.strip() or None

    def get_clock_in_options(self) -> list[TrackerProjectOption]:
        """Fetch the projects the employee is allowed to clock in to (FR-01.3).

        ``GET api/Attendance/clock-in/options?userId=`` is per-employee and
        answers 400 ``UserId is required.`` without the id, so the signed-in
        employee id is always sent. A non-self id would need the
        attendance-manage permission, which this client never asks for.

        **Everything the Server returns is returned here** — on-site projects
        included. Two client-side filters used to narrow this list (work from
        home allowed, and "drop the projects worked on site"); both went away
        on 2026-12-09 with the ``trackerAllowed`` decision (DECISIONS §70),
        because the Server accepts a remote clock-in on an on-site project and
        authorizes the session itself. What a project may do is the Server's
        answer, not a local guess; the caller filters on ``tracker_allowed``
        when it wants the projects this computer can record.
        """
        employee_id = _optional_id(self.session.user_id)
        if employee_id is None:
            raise TrackerApiError(
                None,
                "attendance.options_missing_employee_id",
                "The signed-in session has no employee id; clock-in options cannot be requested.",
            )
        payload = self._authorized_request(
            "GET",
            "/api/Attendance/clock-in/options?userId="
            + urllib.parse.quote(employee_id, safe=""),
        )
        return parse_clock_in_options(payload)

    def get_my_attendance_plans(self) -> list[TrackerAttendancePlan]:
        """The employee's attendance plan per project, with today's window.

        ``Hello.shift`` is one shift for the whole employee, so it answers with
        whichever project the Server picked. This is the per-project answer the
        remote-only Desktop needs to know *when its own work day is*.

        The endpoint pages, and it defaults to ``pageSize=10`` (maximum 100), so
        an employee on 11+ projects silently lost the rest — including the
        remote one this Desktop records (INT-038). The largest page is asked
        for, and ``totalCount`` is followed when a single page cannot hold
        everything.
        """
        plans: list[TrackerAttendancePlan] = []
        seen: set[str] = set()
        page = 1
        while True:
            payload = self._authorized_request(
                "GET",
                f"/api/projects/attendance-plans/me?page={page}&pageSize={ATTENDANCE_PLAN_PAGE_SIZE}",
            )
            added = 0
            for plan in parse_attendance_plans(payload):
                if plan.project_id in seen:
                    continue
                seen.add(plan.project_id)
                plans.append(plan)
                added += 1
            total = _optional_int(payload.get("totalCount")) if isinstance(payload, dict) else None
            # A page that contributes no new plan means the Server is repeating
            # rows (or has no more pages): stop instead of walking up to
            # ATTENDANCE_PLAN_MAX_PAGES while ``len(plans)`` stays below
            # ``totalCount`` because duplicates are filtered by ``seen``.
            if (
                added == 0
                or total is None
                or len(plans) >= total
                or page >= ATTENDANCE_PLAN_MAX_PAGES
            ):
                return plans
            page += 1

    def create_overtime_request(
        self, project_id: int, reason: str
    ) -> TrackerOvertimeRequest:
        """Create the Server-side overtime request before clocking in."""
        clean_reason = str(reason or "").strip()
        if not clean_reason:
            raise TrackerApiError(None, "overtime.reason_required", "A reason is required.")
        payload = self._authorized_request(
            "POST",
            "/api/Attendance/overtime-requests",
            {"reason": clean_reason, "projectId": int(project_id)},
        )
        return parse_overtime_request(payload)

    def clock_in_remote(
        self,
        project_id: int,
        overtime_request_id: int | None = None,
    ) -> TrackerClockInResult:
        """Clock in remotely on a project (regular session or overtime).

        ``userId`` is mandatory here for the same reason it is on the clock-out
        (see :meth:`clock_out_remote`): the Server's request DTO declares a
        non-nullable ``UserId``, so ``[ApiController]`` refuses a body without
        it before the action runs.
        """
        body: dict[str, object] = {
            "projectId": int(project_id),
        }
        if overtime_request_id is not None:
            body["overtimeRequestId"] = int(overtime_request_id)
        user_id = str(getattr(self.session, "user_id", None) or "").strip()
        if user_id:
            body["userId"] = user_id
        else:
            logger.warning(
                "The signed-in session carries no employee id; the Server requires "
                "`userId` on a remote clock-in and will most likely reject this one."
            )
        payload = self._authorized_request(
            "POST",
            "/api/Attendance/WorkFromHome",
            body,
        )
        return parse_clock_in_result(payload)

    def clock_in_remote_overtime(
        self, project_id: int, overtime_request_id: int
    ) -> TrackerClockInResult:
        """Clock in remotely on an existing overtime request."""
        return self.clock_in_remote(
            project_id,
            overtime_request_id=overtime_request_id,
        )

    def clock_out_remote(
        self,
        attendance_id: int,
        reason: str = "Stopped overtime from TTS Desktop",
        departure: str | None = None,
        *,
        clock_out_source: str | None = None,
        timeout: int | None = None,
    ) -> TrackerClockOutResult:
        """Close a Remote Work session; a reason prevents EarlyReasonRequired.

        ``departure`` is the employee's answer to an early clock-out
        (``break`` / ``leavingEarly`` / ``movingProject``, D49). It is only
        meaningful for a regular session, and it is only sent when the caller
        passes one: the Server skips early/late scoring for overtime and
        mission sessions (``AttendanceServices`` guards the block with
        ``!record.IsOvertime``), so the Desktop's overtime clock-out must not
        claim "leaving early" — that would describe the punch wrongly the
        first time this helper is reused for a regular session.

        ``clock_out_source`` says *who* closed the session when the free-text
        reason cannot (E2E finding F3, 2026-12-11). Every Desktop clock-out used
        to be stored as ``manual``, so the Server could not tell a quit from a
        button the employee pressed. The Server reads one value, ``desktop_quit``,
        only from a desktop device token, and keeps the close reason
        ``employeeClockOut`` so older clients are unaffected; Hello and
        SessionClosed then report it as ``closeSource``. Unknown body fields are
        ignored by the Server, so sending this before the Server reads it is
        safe — it simply changes nothing yet.

        ``userId`` is mandatory. ``LegacyUnifiedClockOutRequestDto.UserId`` is a
        non-nullable ``string`` in a ``<Nullable>enable</Nullable>`` project, so
        ``[ApiController]`` treats it as ``[Required]``: a body without it is
        refused by model validation before the action runs, with the generic
        *"One or more validation errors occurred."* and no hint of the field.
        That is what broke every Desktop clock-out (away guard, quit, overtime)
        until 2026-12-07 — the phone always sent the id, the Desktop never did.
        """
        body: dict[str, object] = {
            "attendanceId": int(attendance_id),
            "isWorkFromHome": True,
            "latitude": 0,
            "longitude": 0,
            "reason": str(reason or "").strip() or "Stopped overtime from TTS Desktop",
        }
        user_id = str(getattr(self.session, "user_id", None) or "").strip()
        if user_id:
            body["userId"] = user_id
        else:
            logger.warning(
                "The signed-in session carries no employee id; the Server requires "
                "`userId` on a clock-out and will most likely reject this one."
            )
        if departure is not None:
            normalized = str(departure).strip()
            # Accept any casing from callers but always send the Server's exact
            # camelCase token: the Server compares the departure values as it
            # defines them (``break`` / ``leavingEarly`` / ``movingProject``).
            canonical = {
                "break": "break",
                "leavingearly": "leavingEarly",
                "movingproject": "movingProject",
            }.get(normalized.lower())
            if canonical is None:
                raise ValueError(
                    "departure must be 'break', 'leavingEarly' or 'movingProject'."
                )
            body["departure"] = canonical
        if clock_out_source is not None:
            source = str(clock_out_source).strip()
            if source:
                body["clockOutSource"] = source
                if source != DESKTOP_QUIT_CLOCKOUT_SOURCE:
                    logger.warning(
                        "Clock-out source %r is not one the Server reads; it will "
                        "save `manual`.",
                        source,
                    )
        try:
            payload = self._authorized_request(
                "POST",
                "/api/Attendance/clock-out",
                body,
                timeout=timeout,
            )
        except TrackerApiError as exc:
            # The Server may have closed this attendance *before* us: its
            # no-contact rule closes a session after ten minutes without any
            # request from the desktop (five until 2026-12-09; it is not about
            # tracked activity — an idle desktop that keeps polling is never
            # closed), and the Desktop's own away guard races it. "There
            # is nothing open to close" is the outcome we asked for, so it is a
            # success — reporting it as a failure would show the employee a sync
            # error for a clock-out that already happened.
            if is_already_closed_error(exc.code):
                logger.info(
                    "Attendance %s was already closed by the Server (%s); nothing to do.",
                    attendance_id,
                    exc.code,
                )
                return TrackerClockOutResult(
                    success=True,
                    attendance_id=str(attendance_id),
                    clock_out_at_utc=None,
                    message=exc.message or exc.code,
                )
            raise
        result = parse_clock_out_result(payload)
        if not result.success:
            # Same race, reported as a 200 with ``succeeded: false`` and a
            # ``status`` instead of an HTTP error. Without attendanceId the
            # Server answers ``NoOpenAttendance``; with it, ``AlreadyClockedOut``
            # already arrives as ``succeeded: true``.
            status = _optional_string(payload.get("status")) if isinstance(payload, dict) else None
            if is_already_closed_error(status):
                logger.info(
                    "Attendance %s has no open session (%s); nothing to do.",
                    attendance_id,
                    status,
                )
                return TrackerClockOutResult(
                    success=True,
                    attendance_id=result.attendance_id or str(attendance_id),
                    clock_out_at_utc=result.clock_out_at_utc,
                    message=status,
                )
        return result

    def get_tracker_timeline(self, work_date: date) -> TrackerDayTimeline:
        if not isinstance(work_date, date) or isinstance(work_date, datetime):
            raise TypeError("work_date must be a date.")
        payload = self._authorized_request(
            "GET",
            f"/api/Attendance/tracker/timeline?date={work_date.isoformat()}",
        )
        return parse_tracker_timeline(payload)

    def list_my_overtime_requests(
        self, from_date: date, to_date: date
    ) -> list[dict[str, Any]]:
        """The signed-in employee's own overtime requests in a date range.

        Read-only and display-only: the dashboard shows each request with its
        status so a day that counts 0 minutes can say *why* ("awaiting
        approval"). The Server answers a bare array; a build that wraps it in
        ``items``/``data`` is unwrapped so a contract change cannot empty the
        card. Anything unreadable is dropped, never raised: this call must
        never be the reason the dashboard fails to open.
        """
        if not isinstance(from_date, date) or isinstance(from_date, datetime):
            raise TypeError("from_date must be a date.")
        if not isinstance(to_date, date) or isinstance(to_date, datetime):
            raise TypeError("to_date must be a date.")
        payload = self._authorized_request(
            "GET",
            (
                "/api/Attendance/overtime-requests/me"
                f"?from={from_date.isoformat()}&to={to_date.isoformat()}"
            ),
            timeout=TRACKER_DASHBOARD_TIMEOUT_SECONDS,
        )
        if isinstance(payload, dict):
            for key in ("items", "data", "results"):
                if isinstance(payload.get(key), list):
                    payload = payload[key]
                    break
            else:
                return []
        if not isinstance(payload, list):
            return []
        return [row for row in payload if isinstance(row, dict)]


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
            timeout=TRACKER_DASHBOARD_TIMEOUT_SECONDS,
        )
        return parse_tracker_employee_dashboard(payload)

    def get_client_dashboard(
        self,
        target_date: date | None = None,
        time_zone_id: str | None = None,
    ) -> TrackerClientDashboard:
        """Fetch the Server-computed desktop dashboard payload.

        ``time_zone_id`` is sent **only when the caller passes one**. It used to
        default to the device zone, which had two costs:

        1. it overrode the employee's plan zone, so the Desktop could disagree
           with the Admin dashboard (and with payroll) for a device set to
           another zone;
        2. the Server treats an explicit zone as "compute live" and skips the
           stored day summaries (``TtsClientDashboardService.GetAsync``), so
           every open recomputed ~90 days.

        ``None`` now means "the Server decides", which is its documented default
        (the employee's shift zone). A caller that really wants another zone
        still passes it explicitly.
        """
        if target_date is not None and (not isinstance(target_date, date) or isinstance(target_date, datetime)):
            raise TypeError("target_date must be a date or None.")
        params: dict[str, str] = {}
        if target_date is not None:
            params["date"] = target_date.isoformat()
        if time_zone_id:
            params["timeZoneId"] = str(time_zone_id)
        query = f"?{urllib.parse.urlencode(params)}" if params else ""
        payload = self._authorized_request(
            "GET",
            f"/api/Attendance/tracker/dashboard/client{query}",
            timeout=TRACKER_DASHBOARD_TIMEOUT_SECONDS,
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

    def upload_client_sessions(self, sessions: list[dict[str, Any]]) -> TrackerClientSessionBatchResult:
        """Upload the client's own closed meetings and overtime (INT-002).

        Each item carries ``clientSessionId`` (stable per installation and
        row), ``type`` "meeting"/"overtime", ``source`` auto/tray/manual,
        Unix-second ``startTs``/``endTs``, and optional
        ``note``/``reason``/``isPause``. Meeting items may also carry
        ``remoteProjectId`` and ``meetingProjectId`` (the call-start choice);
        the same shape is used by the hub's ``SendSessions``. The wire body is
        ``{"sessions": [...]}`` (no batchId — that field only exists on the
        segments/events contracts). The Server answers with per-item
        ``saved`` / ``unchanged`` / ``refused``; a resend with the same key and
        changed times/projects moves the stored meeting record.
        """
        payload = self._authorized_request(
            "POST",
            "/api/Attendance/tracker/client-sessions",
            {"sessions": list(sessions)},
        )
        return parse_client_session_batch_result(payload)

    def _authorized_request(
        self,
        method: str,
        route: str,
        payload: dict[str, Any] | None = None,
        *,
        timeout: int | None = None,
    ) -> Any:
        session = self.session
        if not session.access_token:
            # Started from a stored profile while the network was down
            # (INT-007): there is no in-memory token yet, so get one before the
            # first call instead of spending a request on a guaranteed 401.
            session = self.refresh_access_token(force=True)
        try:
            return self._request_once(method, route, payload, session, timeout=timeout)
        except TrackerApiError as exc:
            if exc.status_code != 401:
                raise

        refreshed = self.refresh_access_token(
            force=True,
            expected_access_token=session.access_token,
        )
        return self._request_once(method, route, payload, refreshed, timeout=timeout)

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
        *,
        timeout: int | None = None,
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
            with urlopen(request, timeout=timeout or self.timeout) as response:
                response_body = response.read()
        except HTTPError as exc:
            try:
                error_body = json.loads(exc.read().decode("utf-8"))
            except (UnicodeError, json.JSONDecodeError):
                error_body = {}
            code, message = problem_details(error_body)
            raise TrackerApiError(
                exc.code,
                code,
                message,
                retry_after_seconds=_parse_retry_after(exc.headers),
            ) from exc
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

    # Both fields are additions to the documented Hello: a malformed value must
    # never reject an otherwise usable Hello (sign-in and capture come first).
    last_closed: TrackerSessionClosed | None = None
    raw_closed = data.get("lastClosedSession")
    if raw_closed is not None:
        try:
            last_closed = parse_session_closed(raw_closed)
        except TrackerApiError as exc:
            logger.warning("Ignoring an unusable Hello lastClosedSession: %s", exc.message)

    decisions: list[TrackerOvertimeDecision] = []
    raw_decisions = data.get("recentOvertimeDecisions")
    if isinstance(raw_decisions, list):
        for entry in raw_decisions:
            try:
                decisions.append(parse_overtime_decision(entry))
            except TrackerApiError as exc:
                logger.warning("Ignoring an unusable Hello overtime decision: %s", exc.message)
    elif raw_decisions is not None:
        logger.warning("Hello recentOvertimeDecisions is not a list; ignoring it.")

    return TrackerHelloData(
        session=parse_session(data["session"]),
        settings=parse_settings(data["settings"]),
        shift=_parse_shift(data["shift"]),
        holidays=holidays,
        server_time_utc=server_time,
        is_final=_optional_bool(data.get("isFinal")),
        final_at_utc=_optional_utc(data.get("finalAtUtc"), "Hello response finalAtUtc"),
        result_version=_optional_scalar(data.get("resultVersion")),
        shift_reason=_optional_string(data.get("shiftReason")),
        days=_parse_hello_days(data.get("days")),
        last_closed_session=last_closed,
        recent_overtime_decisions=tuple(decisions),
    )


def _parse_hello_days(value: Any) -> tuple[TrackerDayStatus, ...]:
    """Parse ``Hello.days`` leniently.

    The list is an addition to the documented Hello, so a malformed entry must
    never reject an otherwise usable Hello: unknown or broken rows are dropped
    and logged instead of breaking sign-in and capture.
    """
    if value is None:
        return ()
    if not isinstance(value, list):
        logger.warning("Hello response 'days' is not a list; ignoring it.")
        return ()
    days: list[TrackerDayStatus] = []
    for entry in value:
        if not isinstance(entry, dict):
            logger.warning("Ignoring a non-object Hello 'days' entry: %r", entry)
            continue
        work_date = entry.get("workDate")
        is_final = entry.get("isFinal")
        if not isinstance(work_date, str) or not isinstance(is_final, bool):
            logger.warning("Ignoring an incomplete Hello 'days' entry: %r", entry)
            continue
        try:
            parsed_date = date.fromisoformat(work_date)
        except ValueError:
            logger.warning("Ignoring a Hello 'days' entry with an invalid date: %r", work_date)
            continue
        if parsed_date.isoformat() != work_date:
            logger.warning("Ignoring a Hello 'days' entry with a non-canonical date: %r", work_date)
            continue
        days.append(
            TrackerDayStatus(
                work_date=work_date,
                is_final=is_final,
                final_at_utc=_optional_utc(
                    entry.get("finalAtUtc"), "Hello days finalAtUtc"
                ),
                result_version=_optional_scalar(entry.get("resultVersion")),
            )
        )
    return tuple(days)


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
        close_reason=_optional_string(data.get("closeReason")),
    )


def parse_live_meeting(value: Any) -> TrackerLiveMeeting | None:
    """Parse one ``LiveMeetingDto``; ``None`` (204) or a bad row means no meeting.

    Deliberately lenient: the endpoint is additive and a half-written or old
    Server row must never stop the desktop from closing the session it does
    know about.
    """
    if value is None:
        return None
    data = _require_object(value, "live meeting")
    attendance_id = _optional_int(data.get("attendanceId"))
    if attendance_id is None or attendance_id <= 0:
        # A meeting under a minute has no attendance session; there is nothing
        # for a desktop clock-out to close.
        return None
    running = data.get("running")
    if running is not None and not isinstance(running, bool):
        return None
    check_in = _optional_utc(data.get("startUtc"), "live meeting startUtc")
    return TrackerLiveMeeting(
        attendance_id=attendance_id,
        project_id=_optional_int(data.get("projectId")),
        project_name=_optional_string(data.get("projectName")),
        tracking_method=_optional_string(data.get("trackingMethod")),
        remote_attendance_id=_optional_int(data.get("remoteAttendanceId")),
        meeting_name=_optional_string(data.get("meetingName")),
        start_utc=check_in,
        running=True if running is None else running,
    )


def parse_overtime_decision(value: Any) -> TrackerOvertimeDecision:
    """Parse the ``OvertimeRequestChanged`` hub payload (FR-17.7).

    ``requestId`` and ``status`` are required: a decision without them cannot be
    announced. The review time and the reviewer's note stay optional so a
    minimal Server payload still parses.
    """
    data = _require_object(value, "Overtime request decision")
    request_id = _required_id(data, "requestId")
    if request_id is None:
        raise _invalid_response("Overtime request decision requestId is required.")
    status = _required_string(data, "status")
    return TrackerOvertimeDecision(
        request_id=request_id,
        status=str(status),
        reviewed_at_utc=_optional_utc(
            data.get("reviewedAtUtc"), "Overtime request decision reviewedAtUtc"
        ),
        reason=_optional_string(data.get("reason")) or _optional_string(data.get("note")),
    )


def parse_session_closed(value: Any) -> TrackerSessionClosed:
    """Parse ``SessionClosed`` / ``Hello.lastClosedSession`` (2026-12-02).

    ``attendanceId`` is the only required field: it identifies which session
    ended. Everything else is information the Desktop shows when present and
    silently omits when not, so a minimal Server payload still works.
    """
    data = _require_object(value, "Session closed payload")
    attendance_id = _required_id(data, "attendanceId")
    if attendance_id is None:
        raise _invalid_response("Session closed attendanceId is required.")
    return TrackerSessionClosed(
        attendance_id=str(attendance_id),
        project_id=_optional_id(data.get("projectId")),
        project_name=_optional_string(data.get("projectName")),
        check_in_utc=_optional_utc(data.get("checkInUtc"), "Session closed checkInUtc"),
        clock_out_utc=_optional_utc(data.get("clockOutUtc"), "Session closed clockOutUtc"),
        close_reason=_optional_string(data.get("closeReason")),
        close_source=_optional_string(data.get("closeSource")),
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
        # Lenient on purpose: this is a capability announcement, so a Server
        # that predates it must keep working with the field simply absent.
        activity_context_enabled=_optional_bool(data.get("activityContextEnabled")) or False,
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
        close_reason=_optional_string(data.get("closeReason")),
    )


def parse_project(value: Any) -> TrackerProject:
    """Parse ONE ``ProjectDto`` from ``GET /api/projects/by-employee``.

    Strict on identity (``id``, ``name``, ``active``) and lenient on everything
    else, so an unfamiliar optional field can never block the project cache.
    """
    data = _require_object(value, "Project")
    project_id = _optional_id(data.get("id"))
    if project_id is None:
        raise _invalid_response("Project id must be a non-empty string or integer.")
    name = _optional_string(data.get("name"))
    if name is None:
        raise _invalid_response(f"Project {project_id} has no name.")
    # `active` is the archived flag. Treat a missing value as active=True so a
    # partially-populated DTO does not silently hide a live project.
    active = _optional_bool(data.get("active"))
    if active is None:
        active = True
    return TrackerProject(
        project_id=project_id,
        name=name.strip(),
        active=active,
        status=_optional_string(data.get("status")),
        organization_id=_optional_id(data.get("organizationId")),
        organization_name=_optional_string(data.get("organizationName")),
        business_unit_id=_optional_id(data.get("businessUnitId")),
        business_unit_name=_optional_string(data.get("businessUnitName")),
        work_from_home_allowed=_optional_bool(data.get("workFromHomeAllowed")),
        tracker_allowed=_optional_bool(data.get("trackerAllowed")),
        updated_at=_optional_utc(data.get("updatedAt"), "updatedAt"),
    )


def parse_projects(payload: Any) -> list[TrackerProject]:
    """Parse a ``ProjectDto[]`` response, tolerating a wrapping envelope."""
    if isinstance(payload, list):
        raw_projects: Any = payload
    elif isinstance(payload, dict):
        raw_projects = next(
            (payload[key] for key in ("items", "projects", "data", "result") if isinstance(payload.get(key), list)),
            None,
        )
    else:
        raw_projects = None
    if not isinstance(raw_projects, list):
        raise _invalid_response("Projects response must be a list.")

    projects: list[TrackerProject] = []
    seen: set[str] = set()
    for value in raw_projects:
        project = parse_project(value)
        if project.project_id in seen:
            # A duplicated id would violate the cache's UNIQUE(remote_id)
            # index mid-transaction, so de-duplicate here instead.
            logger.warning("Server returned duplicate project id %s; keeping the first.", project.project_id)
            continue
        seen.add(project.project_id)
        projects.append(project)
    return projects


def parse_clock_in_options(payload: Any) -> list[TrackerProjectOption]:
    """Parse the documented ``ClockInProjectOptionDto[]`` response."""
    if isinstance(payload, list):
        raw_options: Any = payload
    elif isinstance(payload, dict):
        # The Server wraps the collection in ``ClockInOptionsDto``: the array is
        # ``projects`` (``requiresProjectSelection``, ``pendingProjectRequest``
        # and friends sit beside it). ``items``/``data``/``result`` stay as a
        # forward-compatible fallback for older or enveloped builds.
        raw_options = next(
            (
                payload[key]
                for key in ("projects", "items", "options", "data", "result")
                if isinstance(payload.get(key), list)
            ),
            None,
        )
    else:
        raw_options = None
    if not isinstance(raw_options, list):
        raise _invalid_response("Clock-in options response must be a list.")

    options: list[TrackerProjectOption] = []
    for value in raw_options:
        data = _require_object(value, "Clock-in option")
        project_id = _optional_int(data.get("projectId"))
        if project_id is None:
            raise _invalid_response("Clock-in option projectId must be an integer.")
        options.append(
            TrackerProjectOption(
                project_id=project_id,
                name=_required_string(data, "name"),
                work_type=_optional_string(data.get("workType")) or "",
                is_flexible=_required_bool(data, "isFlexible"),
                work_from_home_allowed=_required_bool(data, "workFromHomeAllowed"),
                flexible_on_site=_required_bool(data, "flexibleOnSite"),
                wfh_request_id=_optional_int(data.get("wfhRequestId")),
                pending_wfh_request_id=_optional_int(data.get("pendingWfhRequestId")),
                wfh_request_allowed_now=_optional_bool(data.get("wfhRequestAllowedNow")) or False,
                tracker_allowed=_optional_bool(data.get("trackerAllowed")),
            )
        )
    return options


def parse_attendance_plans(payload: Any) -> list[TrackerAttendancePlan]:
    """Parse ``GET api/projects/attendance-plans/me``.

    The Server wraps the list in ``{data, totalCount}``. A plan without a
    ``projectId`` cannot be matched to a project, so it is skipped rather than
    failing the whole read: the plan window only refines the banner, it must
    never stop the client from working.
    """
    if isinstance(payload, list):
        raw: Any = payload
    elif isinstance(payload, dict):
        raw = next(
            (payload[key] for key in ("data", "items", "result") if isinstance(payload.get(key), list)),
            None,
        )
    else:
        raw = None
    if not isinstance(raw, list):
        raise _invalid_response("Attendance plans response must be a list.")

    plans: list[TrackerAttendancePlan] = []
    for value in raw:
        if not isinstance(value, dict):
            continue
        project_id = _optional_id(value.get("projectId"))
        if project_id is None:
            continue
        week: list[TrackerPlanDay] = []
        for entry in value.get("week") or ():
            if not isinstance(entry, dict):
                continue
            week.append(
                TrackerPlanDay(
                    day=_optional_string(entry.get("day")),
                    day_index=_optional_int(entry.get("dayIndex")),
                    status=_optional_string(entry.get("status")),
                    is_working_day=bool(entry.get("isWorkingDay")),
                    clock_in=_optional_string(entry.get("clockIn")),
                    clock_out=_optional_string(entry.get("clockOut")),
                )
            )
        plans.append(
            TrackerAttendancePlan(
                project_id=project_id,
                project_name=_optional_string(value.get("projectName")),
                time_zone_id=_optional_string(value.get("timeZoneId")),
                work_type=_optional_string(value.get("workType")) or "",
                tracker_allowed=_optional_bool(value.get("trackerAllowed")),
                plan_name=_optional_string(value.get("planName")),
                plan_type=_optional_string(value.get("planType")),
                clock_in=_optional_string(value.get("clockIn")),
                clock_out=_optional_string(value.get("clockOut")),
                working_days=tuple(
                    str(day) for day in (value.get("workingDays") or ()) if isinstance(day, str)
                ),
                week=tuple(week),
                flexible_work_type=_optional_string(value.get("flexibleWorkType")),
            )
        )
    return plans


def parse_overtime_request(payload: Any) -> TrackerOvertimeRequest:
    data = _require_object(payload, "Overtime request response")
    request_id = _optional_int(data.get("id"))
    if request_id is None:
        raise _invalid_response("Overtime request id must be an integer.")
    return TrackerOvertimeRequest(
        request_id=request_id,
        category=_optional_string(data.get("category")) or "",
        status=_optional_string(data.get("status")) or "",
        reason=_optional_string(data.get("reason")) or "",
        can_clock_in=_required_bool(data, "canClockIn"),
        project_id=_optional_int(data.get("projectId")),
        work_type=_optional_string(data.get("workType")),
    )


def parse_clock_in_result(payload: Any) -> TrackerClockInResult:
    data = _require_object(payload, "Remote clock-in response")
    attendance_id = _optional_id(data.get("attendanceId", data.get("id")))
    explicit_success = _optional_bool(data.get("success"))
    success = bool(explicit_success) if explicit_success is not None else attendance_id is not None
    return TrackerClockInResult(
        success=success,
        attendance_id=attendance_id,
        project_id=_optional_id(data.get("projectId")),
        message=_optional_string(data.get("message") or data.get("detail")),
        status=_optional_string(data.get("status")),
    )


#: Server codes that mean "this attendance is already closed / there is no open
#: attendance". The Server returns ``AlreadyClockedOut`` when a repeated
#: clock-out carries an ``attendanceId`` and ``NoOpenAttendance`` when it does
#: not — both describe the state we were trying to reach.
_ALREADY_CLOSED_CODES = frozenset({"alreadyclockedout", "noopenattendance"})


def is_already_closed_error(code: str | None) -> bool:
    """True when a clock-out failed only because there was nothing to close.

    Matched on a suffix of the alphanumeric-normalised code, so
    ``AlreadyClockedOut``, ``already_clocked_out`` and
    ``attendance.already_clocked_out`` are all recognised.
    """
    normalized = "".join(ch for ch in str(code or "").lower() if ch.isalnum())
    if not normalized:
        return False
    return any(normalized.endswith(token) for token in _ALREADY_CLOSED_CODES)


def parse_clock_out_result(payload: Any) -> TrackerClockOutResult:
    data = _require_object(payload, "Remote clock-out response")
    # The Server answers with ``succeeded``; older/other payloads use
    # ``success``. Reading only one of them silently defaulted a
    # ``succeeded: false`` answer to "success", which hid real failures.
    raw_success = data.get("success")
    if raw_success is None:
        raw_success = data.get("succeeded")
    explicit_success = _optional_bool(raw_success)
    return TrackerClockOutResult(
        success=True if explicit_success is None else explicit_success,
        attendance_id=_optional_id(data.get("attendanceId", data.get("id"))),
        clock_out_at_utc=_optional_utc(data.get("clockOutAtUtc"), "clockOutAtUtc"),
        message=_optional_string(
            data.get("message") or data.get("detail") or data.get("status")
        ),
    )


#: Maps every spelling of a segment type to the vocabulary the dashboard
#: template styles (``block-work`` / ``block-meeting`` / ``block-overtime`` /
#: ``block-break`` / ``block-inactive``).
#:
#: The Server's ``TrackerSegmentTypes`` emits ``remote`` (its default),
#: ``overtime`` and ``meeting``. ``remote`` used to fall through to
#: ``unknown``, so a day of tracked remote time rendered as unstyled
#: white-on-white blocks with no tooltip (INT-001).
#:
#: ``worked``/``idle`` stay as accepted aliases for rows already persisted in
#: the local timeline cache from earlier builds.
SEGMENT_TYPE_WORK = "work"
SEGMENT_TYPE_MEETING = "meeting"
SEGMENT_TYPE_OVERTIME = "overtime"
SEGMENT_TYPE_BREAK = "break"
SEGMENT_TYPE_INACTIVE = "inactive"

_SEGMENT_TYPE_MAP: dict[str, str] = {
    "remote": SEGMENT_TYPE_WORK,
    "worked": SEGMENT_TYPE_WORK,
    "active": SEGMENT_TYPE_WORK,
    "work": SEGMENT_TYPE_WORK,
    "idle": SEGMENT_TYPE_INACTIVE,
    "inactive": SEGMENT_TYPE_INACTIVE,
    "meeting": SEGMENT_TYPE_MEETING,
    "overtime": SEGMENT_TYPE_OVERTIME,
    "break": SEGMENT_TYPE_BREAK,
    "pause": SEGMENT_TYPE_BREAK,
}


def _parse_timeline_segment(raw: Any) -> TimelineSegment | None:
    """Parse one server segment object into a TimelineSegment.

    Returns None when the object is missing required timestamps so callers can
    skip unparseable entries without failing the entire timeline response.
    """
    if not isinstance(raw, dict):
        return None

    # Timestamps: accept startedAtUtc / startUtc / start_at_utc and the same
    # pattern for end, tolerating whatever casing the Server uses.
    def _pick(obj: dict[str, Any], *keys: str) -> str | None:
        for k in keys:
            v = obj.get(k)
            if isinstance(v, str) and v.strip():
                return v.strip()
        return None

    started_raw = _pick(raw, "startedAtUtc", "startUtc", "start_at_utc", "startAt", "StartedAtUtc", "StartUtc")
    ended_raw = _pick(raw, "endedAtUtc", "endUtc", "end_at_utc", "endAt", "EndedAtUtc", "EndUtc")
    if not started_raw or not ended_raw:
        return None

    def _to_ts(iso: str) -> int:
        try:
            text = iso
            if text.endswith(("Z", "z")):
                text = text[:-1] + "+00:00"
            parsed = datetime.fromisoformat(text)
            if parsed.tzinfo is None:
                return 0
            return int(parsed.astimezone(timezone.utc).timestamp())
        except (ValueError, OSError):
            return 0

    started_ts = _to_ts(started_raw)
    ended_ts = _to_ts(ended_raw)
    if started_ts == 0 or ended_ts == 0 or ended_ts <= started_ts:
        return None

    # Segment type: accept "type", "segmentType", "status", "kind", etc.
    raw_type = _pick(raw, "type", "segmentType", "segment_type", "status", "kind", "Type", "SegmentType")
    normalised_type = _SEGMENT_TYPE_MAP.get((raw_type or "").strip().lower(), "unknown")

    application = _pick(raw, "application", "app", "appName", "Application")
    note = _pick(raw, "note", "Note", "description")
    # The Desktop already sends ``context`` with every Segment it uploads
    # (``remote_capture.segment_wire_payload``); the timeline read echoes it in
    # some Server builds. Without this the dashboard could only ever say
    # "chrome.exe" for a block that happened in a known tab.
    context = _pick(raw, "context", "Context", "contextLabel")

    return TimelineSegment(
        segment_type=normalised_type,
        started_at_utc=started_raw,
        ended_at_utc=ended_raw,
        started_ts=started_ts,
        ended_ts=ended_ts,
        application=application,
        note=note,
        raw=dict(raw),
        context=context,
    )


def _parse_timeline_meeting(raw: Any) -> TimelineMeeting | None:
    """Parse one PR #212 ``timeline.meetings[]`` item, skipping bad timestamps."""
    if not isinstance(raw, dict):
        return None

    def _pick(*keys: str) -> str | None:
        for key in keys:
            value = raw.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
        return None

    started_raw = _pick("startUtc", "startedAtUtc", "start_at_utc")
    ended_raw = _pick("endUtc", "endedAtUtc", "end_at_utc")
    if not started_raw or not ended_raw:
        return None
    try:
        started = parse_utc_iso(started_raw, "Meeting startUtc")
        ended = parse_utc_iso(ended_raw, "Meeting endUtc")
    except TrackerApiError:
        return None
    if started is None or ended is None or ended <= started:
        return None

    return TimelineMeeting(
        attendance_id=_optional_id(raw.get("attendanceId")),
        project_id=_optional_id(raw.get("projectId")),
        started_at_utc=_format_utc_iso(started),
        ended_at_utc=_format_utc_iso(ended),
        started_ts=int(started.timestamp()),
        ended_ts=int(ended.timestamp()),
        raw=dict(raw),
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

    raw_segments = data.get("segments")
    segments: list[TimelineSegment] = []
    if isinstance(raw_segments, list):
        for item in raw_segments:
            seg = _parse_timeline_segment(item)
            if seg is not None:
                segments.append(seg)

    # PR #212: attendance meetings are a separate additive list. An older
    # Server omits it, so an otherwise identical day stays unchanged.
    raw_meetings = data.get("meetings")
    meetings: list[TimelineMeeting] = []
    if isinstance(raw_meetings, list):
        for item in raw_meetings:
            meeting = _parse_timeline_meeting(item)
            if meeting is not None:
                meetings.append(meeting)

    return TrackerDayTimeline(
        employee_id=employee_id,
        work_date=work_date,
        is_final=_optional_bool(data.get("isFinal")),
        final_at_utc=_optional_utc(data.get("finalAtUtc"), "Tracker timeline finalAtUtc"),
        result_version=_optional_scalar(data.get("resultVersion")),
        segments=tuple(segments),
        payload=data,
        meetings=tuple(meetings),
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


def parse_client_session_batch_result(payload: Any) -> TrackerClientSessionBatchResult:
    """Parse the per-item acknowledgment of POST client-sessions (INT-002).

    ``clientSessionId`` may be absent/null on a refused item that had no usable
    id, so unlike the segment parser it is optional here; ``status`` stays
    required. ``attendanceId`` is an integer or null on the wire.
    ``meetingAttendanceId`` is optional and read without requiring the key, so
    this parser keeps working against a Server that has not shipped it yet.
    """
    data = _require_object(payload, "Client session batch response")
    results_value = data.get("results")
    if not isinstance(results_value, list):
        raise _invalid_response("Client session batch response results must be a list.")
    results: list[TrackerClientSessionResult] = []
    for value in results_value:
        item = _require_object(value, "Client session result")
        raw_id = item.get("clientSessionId")
        results.append(
            TrackerClientSessionResult(
                client_session_id=str(raw_id) if isinstance(raw_id, str) and raw_id.strip() else None,
                status=str(_required_string(item, "status")),
                attendance_id=_required_id(item, "attendanceId"),
                code=_required_string(item, "code", nullable=True),
                meeting_attendance_id=_optional_id(item.get("meetingAttendanceId")),
            )
        )
    return TrackerClientSessionBatchResult(results=tuple(results))


def _optional_bool(value: Any) -> bool | None:
    return value if isinstance(value, bool) else None


def _optional_string(value: Any) -> str | None:
    return value if isinstance(value, str) and value.strip() else None


def _optional_int(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.strip().isdigit():
        return int(value.strip())
    return None


def _optional_id(value: Any) -> str | None:
    """Normalize an optional string/integer identifier without rejecting null."""
    if value is None:
        return None
    if isinstance(value, bool):
        return None
    if isinstance(value, (str, int)) and str(value).strip():
        return str(value).strip()
    return None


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
