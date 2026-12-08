"""The Official strip must not shrink around the day you pick.

The trend window used to be "14 days ending at the selected day", so picking
6 December rebuilt the strip as 23 Nov – 6 Dec and every day after it vanished:
7 and 8 December were simply gone, and the only way forward was the date
controls. The summary strip has always stayed anchored to today; the two now
agree — six days after the selection, clamped to today, the selection always
inside the window.
"""

from __future__ import annotations

from datetime import date
from types import SimpleNamespace

from time_tracker.reporting.visualizer import _official_daily_trend

TODAY = date(2026, 12, 8)


class _Client:
    def __init__(self, rows: list[dict] | None = None) -> None:
        self.window: tuple[date, date] | None = None
        self._rows = rows or []

    def get_tracker_employee_dashboard(self, start: date, end: date) -> SimpleNamespace:
        self.window = (start, end)
        return SimpleNamespace(days=self._rows)


def _window(selected: date, today: date = TODAY) -> tuple[date, date]:
    client = _Client()
    _official_daily_trend(client, selected, today=today)
    assert client.window is not None
    return client.window


def test_the_days_after_the_selected_day_stay_on_the_strip() -> None:
    start, end = _window(date(2026, 12, 6))
    assert end == TODAY, "the strip must still reach today, not the selected day"
    assert (end - start).days == 13
    assert start <= date(2026, 12, 6) <= end


def test_today_selected_ends_the_strip_at_today() -> None:
    start, end = _window(TODAY)
    assert (start, end) == (date(2026, 11, 25), TODAY)


def test_a_selection_older_than_the_window_slides_back_to_include_it() -> None:
    selected = date(2026, 10, 1)
    start, end = _window(selected)
    assert start <= selected <= end
    assert (end - start).days == 13


def test_a_future_selection_keeps_its_own_window() -> None:
    selected = date(2026, 12, 20)
    start, end = _window(selected)
    assert start <= selected <= end
    assert (end - start).days == 13


def test_rows_come_back_sorted_and_mapped() -> None:
    client = _Client([
        {"date": "2026-12-07", "activeMinutes": 30, "idleMinutes": 5},
        {"date": "2026-12-06", "activeMinutes": 100, "idleMinutes": 0},
    ])
    rows = _official_daily_trend(client, date(2026, 12, 8), today=TODAY)
    assert [r["date"] for r in rows] == ["2026-12-06", "2026-12-07"]
    assert rows[0]["active_minutes"] == 100
    assert rows[1]["idle_minutes"] == 5
