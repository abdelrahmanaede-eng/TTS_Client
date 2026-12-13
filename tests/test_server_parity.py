"""Worked-time parity with the TTS Server.

The tray's "Today total" and the authoritative dashboard must agree. The Server
computes a day from the raw events with ``TrackerActivityCalculator``:

* every event credits ``min(grace, gap to the next event)``;
* the last event credits ``min(grace, now - ts)`` — never time in the future;
* every span is clipped to the attendance session window (clock-in → clock-out,
  or clock-in → now for an open session).

The client used to credit a full grace period for the newest event (so the live
total ran up to three minutes ahead of the clock and the timeline drew a block
ending in the future) and to clip only to the day, not to the attendance
session. These tests pin the corrected rules.
"""

from __future__ import annotations

import tempfile
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pytest

from time_tracker.core.calculator import (
    calculate_app_usage,
    calculate_day_metrics,
    calculate_event_contributions,
    events_to_active_intervals,
    get_day_boundaries,
)
from time_tracker.core.config import Config
from time_tracker.core.database import Database
from time_tracker.core.retention import day_attendance_windows, get_day_metrics

GRACE = 180


def _ts(day: date, hour: int, minute: int = 0, second: int = 0) -> int:
    return int(datetime(day.year, day.month, day.day, hour, minute, second).timestamp())


# ---------------------------------------------------------------------------
# Live tail is bounded by "now"
# ---------------------------------------------------------------------------

def test_live_tail_is_capped_at_now() -> None:
    """An event that just happened credits nothing yet — no future time."""
    now = 1_700_000_000
    contributions = calculate_event_contributions(
        [now - 10, now], grace_seconds=GRACE, is_live=True, now_ts=now
    )
    assert contributions == [10, 0]


def test_live_tail_grows_with_elapsed_time_and_stops_at_grace() -> None:
    now = 1_700_000_000
    event = now - 60
    assert calculate_event_contributions([event], grace_seconds=GRACE, is_live=True, now_ts=now) == [60]
    later = event + GRACE + 600
    assert calculate_event_contributions(
        [event], grace_seconds=GRACE, is_live=True, now_ts=later
    ) == [GRACE]


def test_live_intervals_never_end_after_now() -> None:
    now = 1_700_000_000
    intervals = events_to_active_intervals([now - 30], grace_seconds=GRACE, is_live=True, now_ts=now)
    assert intervals == [(now - 30, now)]


def test_omitting_now_keeps_the_legacy_live_rule() -> None:
    """Backwards compatibility: callers that do not know "now" are unchanged."""
    assert calculate_event_contributions([1000], grace_seconds=GRACE, is_live=True) == [GRACE]


# ---------------------------------------------------------------------------
# Attendance window clipping
# ---------------------------------------------------------------------------

