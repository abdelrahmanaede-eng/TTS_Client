"""Regression tests — a session block shows the apps that shared it.

The session log is a list of blocks, and every block carries one source: the app
that dominated it. So ``chrome.exe`` can hold 13 minutes of the day and never
appear as a row — its time sits inside a 47-minute ``Code.exe`` block, which
reads as if the whole block was the editor. That is what the user saw:

> «في سجل الجلسات والأنشطة مفيش اصلا chrome.exe»

``blockAppBreakdown()`` lists the other apps that were in the foreground inside
the block, computed from the Server's own ``app_blocks`` (no local data, no
extra request), and the renderer prints them under the source app.
"""

from __future__ import annotations

from time_tracker.reporting.dashboard_template import DASHBOARD_TEMPLATE


def _render_sessions_body() -> str:
    start = DASHBOARD_TEMPLATE.index("function blockAppBreakdown")
    end = DASHBOARD_TEMPLATE.index("/* =====================================================================", start)
    return DASHBOARD_TEMPLATE[start:end]


def test_the_breakdown_reads_the_servers_app_blocks() -> None:
    body = _render_sessions_body()
    assert "CURRENT_DATA.app_blocks" in body
    # The overlap is still an interval overlap; the spans now come from
    # blockSpan() so a payload that only carries percentages is compared in
    # percentage space instead of being silently skipped.
    assert "Math.min(span.e, target.e) - Math.max(span.s, target.s)" in body, (
        "expected an interval overlap"
    )


def test_the_source_app_is_not_repeated() -> None:
    body = _render_sessions_body()
    assert "b.app === excludeApp" in body


def test_only_work_blocks_get_a_breakdown() -> None:
    body = _render_sessions_body()
    assert "cat === 'work' || cat === 'worked' || cat === 'overtime'" in body


def test_sub_minute_noise_is_dropped() -> None:
    body = _render_sessions_body()
    assert ".filter(x => x.sec >= 30)" in body


def test_the_extra_line_is_styled() -> None:
    assert ".block-apps" in DASHBOARD_TEMPLATE
    assert "class=\"block-apps\"" in DASHBOARD_TEMPLATE
