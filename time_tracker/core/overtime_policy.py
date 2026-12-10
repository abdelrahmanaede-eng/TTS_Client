"""When the Desktop may file an overtime request.

Two rules, and both are about **when**, not about which project:

1. **Nothing open.** An overtime request starts a *new* attendance, so an open
   session — on site, mission, remote or another overtime — must be closed
   first. The Server answers such a request with ``overtime.conflicting_
   attendance``, but the employee should be told before they pick a project and
   write a reason, not after.
2. **Not during working hours.** Overtime is the work done *outside* a
   project's schedule. A project that runs 13:00-17:00 already owns 15:00: the
   employee is supposed to clock in and work, not to file overtime for an hour
   the project is paying for anyway. Filing it would either be rejected
   (``overtime.outside_window``, the Server's before/after-shift window) or —
   worse — be approved and pay twice for the same hour.

The working hours come from the employee's **own attendance plan** on that
project (``GET api/projects/attendance-plans/me``), which is the per-project
answer the Server already sends for the remote work day: ``Hello.shift`` is a
single employee-wide shift and can describe a different project entirely
(see :func:`~time_tracker.core.remote_eligibility.resolve_shift_window`).

This module is pure: it reads no local activity, no configuration and no clock
of its own — ``now`` is always passed in — so the rules can be tested without a
Server, and a caller cannot accidentally evaluate a different moment than the
one it reports to the employee.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Iterable

from .remote_eligibility import as_utc, plan_active_window, plan_time_zone
from ..localization.clock import fmt_clock

logger = logging.getLogger(__name__)

#: An open attendance blocks a new overtime request.
CLOCKED_IN = "clocked_in"
#: The chosen project is inside its own working hours right now.
WORKING_HOURS = "working_hours"


@dataclass(frozen=True)
class WorkingWindow:
    """Today's working window of one project, in UTC and as printed."""

    start_utc: datetime
    end_utc: datetime
    label: str


@dataclass(frozen=True)
class OvertimeVerdict:
    """Whether an overtime request may be filed now, and why not."""

    allowed: bool
    reason: str | None = None
    project_name: str | None = None
    clocked_in_project: str | None = None
    window: WorkingWindow | None = None


def plan_for_project(plans: Iterable[object] | None, project_id: object) -> object | None:
    """The employee's attendance plan on one project, or ``None`` if unknown.

    ``None`` is a real answer, not a failure: an employee may hold a project
    the plans endpoint does not describe. Callers must treat it as "hours
    unknown" and let the Server decide, never as "no hours, so always free".
    """
    wanted = str(project_id or "").strip()
    if not wanted:
        return None
    for plan in plans or ():
        if str(getattr(plan, "project_id", "") or "").strip() == wanted:
            return plan
    return None


def window_label(
    plan: object | None,
    start_utc: datetime,
    end_utc: datetime,
    lang: str = "en",
) -> str:
    """``"1:00 PM-5:00 PM"`` in the project's own zone (the machine's if unknown)."""
    tz = plan_time_zone(plan)

    def clock(value: datetime) -> str:
        local = value.astimezone(tz) if tz is not None else value.astimezone()
        return fmt_clock(local, lang)

    return f"{clock(start_utc)}-{clock(end_utc)}"


def working_window(
    plan: object | None,
    now_utc: datetime,
    lang: str = "en",
) -> WorkingWindow | None:
    """The project's window **when ``now`` is inside it**, else ``None``.

    ``None`` means "not working hours now" and covers every reason the window
    cannot or must not block: no plan, a day off, unusable clock times, an
    unusable time zone, or simply a moment before or after the shift. Overtime
    is legitimate in all of those, so the caller must not invent a window.

    The window comes from :func:`plan_active_window`, which also checks the
    window that began yesterday: a night shift (21:30-17:00) is stored on the
    day it starts, so at 02:00 — and at 16:00 — the employee is inside a window
    that began yesterday. Reading only today's would call those hours overtime
    and let a request be filed for hours the project already pays for.
    """
    start, end = plan_active_window(plan, now_utc)
    if start is None or end is None:
        return None
    return WorkingWindow(start, end, window_label(plan, start, end, lang))


def evaluate_overtime_request(
    *,
    now_utc: datetime,
    attendance_active: bool = False,
    clocked_in_project: str | None = None,
    plan: object | None = None,
    project_name: str | None = None,
    lang: str = "en",
) -> OvertimeVerdict:
    """Decide whether an overtime request may be filed for ``project_name``.

    The open session is checked first: it is the obstacle the employee can
    always act on (clock out), and reporting "working hours" to somebody who is
    clocked in on the very project would describe the wrong problem.
    """
    if attendance_active:
        return OvertimeVerdict(
            allowed=False,
            reason=CLOCKED_IN,
            project_name=project_name,
            clocked_in_project=clocked_in_project,
        )
    window = working_window(plan, now_utc, lang)
    if window is not None:
        return OvertimeVerdict(
            allowed=False,
            reason=WORKING_HOURS,
            project_name=project_name,
            window=window,
        )
    return OvertimeVerdict(allowed=True, project_name=project_name)


def in_hours_projects(
    plans: Iterable[object] | None,
    options: Iterable[object],
    now_utc: datetime,
    lang: str = "en",
) -> tuple[list[object], list[str]]:
    """Split clock-in options into ``(allowed_now, in_working_hours_labels)``.

    The labels are ready for the message: ``"Remote Project (1:00 PM-5:00 PM)"``.
    An option whose plan is unknown stays allowed — the Server remains the
    authority for a project the Desktop has no schedule for.
    """
    allowed: list[object] = []
    blocked: list[str] = []
    for option in options:
        plan = plan_for_project(plans, getattr(option, "project_id", None))
        window = working_window(plan, now_utc, lang)
        if window is None:
            allowed.append(option)
            continue
        name = str(getattr(option, "name", "") or "").strip() or str(
            getattr(option, "project_id", "")
        )
        blocked.append(f"{name} ({window.label})")
    return allowed, blocked


def utc_now() -> datetime:
    """The single clock read the callers use, so tests can patch one name."""
    return datetime.now(timezone.utc)
