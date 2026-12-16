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

import logging
from dataclasses import dataclass
from datetime import datetime, time, timedelta, timezone
from typing import Iterable, Sequence

logger = logging.getLogger(__name__)

SHIFT_REASON = "shift"
ATTENDANCE_REASON = "attendance"
OVERTIME_REASON = "overtime"

#: How long the Desktop may go without reaching the Server and still record.
#:
#: An offline device cannot upload what it collects, and the employee has no way
#: to know the time stopped counting, so the client stops on its own after ten
#: minutes (five until 2026-12-09, when the owner asked for ten: a person who
#: keeps working through a ten-minute outage must not lose those minutes). The
#: tray says so, and the work already captured stays local and is uploaded
#: when the connection returns.
#:
#: This is the client's half of one grace period. The Server's no-contact
#: sweep is the other half: it closes a session ten minutes after the Desktop's
#: last request (five until 2026-12-09, so the two halves now match). A desktop
#: that sits idle but keeps polling is never closed — the sweep counts requests,
#: not tracked activity.
OFFLINE_CAPTURE_CUTOFF_SECONDS = 600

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
        * the device has reached the Server within the last ten minutes.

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

    @property
    def block_reason(self) -> str | None:
        """The single reason recording is off, or ``None`` when it may record.

        The four conditions above are checked in the order the employee can act
        on them: open a session, ask for tracking to be enabled, pick another
        project, then wait for the connection. One reason, not a list — a tray
        tooltip that lists four possibilities tells nobody anything.
        """
        if self.capture_allowed:
            return None
        if not self.remote_session_active:
            return "no_session"
        if not self.tracking_enabled:
            return "tracking_off"
        if not self.tracker_allowed:
            return "project_blocked"
        return "offline"


#: Decision 1a (2026-12-12): the Server's open remote session is the only
#: authority for evidence. ``Project.TrackerAllowed`` / the hub's
#: ``trackerAllowed`` flag no longer gates **collection** (``tracker.py``) or
#: **upload** (``RemoteUploader``). It stays as one named switch so a future
#: policy change has a single place to flip instead of two components that
#: disagree (audit F1: collection ignored the flag while the uploader deleted
#: the evidence it had just collected).
TRACKER_ALLOWED_GATES_EVIDENCE = False


def evidence_upload_allowed(tracker_allowed: bool | None) -> bool:
    """Single source of truth: may evidence of this session be uploaded?

    ``tracker_allowed`` is the flag stored with the session snapshot (``None``
    when the Server did not say). Under decision 1a the answer is always
    ``True``: a session that was recorded locally is uploaded, and the Server
    remains the only authority that can refuse an item (``refused`` /
    ``tracker_disabled``). The parameter is kept so callers still pass the
    stored value and a future gate has one place to live.
    """
    if not TRACKER_ALLOWED_GATES_EVIDENCE:
        return True
    return tracker_allowed is not False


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


def is_scheduled_day_off(
    shift: object | None,
    plans: Iterable[object] | None,
    now_utc: datetime,
) -> bool:
    """True when the Server has told us today has **no scheduled shift**.

    This is the day-off case in which the Server books a remote session as
    remote overtime rather than an ordinary clock-in (D3, FR-12). It is
    deliberately stricter than "no shift window": an empty plan cache, an
    unreadable time zone or an unavailable Server are all *unknown*, not a
    confirmed day off, and must not be reported as overtime.

    Only two authoritative answers count:

    * ``Hello.shift.is_day_off`` — the Server's employee-wide answer;
    * a loaded plan whose weekly grid marks today as not a working day, or a
      plan with usable clock times whose shift window for today is empty.
    """
    if bool(getattr(shift, "is_day_off", False)):
        return True
    plan = select_remote_plan(plans, now_utc)
    if plan is None:
        return False
    # A weekly grid is the strongest per-project answer. A day explicitly
    # marked off (or a status of weekend/off) is a day off even when the plan
    # still carries clock times.
    status = plan_today_status(plan, now_utc)
    if status in {"off", "weekend", "dayoff", "day_off", "holiday"}:
        return True
    start, end = plan_shift_window(plan, now_utc)
    # No window from a *loaded, usable* plan is a day off. Distinguish it from
    # a plan whose clock times or time zone could not be read at all.
    zone = _zone(getattr(plan, "time_zone_id", None))
    clock_in = _parse_clock(getattr(plan, "clock_in", None))
    if zone is None or clock_in is None:
        return False
    return start is None or end is None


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


