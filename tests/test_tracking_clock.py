"""Clock-in state drives the tray total and the active-presence popup.

The Server remains authoritative for whether an employee is clocked in. Server
capture eligibility (a shift window or an overtime request) authorizes activity
collection but is not a clock-in: it must never create a work session, show the
"Are you still active?" popup, or add to the tray's today total on its own.
"""

from __future__ import annotations

import threading
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any

from time_tracker.core.config import DEFAULT_CONFIG, Config
from time_tracker.core.database import Database
from time_tracker.core.tracker import (
    CLOCK_STATE_IN,
    CLOCK_STATE_NOT_STARTED,
    CLOCK_STATE_OUT,
    ActivityTracker,
)
from time_tracker.ui.tray import TrayApp


class Clock:
    def __init__(self, start: datetime) -> None:
        self.dt = start
        self.wall = start.timestamp()
        self.sys_ticks = int(self.wall * 1000) & 0xFFFFFFFF
        self.last_input = self.sys_ticks
        self.locked = False

    def time(self) -> float:
        return self.wall

    def now(self) -> datetime:
        return self.dt

    def input_tick(self) -> int:
        return self.last_input

    def ticks(self) -> int:
        return self.sys_ticks

    def is_locked(self) -> bool:
        return self.locked

    def advance(self, seconds: float, with_input: bool = False) -> None:
        self.wall += seconds
        self.dt += timedelta(seconds=seconds)
        self.sys_ticks = int(self.wall * 1000) & 0xFFFFFFFF
        if with_input:
            self.last_input = self.sys_ticks


def _tracker(
    tmp_path, clock: Clock, popups: list[dict[str, Any]] | None = None
) -> tuple[ActivityTracker, Database]:
    db = Database(tmp_path / "data.db")
    # Keep the automatic GitHub update check out of the test.
    db.set_setting("last_update_check_date", clock.now().date().isoformat())

    def show_dialog(on_confirmed, on_timeout=None, timeout_seconds=60, lang="en"):
        if popups is not None:
            popups.append({"on_confirmed": on_confirmed, "on_timeout": on_timeout})

    tracker = ActivityTracker(
        db=db,
        config=Config(active_check_interval_min=3, active_check_enabled=True),
        show_active_dialog_fn=show_dialog,
        get_last_input_tick_fn=clock.input_tick,
        get_system_tick_count_fn=clock.ticks,
        is_locked_fn=clock.is_locked,
        time_fn=clock.time,
        now_dt_fn=clock.now,
        get_active_app_fn=lambda: "chrome.exe",
        get_foreground_hwnd_fn=lambda: None,
        get_window_title_fn=lambda _hwnd: "",
    )
    return tracker, db


def test_no_clock_in_keeps_the_today_total_at_zero(tmp_path) -> None:
    clock = Clock(datetime(2026, 11, 9, 10, 0, 0))
    tracker, db = _tracker(tmp_path, clock)

    # A Server shift/overtime window authorizes nothing without attendance:
    # no clock-in means no recording at all.
    tracker.set_server_eligible(True)
    tracker._tick()
    assert db.get_input_events_between(0, 2_000_000_000) == []

    assert tracker.clocked_in is False
    assert tracker.clock_state == CLOCK_STATE_NOT_STARTED
    assert tracker.today_total_seconds == 0
    assert tracker.today_worked_formatted == "0h 00m"


def test_clock_in_shows_the_authoritative_today_total(tmp_path) -> None:
    clock = Clock(datetime(2026, 11, 9, 10, 0, 0))
    tracker, _db = _tracker(tmp_path, clock)

    tracker.set_server_eligible(True)
    tracker.set_clocked_in(True)
    tracker._tick()
    # The trailing grace is credited as it elapses (Server parity), so the total
    # only becomes visible once some of that grace has actually passed.
    clock.advance(60.0)
    tracker._refresh_metrics(force=True)

    assert tracker.clocked_in is True
    assert tracker.session_today is True
    assert tracker.clock_state == CLOCK_STATE_IN
    assert tracker.today_total_seconds > 0


def test_no_clock_in_never_shows_the_presence_popup(tmp_path) -> None:
    clock = Clock(datetime(2026, 11, 9, 10, 0, 0))
    popups: list[dict[str, Any]] = []
    tracker, _db = _tracker(tmp_path, clock, popups)

    tracker.set_server_eligible(True)
    tracker._tick()  # real input, no clock-in

    clock.advance(180.0, with_input=False)
    tracker._tick()

    assert popups == []


def test_clock_in_enables_the_presence_popup(tmp_path) -> None:
    clock = Clock(datetime(2026, 11, 9, 10, 0, 0))
    popups: list[dict[str, Any]] = []
    tracker, _db = _tracker(tmp_path, clock, popups)

    tracker.set_server_eligible(True)
    tracker.set_clocked_in(True)
    tracker._tick()

    clock.advance(180.0, with_input=False)
    tracker._tick()

    assert len(popups) == 1


def test_clock_out_stops_presence_and_keeps_the_finalized_total(tmp_path) -> None:
    clock = Clock(datetime(2026, 11, 9, 10, 0, 0))
    popups: list[dict[str, Any]] = []
    tracker, _db = _tracker(tmp_path, clock, popups)

    tracker.set_server_eligible(True)
    tracker.set_clocked_in(True)
    tracker._tick()
    clock.advance(180.0, with_input=False)
    tracker._tick()
    assert len(popups) == 1

    tracker.set_clocked_in(False)
    assert tracker.clocked_in is False
    assert tracker.clock_state == CLOCK_STATE_OUT
    total_after_clock_out = tracker.today_total_seconds
    assert total_after_clock_out > 0

    # No new popup and no credited idle time outside the tracked session.
    clock.advance(180.0, with_input=False)
    tracker._tick()
    assert len(popups) == 1
    assert tracker.today_total_seconds == total_after_clock_out


