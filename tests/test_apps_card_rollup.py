"""Regression tests — the Top Applications card rolls a browser up per executable.

The Server reports a browser as one row *per tab* (`chrome.exe · Bussma`,
`chrome.exe · Telegram Web`, ...). The card used to slice those raw rows to the
first eight, so a browser with six tabs took six of the eight slots: its own
total never appeared, the card claimed "19 detected" while showing eight rows of
which six were one app, and two applications with more time than some visible
rows fell off the card entirely.

The card is about applications, so the rows are grouped by executable *before*
the top-8 cut, and the tab slices stay on the row as a sub-line.
"""

from __future__ import annotations

import datetime as dt

from time_tracker.reporting.dashboard_template import DASHBOARD_TEMPLATE
from time_tracker.reporting.visualizer import generate_dashboard_html


def test_card_groups_before_it_cuts_the_list() -> None:
    assert "function groupAppUsage" in DASHBOARD_TEMPLATE
    assert "groupAppUsage(appUsage).slice(0, 8)" in DASHBOARD_TEMPLATE
    # The old renderer cut the raw per-tab rows first.
    assert "appUsage.slice(0, 8)" not in DASHBOARD_TEMPLATE


def test_rollup_recomputes_the_share_from_the_grouped_total() -> None:
    # Summing the Server's rounded per-tab percentages drifts (5.3 + 2.5 + ...);
    # the grouped row is recomputed against the day total instead.
    assert "group.active_seconds / total" in DASHBOARD_TEMPLATE
    assert "function hmString" in DASHBOARD_TEMPLATE


def test_tab_slices_survive_the_rollup() -> None:
    assert ".app-slices" in DASHBOARD_TEMPLATE
    # Three tabs and a "+N" on the line itself...
    assert "function appSlicesHtml" in DASHBOARD_TEMPLATE
    assert "const n = limit || 3;" in DASHBOARD_TEMPLATE
    # ...and every tab on the hover list, so the ellipsis hides nothing.
    assert 'data-slices="' in DASHBOARD_TEMPLATE
    assert "function appSlicesListHtml" in DASHBOARD_TEMPLATE
    assert DASHBOARD_TEMPLATE.count("wireAppSlices(container);") >= 2


def test_the_hover_list_names_every_tab_and_its_time() -> None:
    """The row is one ellipsised line; the tooltip is the full list."""
    start = DASHBOARD_TEMPLATE.index("function appSlicesListHtml")
    body = DASHBOARD_TEMPLATE[start:start + 1200]
    # One tab per line, name on one side and duration on the other.
    assert 'class="tip-row"' in body
    assert 'class="tip-name"' in body
    assert "fmtSlice(r.s)" in body
    assert "tip.appTabs" in body


def test_rollup_keeps_one_row_per_executable_in_the_rendered_page() -> None:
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
            {"app_name": "chrome.exe", "formatted": "0h 21m",
             "percentage": 12.5, "active_seconds": 1266},
            {"app_name": "explorer.exe", "formatted": "0h 26m",
             "percentage": 15.2, "active_seconds": 1539},
        ],
        "app_colors": {"chrome.exe": "#4ade80"},
    }
    key = day["date_str"]
    payload = dict(day)
    payload.update({"selected_date": key, "available_dates": [key],
                    "days": {key: day}, "comparison": {}, "status": "ok"})
    html = generate_dashboard_html(payload, theme="light")
    # The payload keeps the per-tab rows: the grouping is a rendering concern,
    # so the page still receives every slice it needs.
    assert html.count('"app_name": "chrome.exe"') >= 3
    assert '"context": "Bussma"' in html
    assert "groupAppUsage" in html
