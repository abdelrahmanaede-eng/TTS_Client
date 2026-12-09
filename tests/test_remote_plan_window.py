"""The remote work day comes from the remote project's attendance plan.

``Hello.shift`` is one shift for the whole employee. On the 2026-12-03 field
account the Server answered with the **on-site** project's 09:30-17:30 while
the remote plan ("Abdo") runs 14:00-17:00, so a remote-only Desktop raised the
missing clock-in banner at 13:40 — an hour and a half before the remote work
day began — and stayed quiet after 17:00 only by luck of the office shift.

These tests pin the conversion: local wall-clock plan times in the plan's own
zone, the weekly grid (with Friday/Saturday off), and picking the remote plan
out of a list that also holds an on-site one.
"""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

from time_tracker.core.remote_eligibility import (
    plan_active_window,
    plan_shift_window,
    resolve_shift_window,
    select_remote_plan,
)
from time_tracker.system.tts_api import (
    TrackerAttendancePlan,
    TrackerPlanDay,
    parse_attendance_plans,
)

DAYS = [
    "sunday",
    "monday",
    "tuesday",
    "wednesday",
    "thursday",
    "friday",
    "saturday",
]


def _week(
    clock_in: str,
    clock_out: str,
    off: tuple[int, ...] = (5, 6),
    status: str = "remote",
) -> tuple[TrackerPlanDay, ...]:
    return tuple(
        TrackerPlanDay(
            day=name,
            day_index=index,
            status=status,
            is_working_day=index not in off,
            clock_in=clock_in,
            clock_out=clock_out,
        )
        for index, name in enumerate(DAYS)
    )


def _plan(**overrides: object) -> TrackerAttendancePlan:
    values: dict[str, object] = {
        "project_id": "15",
        "project_name": "ai model",
        "time_zone_id": "Africa/Cairo",
        "work_type": "remote",
        "tracker_allowed": True,
        "plan_name": "Abdo",
        "plan_type": "fixed",
        "clock_in": "14:00:00",
        "clock_out": "17:00:00",
        "working_days": tuple(DAYS[:5]),
        "week": _week("14:00:00", "17:00:00"),
    }
    values.update(overrides)
    return TrackerAttendancePlan(**values)  # type: ignore[arg-type]


def _utc(hour: int, minute: int = 0, day: int = 3) -> datetime:
    """A UTC instant on 2026-12-03 (a Thursday) — Cairo is UTC+2."""
    return datetime(2026, 12, day, hour, minute, tzinfo=timezone.utc)


# --- the window -----------------------------------------------------------


def test_before_the_remote_shift_there_is_no_window_covering_now() -> None:
    """13:43 Cairo: the office shift is running, the remote one is not."""
    plan = _plan()

    start, end = plan_shift_window(plan, _utc(11, 43))

    assert start is not None and end is not None
    assert start == datetime(2026, 12, 3, 12, 0, tzinfo=timezone.utc)
    assert end == datetime(2026, 12, 3, 15, 0, tzinfo=timezone.utc)
    assert not (start <= _utc(11, 43) < end)


def test_inside_the_remote_shift_the_window_covers_now() -> None:
    start, end = plan_shift_window(_plan(), _utc(12, 30))

    assert start is not None and end is not None
    assert start <= _utc(12, 30) < end


def test_after_the_remote_shift_the_window_does_not_cover_now() -> None:
    start, end = plan_shift_window(_plan(), _utc(15, 0))

    assert start is not None and end is not None
    assert not (start <= _utc(15, 0) < end)


def test_a_day_off_has_no_window_at_all() -> None:
    """Friday 2026-12-04 is a weekend day on this plan."""
    assert plan_shift_window(_plan(), _utc(12, 30, day=4)) == (None, None)


