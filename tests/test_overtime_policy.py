"""The two overtime rules: nothing open, and never inside working hours.

The employee's own words for them (2026-12-07):

* "الـ overtime المفروض معرفش اعمل overtime وانا شغال بالفعل علي مشروع لازم اكون
  عامل clockout علشان اعرف اقدم طلب overtime" — no overtime while a session is
  open.
* "لو في مشروع من 1 الظهر ل 5 الساعة 3 مقدرش اعمل overtime" — at 15:00 on a
  13:00-17:00 project the employee must clock in and work, not file overtime.
"""

from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from time_tracker.core.overtime_policy import (
    CLOCKED_IN,
    WORKING_HOURS,
    evaluate_overtime_request,
    in_hours_projects,
    outside_window_projects,
    overtime_window,
    plan_for_project,
    utc_now,
    working_window,
)

#: Every day is a working day, so the tests never depend on which weekday they
#: happen to run on.
ALL_DAYS = (
    "monday",
    "tuesday",
    "wednesday",
    "thursday",
    "friday",
    "saturday",
    "sunday",
)


def _plan(
    project_id: str = "123",
    clock_in: str = "13:00",
    clock_out: str = "17:00",
    *,
    time_zone_id: str | None = "UTC",
    working_days: tuple[str, ...] = ALL_DAYS,
    name: str = "Remote Project",
) -> SimpleNamespace:
    return SimpleNamespace(
        project_id=project_id,
        project_name=name,
        time_zone_id=time_zone_id,
        work_type="remote",
        clock_in=clock_in,
        clock_out=clock_out,
        working_days=working_days,
        week=(),
    )


def _at(hour: int, minute: int = 0) -> datetime:
    return datetime(2026, 12, 7, hour, minute, tzinfo=timezone.utc)


class TestWorkingWindow:
    def test_a_moment_inside_the_shift_is_working_hours(self) -> None:
        window = working_window(_plan(), _at(15))

        assert window is not None
        assert window.start_utc == _at(13)
        assert window.end_utc == _at(17)
        assert window.label == "1:00 PM-5:00 PM"

    @pytest.mark.parametrize("hour,minute", [(12, 59), (17, 0), (18, 30), (8, 0)])
    def test_any_moment_outside_the_shift_is_overtime(self, hour: int, minute: int) -> None:
        assert working_window(_plan(), _at(hour, minute)) is None

    def test_the_start_is_inside_and_the_end_is_not(self) -> None:
        # Half-open on purpose: at 13:00 the shift has begun, at 17:00 it is
        # over and the next hour is the overtime one.
        assert working_window(_plan(), _at(13)) is not None
        assert working_window(_plan(), _at(17)) is None

    def test_a_day_off_has_no_working_hours(self) -> None:
        plan = _plan(working_days=("monday", "tuesday"))
        # 2026-12-07 is a Monday, so ask about a Wednesday.
        assert working_window(plan, datetime(2026, 12, 9, 15, tzinfo=timezone.utc)) is None

    def test_a_night_shift_keeps_its_window_after_midnight(self) -> None:
        # 22:00-06:00 is stored on the day it starts, so 02:00 belongs to
        # yesterday's window — not to "no shift, free overtime".
        plan = _plan(clock_in="22:00", clock_out="06:00")

        assert working_window(plan, _at(23)) is not None
        after_midnight = working_window(plan, datetime(2026, 12, 8, 2, tzinfo=timezone.utc))
        assert after_midnight is not None
        assert after_midnight.label == "10:00 PM-6:00 AM"
        # 06:00 is the end of the window, and 15:00 is outside it.
        assert working_window(plan, datetime(2026, 12, 8, 6, tzinfo=timezone.utc)) is None
        assert working_window(plan, _at(15)) is None

    def test_the_window_is_printed_in_the_projects_own_zone(self) -> None:
        # The plan says 13:00-17:00 in Cairo, which is 11:00-15:00 UTC. The
        # employee must read the hours they actually work (the plan's own
        # clock), not the UTC rendering of them.
        plan = _plan(time_zone_id="Africa/Cairo")

        window = working_window(plan, _at(13))

        assert window is not None
        assert window.start_utc == _at(11)
        assert window.end_utc == _at(15)
        assert window.label == "1:00 PM-5:00 PM"

    def test_an_unusable_zone_still_yields_a_window(self) -> None:
        plan = _plan(time_zone_id="Not/AZone")

        window = working_window(plan, _at(15))

        assert window is not None, "an unknown zone must not hide the working hours"

    def test_an_unknown_plan_never_invents_hours(self) -> None:
        assert working_window(None, _at(15)) is None

    def test_a_naive_now_is_refused(self) -> None:
        assert working_window(_plan(), datetime(2026, 12, 7, 15)) is None