def test_activity_before_clock_in_is_not_worked_time() -> None:
    day = date(2026, 12, 2)
    start = _ts(day, 0, 37)
    clock_in = _ts(day, 1, 6)
    now = _ts(day, 1, 59)
    events = [start + i * 5 for i in range(0, (now - start) // 5)]

    without_window = calculate_day_metrics(day, events, [], grace_seconds=GRACE, is_live=True, now_ts=now)
    with_window = calculate_day_metrics(
        day,
        events,
        [],
        grace_seconds=GRACE,
        is_live=True,
        now_ts=now,
        attendance_windows=[(clock_in, now)],
    )

    assert without_window.worked_seconds == now - start
    # Exactly the elapsed session, nothing before the clock-in.
    assert with_window.worked_seconds == now - clock_in


def test_activity_after_clock_out_is_not_worked_time() -> None:
    day = date(2026, 12, 2)
    clock_in = _ts(day, 9, 0)
    clock_out = _ts(day, 10, 0)
    events = [clock_in + i * 5 for i in range(0, (2 * 3600) // 5)]

    metrics = calculate_day_metrics(
        day,
        events,
        [],
        grace_seconds=GRACE,
        is_live=False,
        attendance_windows=[(clock_in, clock_out)],
    )
    assert metrics.worked_seconds == 3600


def test_no_attendance_window_keeps_the_day_behaviour() -> None:
    day = date(2026, 12, 2)
    start = _ts(day, 9, 0)
    end = _ts(day, 9, 30)
    events = [start + i * 5 for i in range(0, (end - start) // 5)]

    metrics = calculate_day_metrics(day, events, [], grace_seconds=GRACE, is_live=False)
    # B12 keeps the day-close tail of the newest event, exactly as before.
    assert metrics.worked_seconds == (events[-1] - start) + GRACE


def test_app_usage_is_clipped_like_the_worked_total() -> None:
    day = date(2026, 12, 2)
    clock_in = _ts(day, 9, 0)
    now = _ts(day, 9, 30)
    records = [(clock_in - 600 + i * 5, "chrome.exe") for i in range(0, 120)]
    records += [(clock_in + i * 5, "chrome.exe") for i in range(0, (now - clock_in) // 5)]

    usage = calculate_app_usage(
        records, grace_seconds=GRACE, is_live=True, now_ts=now, attendance_windows=[(clock_in, now)]
    )
    assert sum(item.active_seconds for item in usage) == now - clock_in


# ---------------------------------------------------------------------------
# Database plumbing
# ---------------------------------------------------------------------------

def _db_with_session(tmp: str, clock_in: datetime, clock_out: datetime | None) -> Database:
    db = Database(Path(tmp) / "parity.db")
    db.save_remote_work_session(
        attendance_id="att-1",
        project_id="26",
        project_name="Test 2411",
        check_in_utc=clock_in.strftime("%Y-%m-%dT%H:%M:%S.000Z"),
        check_out_utc=clock_out.strftime("%Y-%m-%dT%H:%M:%S.000Z") if clock_out else None,
        is_open=clock_out is None,
        tracker_allowed=True,
        source="test",
    )
    return db


def test_day_attendance_windows_reads_the_closed_session() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        # A fixed 09:00 UTC anchor: "two hours ago" drifts across local midnight
        # and the 45-minute session then gets clipped by the day boundary, so
        # this test used to pass or fail depending on the hour it ran.
        clock_in = datetime(2026, 3, 10, 9, 0, tzinfo=timezone.utc)
        clock_out = clock_in + timedelta(minutes=45)
        db = _db_with_session(tmp, clock_in, clock_out)
        day = clock_in.astimezone().date()

        windows = day_attendance_windows(db, day)
        assert windows is not None
        assert len(windows) == 1
        start, end = windows[0]
        assert end - start == 45 * 60


def test_open_session_window_ends_at_now() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        now_dt = datetime.now(timezone.utc).replace(microsecond=0)
        clock_in = now_dt - timedelta(minutes=20)
        if clock_in.astimezone().date() != now_dt.astimezone().date():
            pytest.skip("the last 20 minutes cross local midnight")
        db = _db_with_session(tmp, clock_in, None)
        day = clock_in.astimezone().date()

        first = day_attendance_windows(db, day)
        assert first is not None
        start, end = first[0]
        assert 19 * 60 <= end - start <= 21 * 60

        # The cached snapshot must not freeze "now": a later call is longer.
        again = day_attendance_windows(db, day)
        assert again is not None
        assert again[0][1] >= end


def test_get_day_metrics_uses_the_attendance_window() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        clock_in_dt = datetime.now(timezone.utc) - timedelta(minutes=30)
        day = clock_in_dt.astimezone().date()
        if day != datetime.now(timezone.utc).astimezone().date():
            pytest.skip("the last 30 minutes cross local midnight")
        clock_in = int(clock_in_dt.timestamp())
        now = int(datetime.now(timezone.utc).timestamp())

        db = _db_with_session(tmp, clock_in_dt, None)
        # Ten minutes of activity *before* the clock-in must not count.
        db.record_input_events_batch([clock_in - 600 + i * 5 for i in range(0, 120)])
        db.record_input_events_batch([clock_in + i * 5 for i in range(0, (now - clock_in) // 5)])

        metrics = get_day_metrics(db, Config(), day, is_live=True, now_ts=now)
        assert metrics.worked_seconds == now - clock_in
        assert metrics.worked_seconds < now - clock_in + 600


def test_day_without_attendance_snapshot_is_unchanged() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        day = date.today()
        now = int(datetime.now().timestamp())
        db = Database(Path(tmp) / "no-window.db")
        db.record_input_events_batch([now - 600 + i * 5 for i in range(0, 120)])

        assert day_attendance_windows(db, day) is None
        metrics = get_day_metrics(db, Config(), day, is_live=True, now_ts=now)
        assert metrics.worked_seconds == 600


# ---------------------------------------------------------------------------
# Server-owned presence-check policy
# ---------------------------------------------------------------------------

def test_server_presence_policy_caps_confirmation_credits() -> None:
    """The credit cap must follow the Server's presenceCheckMinutes, not the local config."""
    with tempfile.TemporaryDirectory() as tmp:
        day = date.today()
        now = int(datetime.now().timestamp())
        db = Database(Path(tmp) / "presence.db")
        # One real input, a ten-minute idle gap, then a confirmation.
        db.record_input_event(now - 900)
        db.record_input_event(now - 300, source="confirm")

        local = get_day_metrics(db, Config(active_check_interval_min=5), day, is_live=True, now_ts=now)
        server = get_day_metrics(
            db, Config(active_check_interval_min=5), day, is_live=True, now_ts=now,
            presence_check_seconds=60,
        )

        # The local 5-minute policy credits the gap beyond the trailing grace;
        # a Server 1-minute policy credits nothing extra.
        assert local.worked_seconds > server.worked_seconds
        assert server.worked_seconds == 2 * GRACE
