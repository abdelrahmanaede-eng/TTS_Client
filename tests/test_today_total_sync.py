"""The tray's "Today total" must survive a lost local database.

A reinstall (or a repaired profile) starts from an empty SQLite file, while the
Server still knows the day: the Visual Dashboard showed the morning session
while the tray total read 0. The Server's worked total for today is therefore
used as a floor under the local figure, and it is re-read while the day is open.

These tests pin:

* the floor never lowers a live local total and never leaks across days;
* a day without an attendance session still reads 0;
* the dashboard payload is read from the day entry, not from another day.
"""

from __future__ import annotations

import threading
import time
from datetime import date, datetime, timedelta
from types import SimpleNamespace
from typing import Any

from time_tracker.core.config import Config
from time_tracker.core.database import Database
from time_tracker.core.tracker import ActivityTracker
from time_tracker.system.tts_api import TrackerClientDashboard
from time_tracker.ui.tray import TrayApp, _server_top_app_for_day, _server_worked_seconds_for_day


class Clock:
    def __init__(self, start: datetime) -> None:
        self.dt = start
        self.wall = start.timestamp()
        self.sys_ticks = int(self.wall * 1000) & 0xFFFFFFFF
        self.last_input = self.sys_ticks

    def time(self) -> float:
        return self.wall

    def now(self) -> datetime:
        return self.dt

    def input_tick(self) -> int:
        return self.last_input

    def ticks(self) -> int:
        return self.sys_ticks

    def is_locked(self) -> bool:
        return False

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
        config=Config(active_check_interval_min=3, active_check_enabled=True),
        show_active_dialog_fn=lambda *a, **k: None,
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


def _dashboard_payload(day: date, worked_hours: float, *, selected: date | None = None) -> dict[str, Any]:
    selected_day = selected or day
    return {
        "selected_date": selected_day.isoformat(),
        "available_dates": [selected_day.isoformat()],
        "days": {
            day.isoformat(): {
                "date_str": day.isoformat(),
                "worked_hours": worked_hours,
                "worked_formatted": f"{int(worked_hours)}h 00m",
            }
        },
        "comparison": {},
        "time_zone_id": "Africa/Cairo",
    }


def _dto(payload: dict[str, Any]) -> TrackerClientDashboard:
    return TrackerClientDashboard(
        selected_date=payload["selected_date"],
        available_dates=tuple(payload["available_dates"]),
        days=payload["days"],
        comparison=payload["comparison"],
        time_zone_id=payload["time_zone_id"],
        payload=payload,
    )


# ---------------------------------------------------------------------------
# Tracker: the Server total is a floor, gated by attendance
# ---------------------------------------------------------------------------


def test_server_total_fills_a_lost_local_day(tmp_path) -> None:
    clock = Clock(datetime(2026, 11, 9, 12, 0, 0))
    tracker, _db = _tracker(tmp_path, clock)

    tracker.set_clocked_in(True)  # Server says the session is still open
    tracker._refresh_metrics(force=True)
    assert tracker.today_total_seconds == 0  # nothing captured on this machine

    tracker.set_server_today_worked_seconds(3 * 3600 + 25 * 60, clock.now().date())

    assert tracker.server_today_worked_seconds == 3 * 3600 + 25 * 60
    assert tracker.today_total_seconds == 3 * 3600 + 25 * 60
    assert tracker.today_worked_formatted == "3h 25m"


def test_local_total_wins_when_it_is_ahead_of_the_server(tmp_path) -> None:
    clock = Clock(datetime(2026, 11, 9, 10, 0, 0))
    tracker, _db = _tracker(tmp_path, clock)

    tracker.set_server_eligible(True)
    tracker.set_clocked_in(True)
    tracker._tick()
    clock.advance(600.0, with_input=True)
    tracker._tick()
    tracker._refresh_metrics(force=True)
    local_seconds = tracker.today_total_seconds
    assert local_seconds > 0

    # The Server recomputes lazily, so its figure can lag behind the live total.
    tracker.set_server_today_worked_seconds(60, clock.now().date())
    assert tracker.today_total_seconds == local_seconds

    # Once the Server is ahead again it takes over.
    tracker.set_server_today_worked_seconds(local_seconds + 1800, clock.now().date())
    assert tracker.today_total_seconds == local_seconds + 1800


def test_server_total_is_hidden_without_an_attendance_session(tmp_path) -> None:
    clock = Clock(datetime(2026, 11, 9, 10, 0, 0))
    tracker, _db = _tracker(tmp_path, clock)

    tracker.set_server_today_worked_seconds(2 * 3600, clock.now().date())
    assert tracker.today_total_seconds == 0
    assert tracker.clock_state == "not_started"


def test_server_total_for_another_day_is_ignored(tmp_path) -> None:
    clock = Clock(datetime(2026, 11, 9, 10, 0, 0))
    tracker, _db = _tracker(tmp_path, clock)
    tracker.set_clocked_in(True)

    tracker.set_server_today_worked_seconds(4 * 3600, date(2026, 11, 8))

    assert tracker.server_today_worked_seconds is None
    assert tracker.today_total_seconds == 0


