"""Regression tests — the Top Applications card must show the browser tab.

A browser row is `chrome.exe · <page title>`; the executable alone is not the
surface the employee worked on. The Server sends the page title as `context`
on the usage row (docs/SERVER_CHANGES_ACTIVITY_CONTEXT.md §6), so the card has
to render it instead of dropping it on the floor.
"""

from __future__ import annotations

import datetime as dt

from time_tracker.reporting.dashboard_template import DASHBOARD_TEMPLATE
from time_tracker.reporting.visualizer import generate_dashboard_html


def _payload_with_browser_tabs() -> dict:
    d = dt.date(2026, 12, 7)
    day = {
        "date_str": d.isoformat(),
        "date_display": d.strftime("%A, %B %d, %Y"),
        "day_name": d.strftime("%a"),
        "has_activity": True,
        "app_usage": [
            {"app_name": "chrome.exe", "context": "YouTube", "formatted": "0h 48m",
             "percentage": 60.0, "active_seconds": 2880},
            {"app_name": "chrome.exe", "context": "Google Meet", "formatted": "0h 32m",
             "percentage": 40.0, "active_seconds": 1920},
        ],
        "app_colors": {"chrome.exe": "#4ade80"},
    }
    key = day["date_str"]
    payload = dict(day)
    payload.update({"selected_date": key, "available_dates": [key],
                    "days": {key: day}, "comparison": {}, "status": "ok"})
    return payload


def test_apps_card_reads_the_context_not_only_the_executable() -> None:
    # The context is carried on the row and shown as its own slice line, next to
    # the executable — the card never drops the tab it was worked in.
    assert "function groupAppUsage" in DASHBOARD_TEMPLATE
    assert "item.context" in DASHBOARD_TEMPLATE
    # The old renderer printed the raw executable and nothing else.
    assert "esc(item.app_name)" not in DASHBOARD_TEMPLATE


def test_apps_card_keeps_the_executable_while_the_tab_is_ellipsised() -> None:
    assert "app-name-text" in DASHBOARD_TEMPLATE
    assert ".app-ctx" in DASHBOARD_TEMPLATE
    assert ".app-exe { flex: none; }" in DASHBOARD_TEMPLATE


def test_active_apps_count_is_per_executable_not_per_tab() -> None:
    assert "countDistinctApps(CURRENT_DATA.app_usage)" in DASHBOARD_TEMPLATE


def test_context_survives_payload_injection() -> None:
    html = generate_dashboard_html(_payload_with_browser_tabs(), theme="light")
    assert '"context": "YouTube"' in html
    assert '"context": "Google Meet"' in html
