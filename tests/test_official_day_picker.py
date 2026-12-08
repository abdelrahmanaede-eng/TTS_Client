"""Regression tests — the Official tab's daily strip must open the clicked day.

The Summary tab's 14-day trend has always been a day picker: every column calls
``selectDay(key)``. The Official tab renders its own strip from the Server's
``trend`` rows, and that one was built without any handler — clicking a column
did nothing, so the tab read as a static picture and the only way to change the
day was the date controls at the top.

``selectDay`` already refetches the Official payload when
``ACTIVE_VIEW === 'official'``, so wiring the columns is all that is needed.
"""

from __future__ import annotations

from time_tracker.reporting.dashboard_template import DASHBOARD_TEMPLATE


def _official_trend_body() -> str:
    start = DASHBOARD_TEMPLATE.index("function renderOfficialTrend")
    end = DASHBOARD_TEMPLATE.index("function renderOfficialBreakdown")
    return DASHBOARD_TEMPLATE[start:end]


def test_official_trend_columns_call_select_day() -> None:
    body = _official_trend_body()
    assert "selectDay(row.date)" in body
    assert "addEventListener('click', open)" in body


def test_official_trend_columns_are_keyboard_reachable() -> None:
    body = _official_trend_body()
    assert "col.setAttribute('role', 'button')" in body
    assert "col.setAttribute('tabindex', '0')" in body
    assert "ev.key === 'Enter'" in body


def test_official_trend_columns_advertise_the_click() -> None:
    body = _official_trend_body()
    assert "tip.clickDay" in body
    # The strip used to be styled as a static chart.
    assert ".official-col { cursor: default; }" not in DASHBOARD_TEMPLATE
    assert ".official-col { cursor: pointer; }" in DASHBOARD_TEMPLATE