def test_a_plan_without_a_weekly_grid_falls_back_to_its_own_days() -> None:
    plan = _plan(week=(), working_days=("sunday", "monday", "tuesday", "wednesday", "thursday"))

    start, end = plan_shift_window(plan, _utc(12, 30))

    assert start is not None and end is not None
    assert start.hour == 12  # 14:00 Cairo
    # Friday is not in working_days.
    assert plan_shift_window(plan, _utc(12, 30, day=4)) == (None, None)


def test_a_night_shift_window_runs_into_the_next_day() -> None:
    plan = _plan(clock_in="22:00:00", clock_out="06:00:00", week=_week("22:00:00", "06:00:00"))

    start, end = plan_shift_window(plan, _utc(21, 0))

    assert start is not None and end is not None
    assert end > start
    assert (end - start).total_seconds() == 8 * 3600


def test_an_unusable_time_zone_does_not_raise() -> None:
    plan = _plan(time_zone_id="Not/AZone")

    start, end = plan_shift_window(plan, _utc(12, 30))

    # Falls back to UTC, which still yields a window rather than an exception.
    assert start is not None and end is not None


def test_a_plan_without_clock_times_has_no_window() -> None:
    plan = _plan(clock_in=None, clock_out=None, week=())

    assert plan_shift_window(plan, _utc(12, 30)) == (None, None)


# --- the window that contains now (night shifts) --------------------------
#
# Field report 2026-12-07: the employee's own plan is 21:30-17:00 in Cairo, and
# at 16:47 the Desktop raised no missing clock-in banner. plan_shift_window
# anchors the start to *today*, so it answered "tonight 21:30 - tomorrow 17:00",
# which does not contain 16:47 — while the shift they were in the middle of had
# begun the night before.


def _night_plan() -> TrackerAttendancePlan:
    return _plan(
        clock_in="21:30:00",
        clock_out="17:00:00",
        week=_week("21:30:00", "17:00:00"),
    )


def test_the_shift_that_started_yesterday_covers_this_afternoon() -> None:
    """16:47 Cairo on Monday: inside Sunday 21:30 - Monday 17:00."""
    now = _utc(14, 47, day=7)

    start, end = plan_active_window(_night_plan(), now)

    assert start == datetime(2026, 12, 6, 19, 30, tzinfo=timezone.utc)  # Sun 21:30 Cairo
    assert end == datetime(2026, 12, 7, 15, 0, tzinfo=timezone.utc)  # Mon 17:00 Cairo
    assert start <= now < end


def test_the_gap_between_two_night_shifts_has_no_window() -> None:
    """18:00 Cairo: the shift ended at 17:00 and tonight's starts at 21:30."""
    assert plan_active_window(_night_plan(), _utc(16, 0, day=7)) == (None, None)


def test_a_day_off_still_ends_the_shift_that_started_yesterday() -> None:
    """Friday is a weekend day, but Thursday's 21:30 shift runs into it."""
    friday_morning = _utc(8, 0, day=4)

    start, end = plan_active_window(_night_plan(), friday_morning)

    assert start is not None and end is not None
    assert start <= friday_morning < end


def test_a_normal_day_shift_is_never_matched_from_yesterday() -> None:
    """09:00-17:00 ends before midnight, so yesterday's window is long gone."""
    plan = _plan(clock_in="09:00:00", clock_out="17:00:00", week=_week("09:00:00", "17:00:00"))

    assert plan_active_window(plan, _utc(20, 0, day=7)) == (None, None)
    assert plan_active_window(plan, _utc(8, 0, day=7)) != (None, None)


def test_resolve_shift_window_returns_the_window_that_started_yesterday() -> None:
    """The banner reads this, so the night shift must reach it too."""
    now = _utc(14, 47, day=7)

    start, end = resolve_shift_window(None, [_night_plan()], now, remote_only=True)

    assert start is not None and end is not None
    assert start <= now < end


# --- choosing the plan ----------------------------------------------------


