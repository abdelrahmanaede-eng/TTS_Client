"""Server eligibility rules for Desktop activity capture.

The Desktop is a **remote-only** tool (Server team, 2026-12-02): it records only
while an open *mobile remote* session exists, and that session is only ever
carried by the tracker hub (``Hello.session`` / ``SessionChanged``). On-site,
mission and overtime sessions never appear there, so nothing else can authorize
recording — not the shift, not ``GET api/Attendance/state`` (which answers
``CLOCKED_IN`` for every kind of open session).

Shift, attendance and overtime stay in :class:`Eligibility` because the Server
still uses them for reporting, notifications and the missing clock-in banner.
They are deliberately *not* part of :attr:`CapturePolicy.capture_allowed`.

This module is pure: it never reads local activity or local configuration and
never invents Server values. Every input comes from the Server state supplied
by the caller. A rejected/cancelled/expired request simply does not qualify, so
automatic tracking stops on the next evaluation without any local
reinterpretation.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Iterable, Sequence

SHIFT_REASON = "shift"
ATTENDANCE_REASON = "attendance"
OVERTIME_REASON = "overtime"

#: How long the Desktop may go without reaching the Server and still record.
#:
#: An offline device cannot upload what it collects, and the employee has no way
#: to know the time stopped counting, so the client stops on its own after five
#: minutes. The tray says so, and the work already captured stays local and is
#: uploaded when the connection returns.
OFFLINE_CAPTURE_CUTOFF_SECONDS = 300

#: Only these Server states authorize activity inside the requested interval.
OVERTIME_QUALIFYING_STATES = frozenset({"pending", "approved"})


def as_utc(value: datetime | None) -> datetime | None:
    """Return an aware UTC datetime, or ``None`` for missing/naive values.

    Naive values are never interpreted (contract section 7): an unknown zone is
    unknown, not UTC.
    """
    if not isinstance(value, datetime):
        return None
    if value.tzinfo is None or value.utcoffset() is None:
        return None
    return value.astimezone(timezone.utc)


def parse_utc(value: object) -> datetime | None:
    """Parse an ISO-8601 Server timestamp; ``None`` when it is unusable."""
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    return as_utc(parsed)


@dataclass(frozen=True)
class OvertimeRequest:
    """One Server overtime request with its requested interval and state."""

    request_id: str
    start_utc: datetime
    end_utc: datetime
    status: str

    @property
    def normalized_status(self) -> str:
        return str(self.status or "").strip().casefold()

    @property
    def qualifies(self) -> bool:
        return self.normalized_status in OVERTIME_QUALIFYING_STATES

    def covers(self, now_utc: datetime) -> bool:
        start = as_utc(self.start_utc)
        end = as_utc(self.end_utc)
        now = as_utc(now_utc)
        if start is None or end is None or now is None:
            return False
        return start <= now < end


@dataclass(frozen=True)
class Eligibility:
    """Outcome of one eligibility evaluation."""

    eligible: bool
    reason: str | None
    shift_active: bool = False
    attendance_active: bool = False
    overtime_active: bool = False
    overtime_request_id: str | None = None


@dataclass(frozen=True)
class CapturePolicy:
    """Authoritative, fail-closed result for activity collection."""

    eligibility: Eligibility
    tracking_enabled: bool
    app_tracking_enabled: bool
    tracker_allowed: bool
    #: An open *mobile remote* session, as carried by the tracker hub
    #: (``Hello.session`` / ``SessionChanged``). On-site, mission and overtime
    #: sessions are never sent there, so this flag is the whole remote-only
    #: rule: no session, no recording.
    remote_session_active: bool = False
    #: The Server was reached recently (see
    #: :data:`OFFLINE_CAPTURE_CUTOFF_SECONDS`). A device that has been offline
    #: for longer must not keep collecting: nothing it records could be
    #: attributed or uploaded, and the employee would believe the time counts.
    server_reachable: bool = True

    @property
    def capture_allowed(self) -> bool:
        """Whether the Server permits recording right now.

        Four conditions, and every one of them is the Server's answer:

        * an open mobile remote session exists (the hub says so);
        * the employee's tracking setting is on;
        * the session's project allowed the tracker when it started;
        * the device has reached the Server within the last five minutes.

        Shift and overtime windows keep their Server meaning for reporting, but
        they never authorize recording — neither does a plain attendance
        (on-site or mission) reported by ``GET api/Attendance/state``.
        """
        return (
            self.tracking_enabled
            and self.tracker_allowed
            and self.remote_session_active
            and self.server_reachable
        )


def evaluate_capture_policy(
    now_utc: datetime,
    *,
    shift_start_utc: datetime | None = None,
    shift_end_utc: datetime | None = None,
    attendance_active: bool = False,
    server_overtime_active: bool = False,
    server_overtime_request_id: str | None = None,
    overtime_requests: Iterable[OvertimeRequest] | Sequence[OvertimeRequest] = (),
    tracking_enabled: bool = False,
    app_tracking_enabled: bool = False,
    tracker_allowed: bool = True,
    remote_session_active: bool = False,
    server_reachable: bool = True,
) -> CapturePolicy:
    """Combine Server eligibility and the separate collection restrictions."""
    eligibility = evaluate_capture_eligibility(
        now_utc,
        shift_start_utc=shift_start_utc,
        shift_end_utc=shift_end_utc,
        attendance_active=attendance_active,
        server_overtime_active=server_overtime_active,
        server_overtime_request_id=server_overtime_request_id,
        overtime_requests=overtime_requests,
    )
    return CapturePolicy(
        eligibility=eligibility,
        tracking_enabled=bool(tracking_enabled),
        app_tracking_enabled=bool(app_tracking_enabled),
        tracker_allowed=bool(tracker_allowed),
        remote_session_active=bool(remote_session_active),
        server_reachable=bool(server_reachable),
    )


def shift_window(shift: object | None) -> tuple[datetime | None, datetime | None]:
    """Return ``(startUtc, endUtc)`` from a Server shift DTO, if usable.

    A day off or a shift without both UTC bounds cannot authorize tracking.
    """
    if shift is None:
        return None, None
    if bool(getattr(shift, "is_day_off", False)):
        return None, None
    start = parse_utc(getattr(shift, "start_utc", None))
    end = parse_utc(getattr(shift, "end_utc", None))
    if start is None or end is None or end <= start:
        return None, None
    return start, end


def evaluate_capture_eligibility(
    now_utc: datetime,
    *,
    shift_start_utc: datetime | None = None,
    shift_end_utc: datetime | None = None,
    attendance_active: bool = False,
    server_overtime_active: bool = False,
    server_overtime_request_id: str | None = None,
    overtime_requests: Iterable[OvertimeRequest] | Sequence[OvertimeRequest] = (),
) -> Eligibility:
    """Evaluate the OR of the three approved authoritative conditions."""
    now = as_utc(now_utc)
    if now is None:
        return Eligibility(eligible=False, reason=None)

    start = as_utc(shift_start_utc)
    end = as_utc(shift_end_utc)
    shift_active = bool(start is not None and end is not None and start <= now < end)

    attendance = bool(attendance_active)

    overtime_active = bool(server_overtime_active)
    overtime_request_id: str | None = (
        str(server_overtime_request_id) if server_overtime_active and server_overtime_request_id else None
    )
    for request in overtime_requests or ():
        if overtime_active:
            break
        if not isinstance(request, OvertimeRequest):
            continue
        if request.qualifies and request.covers(now):
            overtime_active = True
            overtime_request_id = request.request_id
            break

    if shift_active:
        reason: str | None = SHIFT_REASON
    elif attendance:
        reason = ATTENDANCE_REASON
    elif overtime_active:
        reason = OVERTIME_REASON
    else:
        reason = None

    return Eligibility(
        eligible=bool(shift_active or attendance or overtime_active),
        reason=reason,
        shift_active=shift_active,
        attendance_active=attendance,
        overtime_active=overtime_active,
        overtime_request_id=overtime_request_id,
    )