def test_late_popup_callback_after_clock_out_is_ignored(tmp_path) -> None:
    clock = Clock(datetime(2026, 11, 9, 10, 0, 0))
    popups: list[dict[str, Any]] = []
    tracker, db = _tracker(tmp_path, clock, popups)

    tracker.set_server_eligible(True)
    tracker.set_clocked_in(True)
    tracker._tick()
    clock.advance(180.0, with_input=False)
    tracker._tick()
    assert len(popups) == 1

    tracker.set_clocked_in(False)
    sources_before = db.get_input_events_with_sources(0, 2_000_000_000)
    popups[0]["on_confirmed"]()

    assert db.get_input_events_with_sources(0, 2_000_000_000) == sources_before
    assert tracker._active_check_idle_mode is False


def test_day_change_resets_the_clock_state_and_total(tmp_path) -> None:
    clock = Clock(datetime(2026, 11, 9, 23, 59, 0))
    tracker, _db = _tracker(tmp_path, clock)

    tracker.set_server_eligible(True)
    tracker.set_clocked_in(True)
    tracker._tick()
    clock.advance(30.0)  # still 23:59, but the grace has partly elapsed
    tracker._refresh_metrics(force=True)
    assert tracker.today_total_seconds > 0

    clock.advance(120.0, with_input=False)  # 00:01 the next day
    tracker._tick()

    assert tracker.clocked_in is False
    assert tracker.session_today is False
    assert tracker.clock_state == CLOCK_STATE_NOT_STARTED
    assert tracker.today_total_seconds == 0


def test_tray_summary_reads_the_gated_total(tmp_path) -> None:
    clock = Clock(datetime(2026, 11, 9, 10, 0, 0))
    tracker, db = _tracker(tmp_path, clock)
    tracker.set_server_eligible(True)
    tracker._tick()

    app = TrayApp(db, tracker.config, tracker)

    assert "0h 00m" in app._format_tooltip()

    def labels(menu):
        for item in menu.items:
            if getattr(item, "text", None):
                yield str(item.text)
            submenu = getattr(item, "submenu", None)
            if submenu is not None:
                yield from labels(submenu)

    assert any("0h 00m" in label for label in labels(app._build_menu()))


def test_stale_attendance_clears_clock_in_but_keeps_the_day_total(tmp_path) -> None:
    clock = Clock(datetime(2026, 11, 9, 10, 0, 0))
    tracker, _db = _tracker(tmp_path, clock)
    tracker.set_server_eligible(True)
    tracker.set_clocked_in(True)
    tracker._tick()
    clock.advance(60.0)
    tracker._refresh_metrics(force=True)

    app = object.__new__(TrayApp)
    app.tracker = tracker

    # Unknown/stale attendance must never authorize a presence check.
    app._apply_attendance_clock(None, False)
    assert tracker.clocked_in is False
    assert tracker.session_today is True
    assert tracker.today_total_seconds > 0


def test_attendance_state_maps_to_clock_states(tmp_path) -> None:
    clock = Clock(datetime(2026, 11, 9, 10, 0, 0))
    tracker, _db = _tracker(tmp_path, clock)
    tracker.set_server_eligible(True)
    app = object.__new__(TrayApp)
    app.tracker = tracker
    # _apply_attendance_clock guards one-shot clock-out notifications with the
    # tray's state lock and needs a language for the notification text.
    app._server_state_lock = threading.RLock()
    app._clockout_notifications_seen = set()
    app.config = SimpleNamespace(language="en")
    app._on_notification = lambda message, title: None

    active = SimpleNamespace(
        attendance_active=True,
        attendance_id="42",
        clock_out_at_utc=None,
    )
    app._apply_attendance_clock(active, True)
    assert tracker.clocked_in is True
    assert tracker.clock_state == CLOCK_STATE_IN

    clocked_out = SimpleNamespace(
        attendance_active=False,
        attendance_id="42",
        clock_out_at_utc=datetime.now(timezone.utc).isoformat(),
    )
    tracker._tick()
    app._apply_attendance_clock(clocked_out, True)
    assert tracker.clocked_in is False
    assert tracker.session_today is True
    assert tracker.clock_state == CLOCK_STATE_OUT

    never_clocked_in = SimpleNamespace(
        attendance_active=False,
        attendance_id=None,
        clock_out_at_utc=None,
    )
    app._apply_attendance_clock(never_clocked_in, True)
    assert tracker.clock_state == CLOCK_STATE_NOT_STARTED
    assert tracker.today_total_seconds == 0


def test_client_does_not_duplicate_server_daily_and_weekly_summaries(tmp_path) -> None:
    assert "daily_target_hours" not in DEFAULT_CONFIG
    assert "weekly_target_hours" not in DEFAULT_CONFIG
    assert not hasattr(Config(), "daily_target_hours")
    assert not hasattr(Config(), "weekly_target_hours")

    tracker, _db = _tracker(tmp_path, Clock(datetime(2026, 11, 9, 10, 0, 0)))
    assert not hasattr(tracker, "_range_totals")
    assert not hasattr(tracker, "week_summary_formatted")
    assert not hasattr(tracker, "month_summary_formatted")