# ---------------------------------------------------------------------------
# The remote work day, taken from the employee's own attendance plan
# ---------------------------------------------------------------------------
#
# ``Hello.shift`` is one shift for the whole employee. On an account that holds
# both an on-site project and a remote one the Server answers with whichever
# project it picked — in the 2026-12-03 field report, the on-site project's
# 09:30-17:30 while the remote plan runs 14:00-17:00. A remote-only Desktop
# that shows "you are inside your shift, clock in" at 13:40 is therefore
# nagging about a work day that is not the employee's.
#
# ``GET api/projects/attendance-plans/me`` answers per project, in the plan's
# own time zone. These helpers turn that into the same ``(start_utc, end_utc)``
# pair the caller already uses, so nothing downstream changes shape.

_WEEKDAY_INDEX = {
    "monday": 1,
    "tuesday": 2,
    "wednesday": 3,
    "thursday": 4,
    "friday": 5,
    "saturday": 6,
    "sunday": 0,
}


#: Unusable zone ids already logged, so each distinct bad value is reported
#: once instead of on every eligibility tick. A single slot lost every id after
#: the first, leaving a second broken project (e.g. another Windows zone name)
#: stopping capture with no cause in the log.
_logged_bad_zones: set[str] = set()


def _zone(time_zone_id: object):
    """Return a tzinfo for a Server time-zone id, or ``None`` when unusable.

    The Server passes the project's stored zone text through unchanged, so a
    Windows id (``"Egypt Standard Time"``) reaches us verbatim. ``zoneinfo``
    only understands IANA ids, and an unusable zone makes every shift window
    uncomputable — which stops capture. That used to happen silently, so the
    employee saw "not recording" with no cause anywhere; the value is logged
    once per distinct id instead.
    """
    name = str(time_zone_id or "").strip()
    if not name:
        return None
    try:
        from zoneinfo import ZoneInfo

        return ZoneInfo(name)
    except Exception:
        if name not in _logged_bad_zones:
            _logged_bad_zones.add(name)
            logger.warning(
                "Server sent an unusable time zone %r (expected an IANA id such as "
                "'Africa/Cairo'). Shift windows cannot be evaluated, so capture "
                "stays off until the project's zone is corrected.",
                name,
            )
        return None


def plan_time_zone(plan: object | None):
    """The plan's ``tzinfo``, or ``None`` when it is missing or unusable.

    Public so the overtime rules can print a working window in the project's
    own zone instead of the machine's — the two differ for a remote employee
    working across zones, and a window quoted in the wrong zone would send them
    to file an overtime request for hours they are not working.
    """
    return _zone(getattr(plan, "time_zone_id", None))


def _parse_clock(value: object):
    """Parse a Server "HH:MM:SS" wall-clock string into a ``time``."""
    text = str(value or "").strip()
    if not text:
        return None
    parts = text.split(":")
    if len(parts) < 2:
        return None
    try:
        hour = int(parts[0])
        minute = int(parts[1])
        second = int(parts[2]) if len(parts) > 2 else 0
    except (TypeError, ValueError):
        return None
    if not (0 <= hour <= 23 and 0 <= minute <= 59 and 0 <= second <= 59):
        return None
    return time(hour=hour, minute=minute, second=second)


def plan_shift_window(
    plan: object | None, now_utc: datetime
) -> tuple[datetime | None, datetime | None]:
    """The ``(startUtc, endUtc)`` of the work day that **starts** on ``now``'s date.

    ``(None, None)`` means "no work day": a day off, a plan without usable
    clock times, or an unusable time zone. The caller treats that exactly like
    an inactive shift, so an off day never raises the missing clock-in banner.

    A plan that ends before it starts is a night shift: the window runs into the
    next local day instead of collapsing to zero length. For that reason this
    function answers "when does the shift *beginning today* run", which is not
    the same question as "is the employee inside a shift right now" — use
    :func:`plan_active_window` for that.
    """
    now = as_utc(now_utc)
    if plan is None or now is None:
        return None, None

    tz = _zone(getattr(plan, "time_zone_id", None))
    local_now = now.astimezone(tz) if tz is not None else now
    local_tz = tz if tz is not None else timezone.utc

    entry = None
    # Server dayIndex is Sunday=0..Saturday=6; Python weekday() is Monday=0.
    server_day_index = (local_now.weekday() + 1) % 7
    for day in getattr(plan, "week", ()) or ():
        if getattr(day, "day_index", None) == server_day_index:
            entry = day
            break

    if entry is None:
        # No weekly grid: fall back to the plan's own clock times, and to the
        # named working days when the plan lists them.
        working_days = {
            str(day).strip().casefold() for day in (getattr(plan, "working_days", ()) or ())
        }
        if working_days:
            today_name = local_now.strftime("%A").casefold()
            if today_name not in working_days:
                return None, None
        start_clock = _parse_clock(getattr(plan, "clock_in", None))
        end_clock = _parse_clock(getattr(plan, "clock_out", None))
    else:
        if not getattr(entry, "is_working_day", False):
            return None, None
        start_clock = _parse_clock(getattr(entry, "clock_in", None)) or _parse_clock(
            getattr(plan, "clock_in", None)
        )
        end_clock = _parse_clock(getattr(entry, "clock_out", None)) or _parse_clock(
            getattr(plan, "clock_out", None)
        )

    if start_clock is None or end_clock is None:
        return None, None

    start_local = datetime.combine(local_now.date(), start_clock, tzinfo=local_tz)
    end_local = datetime.combine(local_now.date(), end_clock, tzinfo=local_tz)
    if end_local <= start_local:
        end_local += timedelta(days=1)
    return start_local.astimezone(timezone.utc), end_local.astimezone(timezone.utc)


