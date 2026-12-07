"""The confirmed attendance day survives a restart (an update restarts the app).

``_session_today`` gates the tray's today total: without a Server-confirmed
attendance session the total is 0. It used to live in memory only, so updating
the app (which quits and relaunches it) showed 0h 00m for a day the Server had
already confirmed, and the employee reported "the update wiped my data".

The marker is written from the Server's own answer and is only trusted for the
same calendar day, so a never-clocked-in day still shows 0.
"""

from __future__ import annotations

from datetime import datetime, timedelta

from time_tracker.core.database import Database
from time_tracker.core.tracker import SESSION_DAY_SETTING, ActivityTracker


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


def _tracker(tmp_path, clock: Clock) -> tuple[ActivityTracker, Database]:
    db = Database(tmp_path / "data.db")
    # Keep the automatic GitHub update check out of the test.
    db.set_setting("last_update_check_date", clock.now().date().isoformat())
    tracker = ActivityTracker(
        db=db,
        config=tracker_config(),
        show_active_dialog_fn=lambda *a, **k: None,
        get_last_input_tick_fn=clock.input_tick,
        get_system_tick_count_fn=clock.ticks,
        is_locked_fn=clock.is_locked,
        time_fn=clock.time,
        now_dt_fn=clock.now,
        get_active_app_fn=lambda: "Code.exe",
        get_foreground_hwnd_fn=lambda: 1,
        get_window_title_fn=lambda _hwnd: "main.py",
    )
    return tracker, db


def tracker_config():
    from time_tracker.core.config import Config

    return Config(enable_stretch_reminder=False, active_check_enabled=False)


def test_a_confirmed_day_is_restored_after_a_restart(tmp_path) -> None:
    clock = Clock(datetime(2026, 12, 7, 9, 0, 0))
    tracker, db = _tracker(tmp_path, clock)
    tracker.set_clocked_in(True)

    assert tracker.session_today is True
    assert db.get_setting(SESSION_DAY_SETTING) == "2026-12-07"

    # The update quits the app and relaunches it: same database, new process.
    restarted, _db = _tracker(tmp_path, clock)

    assert restarted.session_today is True


def test_clock_out_clears_the_marker_so_the_next_start_is_clean(tmp_path) -> None:
    clock = Clock(datetime(2026, 12, 7, 9, 0, 0))
    tracker, db = _tracker(tmp_path, clock)
    tracker.set_clocked_in(True)
    tracker.set_session_today(False)

    assert db.get_setting(SESSION_DAY_SETTING) == ""

    restarted, _db = _tracker(tmp_path, clock)

    assert restarted.session_today is False
    assert restarted.today_total_seconds == 0


def test_a_marker_from_another_day_is_not_restored(tmp_path) -> None:
    clock = Clock(datetime(2026, 12, 7, 9, 0, 0))
    tracker, db = _tracker(tmp_path, clock)
    tracker.set_clocked_in(True)

    next_day = Clock(datetime(2026, 12, 8, 9, 0, 0))
    restarted, _db = _tracker(tmp_path, next_day)

    assert db.get_setting(SESSION_DAY_SETTING) == "2026-12-07"
    assert restarted.session_today is False
    assert restarted.today_total_seconds == 0


def test_a_day_that_never_clocked_in_still_shows_zero(tmp_path) -> None:
    clock = Clock(datetime(2026, 12, 7, 9, 0, 0))
    tracker, _db = _tracker(tmp_path, clock)

    assert tracker.session_today is False
    assert tracker.today_total_seconds == 0
