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
from datetime import datetime, timedelta, timezone
from typing import Iterable

from .remote_eligibility import as_utc, plan_active_window, plan_shift_window, plan_time_zone
from ..localization.clock import fmt_clock

logger = logging.getLogger(__name__)

#: An open attendance blocks a new overtime request.
CLOCKED_IN = "clocked_in"
#: The chosen project is inside its own working hours right now.
WORKING_HOURS = "working_hours"
#: Minutes before a shift starts, and after it ends, that the Server still
#: accepts an overtime request in (``Hr:Attendance:Overtime``
#: ``BeforeShiftWindowMinutes`` / ``AfterShiftWindowMinutes``). Hello does not
#: carry the value, so the Desktop reads the default the Server ships with. The
#: Server stays the authority: a project this hides is one it would have refused
#: with ``overtime.outside_window``.
OVERTIME_WINDOW_MINUTES = 120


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


@dataclass(frozen=True)
class OvertimeWindowState:
    """Whether the Server's before/after-shift window is open for a project.

    ``open`` is ``None`` when the Desktop cannot tell — no plan, or no usable
    schedule around now — and the caller must keep the project selectable so the
    Server can still answer. ``shift`` is the shift the answer is about, so a
    message can print the hours it means.
    """

    open: bool | None
    shift: WorkingWindow | None = None


def shift_windows_around(
    plan: object | None,
    now_utc: datetime,
    lang: str = "en",
) -> list[WorkingWindow]:
    """The shifts of ``plan`` that could own ``now``: today, yesterday, tomorrow.

    The Server looks at the same three days: a night shift is stored on the day
    it starts, so a shift still running after midnight belongs to yesterday's
    date and a shift about to start belongs to tomorrow's.
    """
    now = as_utc(now_utc)
    if plan is None or now is None:
        return []
    windows: list[WorkingWindow] = []
    seen: set[tuple[datetime, datetime]] = set()
    for anchor in (now, now - timedelta(days=1), now + timedelta(days=1)):
        start, end = plan_shift_window(plan, anchor)
        if start is None or end is None or (start, end) in seen:
            continue
        seen.add((start, end))
        windows.append(WorkingWindow(start, end, window_label(plan, start, end, lang)))
    windows.sort(key=lambda window: window.start_utc)
    return windows


def _minutes_from_shift(window: WorkingWindow, now: datetime) -> float:
    """How far ``now`` is from ``window``: zero inside it, else the nearest edge."""
    if window.start_utc <= now < window.end_utc:
        return 0.0
    if now < window.start_utc:
        return (window.start_utc - now).total_seconds() / 60
    return (now - window.end_utc).total_seconds() / 60


def overtime_window(
    plan: object | None,
    now_utc: datetime,
    *,
    before_minutes: int = OVERTIME_WINDOW_MINUTES,
    after_minutes: int = OVERTIME_WINDOW_MINUTES,
    lang: str = "en",
) -> OvertimeWindowState:
    """Whether an overtime request for ``plan`` falls inside the Server's window.

    The Server accepts a request from ``before_minutes`` before a shift starts
    up to its start, and from its end up to ``after_minutes`` after it — not in
    between (that is working time, see :func:`working_window`) and not further
    out. This is the same arithmetic, asked before the employee picks a project
    and writes a reason instead of after.
    """
    now = as_utc(now_utc)
    if plan is None or now is None:
        return OvertimeWindowState(open=None)
    windows = shift_windows_around(plan, now_utc, lang)
    if not windows:
        return OvertimeWindowState(open=None)
    nearest = min(windows, key=lambda window: _minutes_from_shift(window, now))
    for window in windows:
        if before_minutes > 0:
            opens_at = window.start_utc - timedelta(minutes=before_minutes)
            if opens_at <= now < window.start_utc:
                return OvertimeWindowState(open=True, shift=window)
        if after_minutes > 0:
            closes_at = window.end_utc + timedelta(minutes=after_minutes)
            if window.end_utc <= now <= closes_at:
                return OvertimeWindowState(open=True, shift=window)
    return OvertimeWindowState(open=False, shift=nearest)


def outside_window_projects(
    plans: Iterable[object] | None,
    options: Iterable[object],
    now_utc: datetime,
    *,
    before_minutes: int = OVERTIME_WINDOW_MINUTES,
    after_minutes: int = OVERTIME_WINDOW_MINUTES,
    lang: str = "en",
) -> tuple[list[object], list[str]]:
    """Split clock-in options into ``(selectable, outside_window_labels)``.

    The Server's second answer, applied before the picker (bug F10, E2E
    2026-12-11): a project whose shift is further away than the before/after
    window was offered, the employee wrote a reason, and Start then said
    ``overtime.outside_window``. At night a 09:00-17:00 project is such a case.

    Run it after :func:`in_hours_projects`: a project inside its working hours
    now is that rule's business, and this one leaves it alone so the two
    messages never contradict each other. A project whose plan is unknown stays
    selectable — the Server remains the authority.
    """
    allowed: list[object] = []
    blocked: list[str] = []
    for option in options:
        plan = plan_for_project(plans, getattr(option, "project_id", None))
        if working_window(plan, now_utc, lang) is not None:
            allowed.append(option)
            continue
        state = overtime_window(
            plan,
            now_utc,
            before_minutes=before_minutes,
            after_minutes=after_minutes,
            lang=lang,
        )
        if state.open is not False:
            allowed.append(option)
            continue
        name = str(getattr(option, "name", "") or "").strip() or str(
            getattr(option, "project_id", "")
        )
        label = state.shift.label if state.shift is not None else ""
        blocked.append(f"{name} ({label})" if label else name)
    return allowed, blocked


def utc_now() -> datetime:
    """The single clock read the callers use, so tests can patch one name."""
    return datetime.now(timezone.utc)