def plan_active_window(
    plan: object | None, now_utc: datetime
) -> tuple[datetime | None, datetime | None]:
    """The window of ``plan`` that **contains** ``now``, or ``(None, None)``.

    A shift that crosses midnight is stored on the day it *starts*. The
    employee's own plan is ``21:30 - 17:00`` (``Africa/Cairo``, 2026-12-07), so
    at 16:47 they are inside the window that began **yesterday** at 21:30 and
    ends today at 17:00. :func:`plan_shift_window` answers "when does today's
    shift run" and therefore returns tonight's 21:30 - tomorrow 17:00, which
    contains 16:47 only by accident — it does not. Reading that one window is
    what left the employee without a missing clock-in banner for the whole
    morning and afternoon of a shift they were in the middle of.

    Yesterday's window is checked only after today's, and only when it still
    reaches ``now``; a normal 09:00-17:00 shift ends before midnight, so it can
    never match from yesterday's anchor.
    """
    now = as_utc(now_utc)
    if plan is None or now is None:
        return None, None
    for anchor in (now, now - timedelta(days=1)):
        start, end = plan_shift_window(plan, anchor)
        if start is None or end is None:
            continue
        if start <= now < end:
            return start, end
    return None, None


def select_remote_plan(plans: Iterable[object] | None, now_utc: datetime) -> object | None:
    """Pick the plan the Desktop should follow: a remote one.

    A plan whose window covers ``now`` wins, so two remote projects never fight
    over the banner — including a night shift whose window began yesterday.
    With none covering now the first remote plan is returned, which keeps the
    window computation deterministic (and yields "no work day" when today is a
    day off).

    A ``flexible`` plan whose place is remote counts as remote (INT-006): its
    work day is the employee's remote work day, and falling back to the
    employee-wide ``Hello.shift`` would quote another project's hours.
    """
    now = as_utc(now_utc)
    remote = [
        plan
        for plan in (plans or ())
        if _normalized_token(getattr(plan, "work_type", None)) == "remote"
        or (
            now is not None
            and _normalized_token(getattr(plan, "work_type", None)) == "flexible"
            and plan_remote_verdict(plan, now) is True
        )
    ]
    if not remote:
        return None
    now = as_utc(now_utc)
    if now is not None:
        for plan in remote:
            start, end = plan_active_window(plan, now)
            if start is not None and end is not None:
                return plan
    return remote[0]


def resolve_shift_window(
    shift: object | None,
    plans: Iterable[object] | None,
    now_utc: datetime,
) -> tuple[datetime | None, datetime | None]:
    """The work-day window the Desktop follows.

    It comes from the employee's **own attendance plan**, never from
    ``Hello.shift`` alone: that field is one shift for the whole employee, so on
    an account that also holds an on-site project it answers with that
    project's hours — the 2026-12-03 field report saw 09:30-17:30 while the
    employee's plan runs 14:00-17:00, which made the Desktop ask for a clock-in
    before the work day had begun.

    The plan's window **containing now** wins, so a night shift that began
    yesterday still counts this morning (see :func:`plan_active_window`). When
    no window contains now the plan's upcoming window is returned anyway, so the
    caller still evaluates to "no shift right now" rather than to "no shift
    today".

    The Server shift stays the fallback when no usable plan is known, so a
    failed or older plans endpoint never silences the reminder entirely.
    """
    plan = select_remote_plan(plans, now_utc)
    if plan is not None:
        start, end = plan_active_window(plan, now_utc)
        if start is not None and end is not None:
            return start, end
        return plan_shift_window(plan, now_utc)
    return shift_window(shift)


