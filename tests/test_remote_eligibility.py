"""Approved Server capture eligibility rules (contract section 3.2)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from time_tracker.core.remote_eligibility import (
    evaluate_capture_policy,
    evaluate_capture_eligibility,
    parse_utc,
    shift_window,
)

NOW = datetime(2026, 11, 9, 10, 0, tzinfo=timezone.utc)


def test_shift_window_authorizes_activity() -> None:
    result = evaluate_capture_eligibility(
        NOW,
        shift_start_utc=NOW - timedelta(hours=1),
        shift_end_utc=NOW + timedelta(hours=1),
    )
    assert result.eligible is True
    assert result.reason == "shift"
    assert result.shift_active is True
    assert result.attendance_active is False


def test_shift_outside_window_does_not_authorize() -> None:
    result = evaluate_capture_eligibility(
        NOW,
        shift_start_utc=NOW + timedelta(hours=1),
        shift_end_utc=NOW + timedelta(hours=2),
    )
    assert result.eligible is False
    assert result.reason is None


def test_active_mobile_clock_in_authorizes_without_shift() -> None:
    result = evaluate_capture_eligibility(NOW, attendance_active=True)
    assert result.eligible is True
    assert result.reason == "attendance"


def test_no_authoritative_source_means_no_tracking() -> None:
    result = evaluate_capture_eligibility(NOW)
    assert result.eligible is False
    assert result.reason is None
    assert (result.shift_active, result.attendance_active) == (False, False)


def test_naive_timestamps_are_not_interpreted() -> None:
    naive = datetime(2026, 11, 9, 10, 0)
    result = evaluate_capture_eligibility(
        NOW,
        shift_start_utc=naive - timedelta(hours=1),
        shift_end_utc=naive + timedelta(hours=1),
    )
    assert result.eligible is False


def test_shift_window_helper_rejects_day_off_and_missing_bounds() -> None:
    day_off = SimpleNamespace(
        is_day_off=True,
        start_utc="2026-11-09T08:00:00Z",
        end_utc="2026-11-09T16:00:00Z",
    )
    assert shift_window(day_off) == (None, None)

    missing = SimpleNamespace(is_day_off=False, start_utc=None, end_utc="2026-11-09T16:00:00Z")
    assert shift_window(missing) == (None, None)

    usable = SimpleNamespace(
        is_day_off=False,
        start_utc="2026-11-09T08:00:00Z",
        end_utc="2026-11-09T16:00:00Z",
    )
    start, end = shift_window(usable)
    assert start == datetime(2026, 11, 9, 8, 0, tzinfo=timezone.utc)
    assert end == datetime(2026, 11, 9, 16, 0, tzinfo=timezone.utc)


def test_parse_utc_requires_an_explicit_zone() -> None:
    assert parse_utc("2026-11-09T08:00:00Z") == datetime(2026, 11, 9, 8, 0, tzinfo=timezone.utc)
    assert parse_utc("2026-11-09T08:00:00+02:00") == datetime(2026, 11, 9, 6, 0, tzinfo=timezone.utc)
    assert parse_utc("2026-11-09T08:00:00") is None
    assert parse_utc(None) is None


def test_capture_policy_requires_tracking_and_tracker_allowed() -> None:
    policy = evaluate_capture_policy(
        NOW,
        attendance_active=True,
        tracking_enabled=False,
        tracker_allowed=True,
    )
    assert policy.eligibility.eligible is True
    assert policy.capture_allowed is False

    revoked = evaluate_capture_policy(
        NOW,
        shift_start_utc=NOW - timedelta(hours=1),
        shift_end_utc=NOW + timedelta(hours=1),
        tracking_enabled=True,
        tracker_allowed=False,
    )
    assert revoked.eligibility.eligible is True
    assert revoked.capture_allowed is False
