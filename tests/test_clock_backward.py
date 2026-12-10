"""A PC clock moved back must not lose or overwrite any input event (G-12).

Input events are keyed by their timestamp. Before this fix, after the clock
moved back 10 minutes the next event was capped at the new (earlier) clock
time, landed on a second that already held an event, and the upsert overwrote
that earlier event's program and context. Now every event keeps its own
second and earlier rows stay as they were.
"""

from __future__ import annotations

from datetime import datetime, timedelta

from time_tracker.core.config import Config
from time_tracker.core.database import Database
from time_tracker.core.tracker import ActivityTracker


class Clock:
    def __init__(self) -> None:
        self.wall = 1_700_000_000.0
        self.dt = datetime(2026, 12, 6, 10, 0, 0)
        self.sys_ticks = int(self.wall * 1000) & 0xFFFFFFFF
        self.last_input = self.sys_ticks
        self.app = "chrome.exe"

    def time(self) -> float:
        return self.wall

    def now(self) -> datetime:
        return self.dt

    def input_tick(self) -> int:
        return self.last_input

    def ticks(self) -> int:
        return self.sys_ticks

    def advance(self, seconds: float, with_input: bool = False) -> None:
        self.wall += seconds
        self.dt += timedelta(seconds=seconds)
        self.sys_ticks = int(self.wall * 1000) & 0xFFFFFFFF
        if with_input:
            self.last_input = self.sys_ticks


def _tracker(tmp_path, clock: Clock) -> tuple[ActivityTracker, Database]:
    db = Database(tmp_path / "data.db")
    db.set_setting("last_update_check_date", clock.now().date().isoformat())
    tracker = ActivityTracker(
        db=db,
        config=Config(active_check_enabled=False),
        get_last_input_tick_fn=clock.input_tick,
        get_system_tick_count_fn=clock.ticks,
        is_locked_fn=lambda: False,
        time_fn=clock.time,
        now_dt_fn=clock.now,
        get_active_app_fn=lambda: clock.app,
        get_foreground_hwnd_fn=lambda: None,
        get_window_title_fn=lambda _hwnd: "",
    )
    tracker.set_remote_work_snapshot(
        attendance_id="900", project_id="25", project_name="ERP Project", active=True, tracker_allowed=True
    )
    tracker.set_server_eligible(True)
    tracker.set_clocked_in(True)
    return tracker, db


def _run(tracker: ActivityTracker, clock: Clock, ticks: int, step: int = 5) -> None:
    for _ in range(ticks):
        clock.advance(step, with_input=True)
        tracker._tick()


def _events(db: Database) -> list[tuple[int, str]]:
    return [(int(row[0]), row[1]) for row in db.get_input_events_with_context(0, 2_000_000_000)]


def test_a_clock_moved_back_ten_minutes_keeps_every_event(tmp_path) -> None:
    clock = Clock()
    tracker, db = _tracker(tmp_path, clock)

    _run(tracker, clock, 120)  # 10 minutes of input in chrome.exe
    before = _events(db)
    assert len(before) == 120

    # The clock is set back 10 minutes, and work goes on in another program.
    clock.wall -= 600
    clock.dt -= timedelta(seconds=600)
    clock.sys_ticks = int(clock.wall * 1000) & 0xFFFFFFFF
    clock.app = "excel.exe"
    _run(tracker, clock, 60)

    after = _events(db)
    # Every earlier event is still there, unchanged.
    assert after[: len(before)] == before
    # Every new event was kept, each on its own second, after the earlier ones
    # (the new clock times all fall on seconds that already hold an event).
    added = after[len(before):]
    assert len(added) == 60
    assert all(app == "excel.exe" for _ts, app in added)
    stamps = [ts for ts, _app in after]
    assert stamps == sorted(set(stamps))
