"""Regression tests — the official apps card names the browser tab.

Three sources can carry the tab, in this order of preference:

1. `apps[].contexts` on the row itself — the Server added it on 2026-12-08
   (`TrackerAppTotalDto.Seconds/Formatted/Contexts`), computed with the row, so
   it can never disagree with the row's total.
2. `dashboard.appContexts` — the flat list of the same response, for a Server
   build that has it but not yet `apps[].contexts`.
3. `CURRENT_DATA.app_usage` — a *different* request and therefore a different
   snapshot (43m official vs 37m of tabs), kept only as the last resort.

The card keeps the official total and only names the surfaces under it.
"""

from __future__ import annotations

import datetime as dt

from time_tracker.reporting.dashboard_template import DASHBOARD_TEMPLATE
from time_tracker.reporting.visualizer import generate_dashboard_html


def test_official_breakdown_can_receive_tab_slices() -> None:
    assert "function contextSlicesByApp" in DASHBOARD_TEMPLATE
    assert "function slicesForApp" in DASHBOARD_TEMPLATE
    assert "renderOfficialBreakdown(containerId, subId, rows, nameKeys, emptyKey, color, limit, slicesByApp)" in DASHBOARD_TEMPLATE


def test_the_row_s_own_contexts_win_over_every_join() -> None:
    assert "function rowContextLines" in DASHBOARD_TEMPLATE
    assert "slices: rowContextLines(row) || slicesForApp(slicesByApp, name)" in DASHBOARD_TEMPLATE


def test_the_flat_app_contexts_list_is_the_middle_fallback() -> None:
    assert "function officialContexts" in DASHBOARD_TEMPLATE
    assert "officialContexts(dashboard) || contextSlicesByApp(CURRENT_DATA.app_usage)" in DASHBOARD_TEMPLATE


def test_flat_app_contexts_reads_the_app_key() -> None:
    # `appContexts` names the executable `app` (report vocabulary), while
    # `app_usage` names it `app_name` — reading only the latter returned nothing.
    assert "item.app || item.app_name || item.application" in DASHBOARD_TEMPLATE


def test_the_join_is_still_skipped_across_days() -> None:
    assert "json.date === CURRENT_DATA.date_str" in DASHBOARD_TEMPLATE


def test_official_row_renders_the_slices_it_received() -> None:
    # The shared builder keeps the three-tab line and the full hover list in one
    # place, so the official card cannot drift from the day card.
    assert "const slicesHtml = appSlicesHtml(item.slices);" in DASHBOARD_TEMPLATE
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


def test_official_projects_empty_note_mentions_pending_overtime() -> None:
    assert '"official.projectsPendingNamed"' in DASHBOARD_TEMPLATE
    assert '"official.projectsPending"' in DASHBOARD_TEMPLATE
    assert "function pendingOfficialProjectsNote(json, sameDay)" in DASHBOARD_TEMPLATE
    assert DASHBOARD_TEMPLATE.index("OFFICIAL_OVERTIME_REQUESTS =") < DASHBOARD_TEMPLATE.index(
        "renderOfficial(json);"
    )