class TestPlanForProject:
    def test_matches_the_project_id_as_text_or_number(self) -> None:
        plan = _plan("123")

        assert plan_for_project([plan], 123) is plan
        assert plan_for_project([plan], "123") is plan

    def test_an_unknown_project_answers_none(self) -> None:
        assert plan_for_project([_plan("123")], "999") is None
        assert plan_for_project([], "123") is None
        assert plan_for_project(None, "123") is None


class TestEvaluateOvertimeRequest:
    def test_an_open_session_blocks_before_anything_else(self) -> None:
        verdict = evaluate_overtime_request(
            now_utc=_at(20),
            attendance_active=True,
            clocked_in_project="Remote Project",
            plan=_plan(),
        )

        assert verdict.allowed is False
        assert verdict.reason == CLOCKED_IN
        assert verdict.clocked_in_project == "Remote Project"

    def test_working_hours_block_a_clocked_out_employee(self) -> None:
        verdict = evaluate_overtime_request(
            now_utc=_at(15), attendance_active=False, plan=_plan(), project_name="Remote Project"
        )

        assert verdict.allowed is False
        assert verdict.reason == WORKING_HOURS
        assert verdict.window is not None
        assert verdict.window.label == "1:00 PM-5:00 PM"

    def test_after_the_shift_the_request_is_allowed(self) -> None:
        verdict = evaluate_overtime_request(
            now_utc=_at(18), attendance_active=False, plan=_plan(), project_name="Remote Project"
        )

        assert verdict.allowed is True
        assert verdict.reason is None

    def test_an_unknown_plan_leaves_the_decision_to_the_server(self) -> None:
        verdict = evaluate_overtime_request(now_utc=_at(15), attendance_active=False, plan=None)

        assert verdict.allowed is True


class TestInHoursProjects:
    def _option(self, project_id: int, name: str) -> SimpleNamespace:
        return SimpleNamespace(project_id=project_id, name=name)

    def test_a_project_inside_its_hours_is_dropped_with_its_label(self) -> None:
        options = [self._option(123, "Remote Project"), self._option(456, "Evening Project")]
        plans = [
            _plan("123", "13:00", "17:00"),
            _plan("456", "20:00", "23:00", name="Evening Project"),
        ]

        allowed, blocked = in_hours_projects(plans, options, _at(15))

        assert [option.project_id for option in allowed] == [456]
        assert blocked == ["Remote Project (1:00 PM-5:00 PM)"]

    def test_a_project_without_a_plan_stays_available(self) -> None:
        allowed, blocked = in_hours_projects([], [self._option(123, "Remote Project")], _at(15))

        assert [option.project_id for option in allowed] == [123]
        assert blocked == []

    def test_every_project_can_be_blocked_at_once(self) -> None:
        options = [self._option(123, "Remote Project")]
        plans = [_plan("123", "09:00", "17:00")]

        allowed, blocked = in_hours_projects(plans, options, _at(15))

        assert allowed == []
        assert blocked == ["Remote Project (9:00 AM-5:00 PM)"]