def test_day_change_drops_the_previous_server_total(tmp_path) -> None:
    clock = Clock(datetime(2026, 11, 9, 23, 50, 0))
    tracker, _db = _tracker(tmp_path, clock)
    tracker.set_clocked_in(True)
    tracker.set_server_today_worked_seconds(5 * 3600, clock.now().date())
    assert tracker.today_total_seconds == 5 * 3600

    clock.advance(20 * 60)
    tracker._tick()

    assert tracker.server_today_worked_seconds is None
    assert tracker.today_total_seconds == 0


def test_clearing_the_server_total_falls_back_to_local(tmp_path) -> None:
    clock = Clock(datetime(2026, 11, 9, 10, 0, 0))
    tracker, _db = _tracker(tmp_path, clock)
    tracker.set_clocked_in(True)
    tracker.set_server_today_worked_seconds(3600, clock.now().date())
    assert tracker.today_total_seconds == 3600

    tracker.set_server_today_worked_seconds(None)

    assert tracker.server_today_worked_seconds is None
    assert tracker.today_total_seconds == 0


# ---------------------------------------------------------------------------
# Payload parsing
# ---------------------------------------------------------------------------


def test_worked_seconds_are_read_from_the_requested_day() -> None:
    today = date(2026, 11, 9)
    dto = _dto(_dashboard_payload(today, 2.5))
    assert _server_worked_seconds_for_day(dto, today) == 2 * 3600 + 30 * 60


def test_other_days_are_not_borrowed_from_the_root_payload() -> None:
    today = date(2026, 11, 9)
    dto = _dto(_dashboard_payload(date(2026, 11, 8), 6.0, selected=today))
    assert _server_worked_seconds_for_day(dto, today) is None


def test_root_payload_is_used_when_it_describes_the_same_day() -> None:
    today = date(2026, 11, 9)
    payload = {
        "selected_date": today.isoformat(),
        "available_dates": [today.isoformat()],
        "days": {today.isoformat(): {}},
        "comparison": {},
        "time_zone_id": None,
        "worked_hours": 1.25,
    }
    assert _server_worked_seconds_for_day(_dto(payload), today) == 4500


def test_missing_dashboard_yields_no_value() -> None:
    assert _server_worked_seconds_for_day(None, date(2026, 11, 9)) is None


# ---------------------------------------------------------------------------
# Tray: fetch, apply, and rate limit
# ---------------------------------------------------------------------------


class _DashboardApi:
    """Minimal API client: one dashboard payload, counted calls."""

    def __init__(self, payload: dict[str, Any]) -> None:
        self.payload = payload
        self.calls = 0
        self.called = threading.Event()

    def set_relogin_handler(self, handler) -> None:
        self.relogin_handler = handler

    def get_client_dashboard(self, target_date=None, time_zone_id=None):
        self.calls += 1
        self.called.set()
        return self.payload


def _tray(tmp_path, clock: Clock, api: _DashboardApi) -> tuple[TrayApp, ActivityTracker]:
    tracker, db = _tracker(tmp_path, clock)
    app = TrayApp(db, tracker.config, tracker, api_client=api)
    return app, tracker


def test_tray_sync_applies_the_server_total_after_a_reinstall(tmp_path) -> None:
    clock = Clock(datetime(2026, 11, 9, 12, 0, 0))
    today = clock.now().date()
    api = _DashboardApi(_dashboard_payload(today, 4.5))
    app, tracker = _tray(tmp_path, clock, api)

    tracker.set_clocked_in(True)  # Server attendance survived the reinstall
    tracker._refresh_metrics(force=True)
    assert tracker.today_total_seconds == 0

    app._today_total_sync_once()

    assert api.calls == 1
    assert tracker.server_today_worked_seconds == 4 * 3600 + 30 * 60
    assert tracker.today_total_seconds == 4 * 3600 + 30 * 60


def test_tray_does_not_fetch_without_an_attendance_day(tmp_path) -> None:
    clock = Clock(datetime(2026, 11, 9, 12, 0, 0))
    api = _DashboardApi(_dashboard_payload(clock.now().date(), 2.0))
    app, tracker = _tray(tmp_path, clock, api)
    assert tracker.session_today is False

    app._maybe_sync_today_total()

    time.sleep(0.05)
    assert api.calls == 0
    assert app._today_total_sync_in_progress is False


def test_tray_rate_limits_the_server_read(tmp_path) -> None:
    clock = Clock(datetime(2026, 11, 9, 12, 0, 0))
    api = _DashboardApi(_dashboard_payload(clock.now().date(), 2.0))
    app, tracker = _tray(tmp_path, clock, api)
    tracker.set_clocked_in(True)

    app._maybe_sync_today_total()
    assert api.called.wait(5.0), "the first sync should reach the Server"

    # A second call inside the floor window must not hit the Server again.
    app._maybe_sync_today_total()
    time.sleep(0.05)
    assert api.calls == 1