def test_the_remote_plan_wins_over_the_on_site_one() -> None:
    onsite = _plan(
        project_id="13",
        project_name="AI TEAM",
        work_type="on_site",
        clock_in="09:30:00",
        clock_out="17:30:00",
        week=_week("09:30:00", "17:30:00", off=(), status="onsite"),
    )

    chosen = select_remote_plan([onsite, _plan()], _utc(12, 30))

    assert chosen is not None
    assert chosen.project_id == "15"


def test_the_plan_covering_now_wins_between_two_remote_ones() -> None:
    morning = _plan(project_id="20", clock_in="09:00:00", clock_out="12:00:00",
                    week=_week("09:00:00", "12:00:00"))
    afternoon = _plan(project_id="15", clock_in="14:00:00", clock_out="17:00:00")

    chosen = select_remote_plan([morning, afternoon], _utc(12, 30))

    assert chosen is not None and chosen.project_id == "15"


def test_no_remote_plan_returns_none() -> None:
    onsite = _plan(work_type="on_site", week=_week("14:00:00", "17:00:00", status="onsite"))

    assert select_remote_plan([onsite], _utc(12, 30)) is None
    assert select_remote_plan([], _utc(12, 30)) is None
    assert select_remote_plan(None, _utc(12, 30)) is None


# --- parsing the live payload ---------------------------------------------


def test_parse_attendance_plans_reads_the_data_envelope() -> None:
    payload = {
        "data": [
            {
                "projectId": 15,
                "projectName": "ai model",
                "timeZoneId": "Africa/Cairo",
                "workType": "remote",
                "trackerAllowed": True,
                "planName": "Abdo",
                "planType": "fixed",
                "clockIn": "14:00:00",
                "clockOut": "17:00:00",
                "workingDays": ["sunday", "monday", "tuesday", "wednesday", "thursday"],
                "week": [
                    {"day": "thursday", "dayIndex": 4, "status": "remote",
                     "isWorkingDay": True, "clockIn": "14:00:00", "clockOut": "17:00:00"},
                ],
            },
            {"projectName": "no id, skipped"},
        ],
        "totalCount": 2,
    }

    (plan,) = parse_attendance_plans(payload)

    assert plan.project_id == "15"
    assert plan.is_remote is True
    assert plan.tracker_allowed is True
    assert plan.clock_in == "14:00:00"
    assert plan.week[0].is_working_day is True
    assert plan.week[0].day_index == 4


def test_parse_attendance_plans_accepts_a_bare_list() -> None:
    plans = parse_attendance_plans([{"projectId": 13, "workType": "on_site"}])

    assert [plan.project_id for plan in plans] == ["13"]
    assert plans[0].is_remote is False


def test_parse_attendance_plans_rejects_a_non_list() -> None:
    from time_tracker.system.tts_api import TrackerApiError

    with pytest.raises(TrackerApiError):
        parse_attendance_plans({"totalCount": 0})


# --- the policy the tray follows ------------------------------------------


class _Shift:
    """A ``TrackerShift`` stand-in with the Server's single employee shift."""

    is_day_off = False
    start_utc = "2026-12-03T07:30:00Z"
    end_utc = "2026-12-03T15:30:00Z"


def test_remote_only_uses_the_plan_and_ignores_the_office_shift() -> None:
    from time_tracker.core.remote_eligibility import resolve_shift_window

    start, end = resolve_shift_window(
        _Shift(), [_plan()], _utc(11, 43), remote_only=True
    )

    assert start == datetime(2026, 12, 3, 12, 0, tzinfo=timezone.utc)
    assert end == datetime(2026, 12, 3, 15, 0, tzinfo=timezone.utc)
    # 13:43 Cairo is inside the office shift but outside the remote one.
    assert not (start <= _utc(11, 43) < end)


