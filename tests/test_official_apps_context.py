"""Regression tests — the official apps card names the browser tab.

`/api/official` returns `dashboard.apps` aggregated per executable, so the card
printed `chrome.exe 0س 43د` with no hint of what was open — even after the
Server started advertising `activityContextEnabled` and the day payload
(`app_usage`) began carrying `context` per tab.

The card keeps the Server's official total and borrows the tab labels from the
same Server's day payload, matched per executable and only when both describe
the same day.
"""

from __future__ import annotations

import datetime as dt

from time_tracker.reporting.dashboard_template import DASHBOARD_TEMPLATE
from time_tracker.reporting.visualizer import generate_dashboard_html


def test_official_breakdown_can_receive_tab_slices() -> None:
    assert "function contextSlicesByApp" in DASHBOARD_TEMPLATE
    assert "function slicesForApp" in DASHBOARD_TEMPLATE
    assert "renderOfficialBreakdown(containerId, subId, rows, nameKeys, emptyKey, color, limit, slicesByApp)" in DASHBOARD_TEMPLATE


def test_tab_slices_are_only_joined_for_the_same_day() -> None:
    assert "json.date === CURRENT_DATA.date_str" in DASHBOARD_TEMPLATE
    assert "sameDay ? contextSlicesByApp(CURRENT_DATA.app_usage) : null" in DASHBOARD_TEMPLATE


def test_official_row_renders_the_slices_it_received() -> None:
    assert "item.slices.slice(0, 3)" in DASHBOARD_TEMPLATE
    # The projects card passes no slice map, so it stays untouched.
    assert "'official.projectsEmpty', 'var(--project)', 8\n  );" in DASHBOARD_TEMPLATE


def test_slice_lookup_accepts_a_name_with_or_without_the_exe_suffix() -> None:
    assert "key.endsWith('.exe') ? key.slice(0, -4) : key + '.exe'" in DASHBOARD_TEMPLATE


def test_generated_page_ships_the_tab_context_to_the_official_card() -> None:
    d = dt.date(2026, 12, 8)
    day = {
        "date_str": d.isoformat(),
        "date_display": d.strftime("%A, %B %d, %Y"),
        "day_name": d.strftime("%a"),
        "has_activity": True,
        "app_usage": [
            {"app_name": "chrome.exe", "context": "Bussma", "formatted": "0h 09m",
             "percentage": 5.3, "active_seconds": 541},
            {"app_name": "chrome.exe", "context": "Telegram Web", "formatted": "0h 04m",
             "percentage": 2.5, "active_seconds": 254},
        ],
        "app_colors": {"chrome.exe": "#4ade80"},
    }
    key = day["date_str"]
    payload = dict(day)
    payload.update({"selected_date": key, "available_dates": [key],
                    "days": {key: day}, "comparison": {}, "status": "ok"})
    html = generate_dashboard_html(payload, theme="light")
    assert "contextSlicesByApp(CURRENT_DATA.app_usage)" in html
    assert '"context": "Bussma"' in html