def test_tray_skips_the_read_while_one_is_in_flight(tmp_path) -> None:
    clock = Clock(datetime(2026, 11, 9, 12, 0, 0))
    api = _DashboardApi(_dashboard_payload(clock.now().date(), 2.0))
    app, tracker = _tray(tmp_path, clock, api)
    tracker.set_clocked_in(True)
    app._today_total_sync_in_progress = True

    app._maybe_sync_today_total()

    time.sleep(0.05)
    assert api.calls == 0


def test_mirroring_attendance_kicks_the_sync(tmp_path) -> None:
    """The 60 s attendance mirror is what makes a reinstalled client catch up."""
    clock = Clock(datetime(2026, 11, 9, 12, 0, 0))
    today = clock.now().date()
    api = _DashboardApi(_dashboard_payload(today, 3.0))
    app, tracker = _tray(tmp_path, clock, api)

    attendance = SimpleNamespace(
        attendance_active=True,
        attendance_id="attendance-7",
        clock_out_at_utc=None,
        close_reason=None,
    )
    app._apply_attendance_clock(attendance, True)

    assert api.called.wait(5.0), "attendance mirror should request the Server total"
    deadline = time.monotonic() + 5.0
    while tracker.server_today_worked_seconds is None and time.monotonic() < deadline:
        time.sleep(0.01)

    assert tracker.session_today is True
    assert tracker.today_total_seconds == 3 * 3600


# ---------------------------------------------------------------------------
# The top app must describe the same day as the total above it
# ---------------------------------------------------------------------------


def _payload_with_apps(day: date, worked_hours: float, apps: list[dict[str, Any]]) -> dict[str, Any]:
    payload = _dashboard_payload(day, worked_hours)
    payload["days"][day.isoformat()]["app_usage"] = apps
    payload["app_usage"] = apps
    return payload


def test_the_top_app_comes_from_the_server_when_the_total_does(tmp_path) -> None:
    """``Today: 1h 51m`` over ``Top App: Code.exe (0h 04m)`` is two different days.

    The total knows about the morning session because it came from the Server;
    the app came from this PC's database, which only captured the afternoon.
    """
    clock = Clock(datetime(2026, 11, 9, 13, 30, 0))
    tracker, _db = _tracker(tmp_path, clock)
    tracker.set_clocked_in(True)
    tracker._refresh_metrics(force=True)

    payload = _payload_with_apps(
        clock.now().date(),
        1.85,
        [
            {"app_name": "Idle / System", "active_seconds": 4000, "formatted": "1h 06m"},
            {"app_name": "chrome.exe", "active_seconds": 2520, "formatted": "0h 42m", "context": "Bussma"},
            {"app_name": "Code.exe", "active_seconds": 240, "formatted": "0h 04m"},
        ],
    )
    tracker.set_server_today_worked_seconds(6660, clock.now().date())
    tracker.set_server_today_top_app(_server_top_app_for_day(_dto(payload), clock.now().date()), clock.now().date())

    assert tracker.top_app_formatted == "chrome.exe · Bussma (0h 42m)"


def test_the_top_app_does_not_flip_when_the_local_total_overtakes(tmp_path) -> None:
    """The label must not chase the total.

    During active work the live local total overtakes the Server's figure, and
    the Server's next recomputation overtakes it again. Binding the two together
    made the Top App line flip between two apps on every refresh.
    """
    clock = Clock(datetime(2026, 11, 9, 10, 0, 0))
    tracker, _db = _tracker(tmp_path, clock)
    tracker.set_server_eligible(True)
    tracker.set_clocked_in(True)
    tracker._tick()
    clock.advance(600.0, with_input=True)
    tracker._tick()
    tracker._refresh_metrics(force=True)

    tracker.set_server_today_top_app(("chrome.exe · YouTube", 900), clock.now().date())
    before = tracker.top_app_formatted

    # The Server's total now lags behind the live local one.
    tracker.set_server_today_worked_seconds(60, clock.now().date())

    assert tracker.top_app_formatted == before == "chrome.exe · YouTube (0h 15m)"


def test_a_top_app_for_another_day_is_ignored(tmp_path) -> None:
    clock = Clock(datetime(2026, 11, 9, 12, 0, 0))
    tracker, _db = _tracker(tmp_path, clock)

    tracker.set_server_today_top_app(("chrome.exe", 3600), date(2026, 11, 8))

    assert tracker._server_today_top_app is None


def test_the_top_app_parser_skips_idle_and_keeps_the_context() -> None:
    today = date(2026, 11, 9)
    payload = _payload_with_apps(
        today,
        2.0,
        [
            {"app_name": "Idle / System", "active_seconds": 9000, "formatted": "2h 30m"},
            {"app_name": "chrome.exe", "active_seconds": 900, "formatted": "0h 15m", "context": "YouTube"},
            {"app_name": "Code.exe", "active_seconds": 600, "formatted": "0h 10m"},
        ],
    )

    assert _server_top_app_for_day(_dto(payload), today) == ("chrome.exe · YouTube", 900)


def test_a_payload_without_app_usage_yields_no_top_app() -> None:
    today = date(2026, 11, 9)

    assert _server_top_app_for_day(_dto(_dashboard_payload(today, 3.0)), today) is None
    assert _server_top_app_for_day(None, today) is None