def test_remote_only_without_a_remote_plan_falls_back_to_the_server_shift() -> None:
    from time_tracker.core.remote_eligibility import resolve_shift_window

    start, end = resolve_shift_window(_Shift(), [], _utc(11, 43), remote_only=True)

    assert start == datetime(2026, 12, 3, 7, 30, tzinfo=timezone.utc)
    assert end == datetime(2026, 12, 3, 15, 30, tzinfo=timezone.utc)


def test_with_remote_only_off_the_server_shift_is_kept() -> None:
    from time_tracker.core.remote_eligibility import resolve_shift_window

    start, end = resolve_shift_window(
        _Shift(), [_plan()], _utc(11, 43), remote_only=False
    )

    assert start == datetime(2026, 12, 3, 7, 30, tzinfo=timezone.utc)


# --- the session's project ------------------------------------------------


def test_a_session_on_a_remote_project_may_record() -> None:
    from time_tracker.core.remote_eligibility import session_project_remote_verdict

    assert session_project_remote_verdict("15", [_plan(project_id="15")]) is True


def test_a_session_on_an_on_site_project_must_not_record() -> None:
    from time_tracker.core.remote_eligibility import session_project_remote_verdict

    onsite = _plan(
        project_id="13",
        work_type="on_site",
        week=_week("14:00:00", "17:00:00", status="onsite"),
    )

    assert (
        session_project_remote_verdict("13", [onsite, _plan()], _utc(12, 30)) is False
    )


def test_a_flexible_plan_worked_remotely_may_record() -> None:
    """INT-006: ``workType: flexible`` with ``flexibleWorkType: remote``."""
    from time_tracker.core.remote_eligibility import session_project_remote_verdict

    flexible = _plan(
        project_id="15",
        work_type="flexible",
        flexible_work_type="remote",
        week=_week("14:00:00", "17:00:00", status="flexible"),
    )

    assert session_project_remote_verdict("15", [flexible], _utc(12, 30)) is True


def test_a_remote_day_on_a_fixed_on_site_plan_may_record() -> None:
    """INT-006: a hybrid Tuesday is written as ``week[].status = remote``."""
    from time_tracker.core.remote_eligibility import session_project_remote_verdict

    hybrid = _plan(
        project_id="13",
        work_type="on_site",
        week=_week("09:30:00", "17:30:00", status="remote"),
    )

    assert session_project_remote_verdict("13", [hybrid], _utc(12, 30)) is True


def test_an_on_site_day_on_a_fixed_plan_still_must_not_record() -> None:
    from time_tracker.core.remote_eligibility import session_project_remote_verdict

    hybrid = _plan(
        project_id="13",
        work_type="on_site",
        week=_week("09:30:00", "17:30:00", status="OnSite"),
    )

    assert session_project_remote_verdict("13", [hybrid], _utc(12, 30)) is False


def test_a_flexible_plan_worked_on_site_must_not_record() -> None:
    from time_tracker.core.remote_eligibility import session_project_remote_verdict

    flexible = _plan(
        project_id="13",
        work_type="flexible",
        flexible_work_type="on_site",
        week=_week("09:30:00", "17:30:00", status="OnSite"),
    )

    assert session_project_remote_verdict("13", [flexible], _utc(12, 30)) is False


def test_an_unreadable_weekly_status_keeps_recording() -> None:
    """An unknown status is not proof of an on-site day."""
    from time_tracker.core.remote_eligibility import session_project_remote_verdict

    odd = _plan(
        project_id="13",
        work_type="on_site",
        week=_week("09:30:00", "17:30:00", status="SomethingNew"),
    )

    assert session_project_remote_verdict("13", [odd], _utc(12, 30)) is None


def test_an_unknown_project_keeps_recording() -> None:
    """No plan for that project: fail open, never guess "on site"."""
    from time_tracker.core.remote_eligibility import session_project_remote_verdict

    assert session_project_remote_verdict("99", [_plan()]) is None
    assert session_project_remote_verdict("15", []) is None
    assert session_project_remote_verdict(None, [_plan()]) is None
