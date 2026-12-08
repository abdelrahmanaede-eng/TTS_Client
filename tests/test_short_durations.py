"""Regression tests — a real slice of time is never shown as zero.

The Server formats durations to whole hours and minutes, so a 40-second Chrome
visit arrives as ``active_seconds: 40`` with ``formatted: "0h 00m"``. The apps
card printed the Server's string verbatim, so the row read ``0 س 00 د`` — the
time was there, but it looked as if Chrome had never been used:

> «لو فتح 40 ثانية chrome بلاقيها بتتعرض في ال server ب 0»

Anything between one second and one minute now rounds up to a minute. A genuine
zero stays zero: an empty block is not a minute of work.
"""

from __future__ import annotations

from time_tracker.reporting.dashboard_template import DASHBOARD_TEMPLATE


def _fn_body(name: str) -> str:
    start = DASHBOARD_TEMPLATE.index("function " + name)
    end = DASHBOARD_TEMPLATE.index("\n}", start) + 2
    return DASHBOARD_TEMPLATE[start:end]


def test_a_sub_minute_duration_rounds_up_to_a_minute() -> None:
    body = _fn_body("fmtShortDur")
    assert "sec > 0 && sec < 60" in body, "expected the sub-minute window"
    assert "fmtDur('0h 01m')" in body, "expected one minute, not the Server's 0h 00m"


def test_the_apps_card_uses_seconds_not_the_server_string() -> None:
    """``formatted`` is hours+minutes only, so it cannot describe 40 seconds."""
    # The row is a rolled-up executable now, so its string is rebuilt from the
    # grouped seconds instead of the Server's per-tab ``formatted``.
    assert "fmtShortDur(row.active_seconds, hmString(row.active_seconds))" in DASHBOARD_TEMPLATE


def test_a_session_row_uses_its_minutes() -> None:
    assert "fmtShortDur(Number(s.duration_min) * 60, s.duration_formatted)" in DASHBOARD_TEMPLATE


def test_the_official_breakdown_rounds_a_fractional_minute() -> None:
    """40 seconds is 0.67 minutes — the breakdown used to print it as zero."""
    assert "return fmtShortDur(value * 60, hoursToHM(value / 60));" in DASHBOARD_TEMPLATE


def test_second_tooltips_round_up_through_one_helper() -> None:
    body = _fn_body("fmtSecs")
    assert "sec <= 0" in body, "an empty block must stay zero"
    assert "Math.max(1, Math.round(sec / 60))" in body
    assert "Math.round(Number(b.duration_sec || 0) / 60)" not in DASHBOARD_TEMPLATE, (
        "a block tooltip still truncates to zero"
    )


def test_the_apps_card_no_longer_prints_the_raw_server_string() -> None:
    assert "esc(fmtDur(item.formatted))" not in DASHBOARD_TEMPLATE


def test_the_python_formatter_matches_the_server_rule() -> None:
    """The tray, the dashboard and the Server must never disagree by a minute.

    ``format_duration_hm`` used to round, so 90 seconds read ``0h 02m`` in the
    tray and ``0h 01m`` on the dashboard (which prints the Server's string), and
    5 seconds still read ``0h 00m`` — the zero this whole file is about.
    """
    from time_tracker.core.calculator import format_duration_hm

    assert format_duration_hm(0) == "0h 00m"  # nothing happened
    assert format_duration_hm(5) == "0h 01m"  # something did
    assert format_duration_hm(59) == "0h 01m"
    assert format_duration_hm(90) == "0h 01m"  # truncated, like the Server
    assert format_duration_hm(3599) == "0h 59m"
    assert format_duration_hm(3600) == "1h 00m"
    assert format_duration_hm(5 * 3600 + 20 * 60) == "5h 20m"


def test_a_slice_inside_a_block_uses_seconds_below_a_minute() -> None:
    """Parts must not sum to more than the block they sit in."""
    body = _fn_body("fmtSlice")
    assert "sec < 60" in body
    assert "t('unit.sec')" in body
    assert "fmtSlice(x.sec)" in DASHBOARD_TEMPLATE