class TestOvertimeWindow:
    """The Server's before/after-shift window, applied before the picker (F10)."""

    def test_two_hours_before_the_start_is_inside(self) -> None:
        state = overtime_window(_plan(), _at(11))

        assert state.open is True
        assert state.shift is not None
        assert state.shift.label == "1:00 PM-5:00 PM"

    def test_one_minute_earlier_than_that_is_outside(self) -> None:
        assert overtime_window(_plan(), _at(10, 59)).open is False

    def test_the_end_of_the_shift_opens_the_after_window(self) -> None:
        # Half-open like working_window: 17:00 is the first overtime minute.
        assert overtime_window(_plan(), _at(17)).open is True

    def test_two_hours_after_the_end_is_still_inside(self) -> None:
        assert overtime_window(_plan(), _at(19)).open is True

    def test_one_minute_later_than_that_is_outside(self) -> None:
        state = overtime_window(_plan(), _at(19, 1))

        assert state.open is False
        assert state.shift is not None, "the message still needs the shift it means"

    def test_the_shift_itself_is_not_an_overtime_window(self) -> None:
        assert overtime_window(_plan(), _at(15)).open is False

    def test_a_night_shift_opens_its_window_before_and_after(self) -> None:
        plan = _plan(clock_in="22:00", clock_out="06:00")

        assert overtime_window(plan, _at(20)).open is True
        assert overtime_window(plan, _at(23)).open is False
        after_midnight = datetime(2026, 12, 8, 8, 0, tzinfo=timezone.utc)
        assert overtime_window(plan, after_midnight).open is True
        assert overtime_window(plan, datetime(2026, 12, 8, 9, 0, tzinfo=timezone.utc)).open is False

    def test_an_unknown_plan_leaves_the_answer_to_the_server(self) -> None:
        assert overtime_window(None, _at(22)).open is None

    def test_a_day_off_with_no_shift_around_leaves_it_to_the_server(self) -> None:
        plan = _plan(working_days=("monday",))
        # 2026-12-09 is a Wednesday, and Tuesday is not a working day either.
        wednesday = datetime(2026, 12, 9, 12, 0, tzinfo=timezone.utc)

        assert overtime_window(plan, wednesday).open is None

    def test_a_naive_now_is_refused(self) -> None:
        assert overtime_window(_plan(), datetime(2026, 12, 7, 22)).open is None


class TestOutsideWindowProjects:
    def _option(self, project_id: int, name: str) -> SimpleNamespace:
        return SimpleNamespace(project_id=project_id, name=name)

    def test_a_project_far_from_its_shift_is_dropped_with_its_hours(self) -> None:
        # 22:00 against a 09:00-17:00 project: offered before, refused on Start.
        allowed, blocked = outside_window_projects(
            [_plan("123", "09:00", "17:00")], [self._option(123, "Remote Project")], _at(22)
        )

        assert allowed == []
        assert blocked == ["Remote Project (9:00 AM-5:00 PM)"]

    def test_a_project_inside_its_window_stays(self) -> None:
        allowed, blocked = outside_window_projects(
            [_plan("123", "09:00", "17:00")], [self._option(123, "Remote Project")], _at(18)
        )

        assert [option.project_id for option in allowed] == [123]
        assert blocked == []

    def test_a_project_inside_its_working_hours_is_left_to_the_other_rule(self) -> None:
        allowed, blocked = outside_window_projects(
            [_plan("123", "13:00", "17:00")], [self._option(123, "Remote Project")], _at(15)
        )

        assert [option.project_id for option in allowed] == [123]
        assert blocked == [], "working hours are in_hours_projects's message, not this one"

    def test_a_project_without_a_plan_stays_available(self) -> None:
        allowed, blocked = outside_window_projects([], [self._option(123, "Remote Project")], _at(22))

        assert [option.project_id for option in allowed] == [123]
        assert blocked == []


def test_utc_now_is_aware() -> None:
    now = utc_now()

    assert now.tzinfo is not None
    assert now.utcoffset() is not None