def session_project_remote_verdict(
    project_id: object,
    plans: Iterable[object] | None,
    now_utc: datetime | None = None,
) -> bool | None:
    """Is the open session's project worked remotely?

    ``True``/``False`` when the employee's plans name that project, ``None``
    when they do not — an unknown project is not an answer.

    **This is no longer a recording rule** (2026-12-09, INT-006). It used to be:
    remote-only mode dropped ``remote_session_active`` when the verdict was
    ``False``, which refused the very session the Server had just authorized
    with ``trackerAllowed: true``. Recording now follows the Server's flag
    alone, and this helper is kept for callers that need to *describe* a
    session's project (the plan's own work type and today's weekly grid), never
    to allow or refuse capture.

    A plan is not simply "``workType == remote``" (INT-006). Two legitimate
    remote plans used to be refused:

    * a **flexible** plan answers ``workType: "flexible"`` and keeps the place
      in ``flexibleWorkType`` — the employee works remotely there;
    * a fixed **on-site** plan can still have a remote day, which the Server
      writes as today's ``week[].status``.

    Both are read here, case-insensitively, and an unrecognised status stays
    ``None``: only a day the Server positively marks as on site answers
    ``False``.
    """
    wanted = str(project_id or "").strip()
    if not wanted:
        return None
    now = as_utc(now_utc) if now_utc is not None else datetime.now(timezone.utc)
    for plan in plans or ():
        if str(getattr(plan, "project_id", "") or "").strip() != wanted:
            continue
        return plan_remote_verdict(plan, now)
    return None


#: ``week[].status`` values that mean "worked away from the site today". Compared
#: after normalisation (case folded, separators dropped), so ``workFromHome``,
#: ``Work From Home`` and ``work_from_home`` are the same day.
_REMOTE_DAY_STATUSES = frozenset(
    {"remote", "remotework", "workfromhome", "wfh", "home", "homeoffice"}
)

#: ``week[].status`` values that mean "worked at the site today".
_ON_SITE_DAY_STATUSES = frozenset({"onsite", "site", "office", "officeday", "atoffice"})


def _normalized_token(value: object) -> str:
    """Case-fold a Server token and drop separators for stable comparison."""
    text = str(value or "").strip().casefold()
    return "".join(char for char in text if char.isalnum())


def plan_today_status(plan: object | None, now_utc: datetime) -> str | None:
    """Today's normalised ``week[].status`` for ``plan``, or ``None``.

    The plan's own zone decides which calendar day "today" is, exactly like
    :func:`plan_shift_window`; the entry is matched on ``dayIndex`` first
    (Server: Sunday=0) and on the day name second, so a payload with either
    field works.
    """
    now = as_utc(now_utc)
    if plan is None or now is None:
        return None
    tz = _zone(getattr(plan, "time_zone_id", None))
    local_now = now.astimezone(tz) if tz is not None else now
    server_day_index = (local_now.weekday() + 1) % 7
    today_name = local_now.strftime("%A").casefold()
    for day in getattr(plan, "week", ()) or ():
        index = getattr(day, "day_index", None)
        name = str(getattr(day, "day", "") or "").strip().casefold()
        if index == server_day_index or (index is None and name == today_name):
            return _normalized_token(getattr(day, "status", None)) or None
    return None


def plan_remote_verdict(plan: object | None, now_utc: datetime) -> bool | None:
    """Does ``plan`` mean "remote" today? ``None`` when the plan cannot say.

    Order matters: an explicit remote work type wins, then a flexible plan's
    declared place, then today's weekly grid. Anything unrecognised is ``None``
    so an odd Server value never stops recording.
    """
    if plan is None:
        return None
    work_type = _normalized_token(getattr(plan, "work_type", None))
    if work_type == "remote":
        return True
    if work_type == "onsite":
        # A fixed on-site plan may still have a remote day: only the grid can
        # say, and a missing grid leaves the answer unknown rather than on site.
        status = plan_today_status(plan, now_utc)
        if status in _REMOTE_DAY_STATUSES:
            return True
        if status in _ON_SITE_DAY_STATUSES:
            return False
        return None
    if work_type == "flexible":
        place = _normalized_token(getattr(plan, "flexible_work_type", None))
        if place in _REMOTE_DAY_STATUSES:
            return True
        if place in _ON_SITE_DAY_STATUSES:
            return False
        status = plan_today_status(plan, now_utc)
        if status in _REMOTE_DAY_STATUSES:
            return True
        if status in _ON_SITE_DAY_STATUSES:
            return False
        return None
    return None
