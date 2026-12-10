"""Clock times are 12-hour with a suffix, everywhere a person reads them.

``16:00`` is a timesheet; ``4:00 PM`` is a day. The app used to print ``%H:%M``
in the dashboard, the tray, the banner and the working-hours label, and every
reader had to subtract twelve in their head. These tests pin the one helper they
all go through, and pin the two places that used to format on their own.
"""

from __future__ import annotations

from datetime import datetime

import pytest

from time_tracker.localization.clock import fmt_clock, fmt_clock_hour


@pytest.mark.parametrize(
    ("hour", "minute", "expected"),
    [
        (0, 0, "12:00 AM"),   # midnight is 12, not 0
        (1, 5, "1:05 AM"),
        (11, 59, "11:59 AM"),
        (12, 0, "12:00 PM"),  # noon is 12, not 0
        (13, 0, "1:00 PM"),
        (16, 30, "4:30 PM"),
        (17, 0, "5:00 PM"),
        (23, 59, "11:59 PM"),
    ],
)
def test_an_hour_reads_the_way_people_say_it(hour: int, minute: int, expected: str) -> None:
    assert fmt_clock(datetime(2026, 12, 11, hour, minute)) == expected


def test_seconds_are_opt_in() -> None:
    moment = datetime(2026, 12, 11, 16, 5, 9)
    assert fmt_clock(moment) == "4:05 PM"
    assert fmt_clock(moment, seconds=True) == "4:05:09 PM"


def test_arabic_uses_the_suffix_an_egyptian_reader_expects() -> None:
    assert fmt_clock(datetime(2026, 12, 11, 9, 30), "ar") == "9:30 ص"
    assert fmt_clock(datetime(2026, 12, 11, 16, 0), "ar") == "4:00 م"
    assert fmt_clock(datetime(2026, 12, 11, 0, 0), "ar") == "12:00 ص"


def test_an_unknown_language_falls_back_to_english() -> None:
    assert fmt_clock(datetime(2026, 12, 11, 16, 0), "fr") == "4:00 PM"
    assert fmt_clock(datetime(2026, 12, 11, 16, 0), None) == "4:00 PM"


@pytest.mark.parametrize(
    ("hour", "expected"),
    [(0, "12 AM"), (1, "1 AM"), (11, "11 AM"), (12, "12 PM"), (13, "1 PM"), (23, "11 PM")],
)
def test_an_axis_tick_names_the_hour_without_the_minutes(hour: int, expected: str) -> None:
    assert fmt_clock_hour(hour) == expected


def test_an_out_of_range_hour_wraps_instead_of_crashing() -> None:
    assert fmt_clock_hour(24) == "12 AM"
    assert fmt_clock_hour(-1) == "11 PM"


def test_the_working_hours_label_is_twelve_hour_too() -> None:
    """``13:00-17:00`` became ``1:00 PM-5:00 PM`` (see test_overtime_policy)."""
    from time_tracker.core.overtime_policy import window_label

    start = datetime(2026, 12, 11, 13, 0, tzinfo=None)
    end = datetime(2026, 12, 11, 17, 0, tzinfo=None)

    class _Plan:
        time_zone_id = None

    assert window_label(None, start, end) == "1:00 PM-5:00 PM"
    assert window_label(None, start, end, "ar") == "1:00 م-5:00 م"


def test_no_display_code_still_prints_a_24_hour_clock() -> None:
    """The formatter is the only door: nothing user-facing calls %H:%M itself.

    Logs, API payloads and database stamps keep 24 hours on purpose — a log line
    read at 2 AM must not be ambiguous — so only the display modules are checked.
    """
    from pathlib import Path

    root = Path(__file__).resolve().parent.parent
    display_files = [
        root / "time_tracker" / "reporting" / "visualizer.py",
        root / "time_tracker" / "ui" / "banner.py",
        root / "time_tracker" / "ui" / "tray.py",
        root / "time_tracker" / "core" / "overtime_policy.py",
    ]
    offenders = []
    for path in display_files:
        lines = path.read_text(encoding="utf-8").splitlines()
        for number, line in enumerate(lines, 1):
            if '"%H:%M"' not in line:
                continue
            # A log record is not a display: keep it in 24 hours. The call can
            # span several lines, so look back over the argument list.
            context = " ".join(lines[max(0, number - 4):number])
            if "logger." in context or "logging." in context:
                continue
            offenders.append(f"{path.name}:{number}: {line.strip()}")
    assert not offenders, "use fmt_clock instead:\n" + "\n".join(offenders)


def test_the_dashboard_formats_through_its_own_helper() -> None:
    from time_tracker.reporting.dashboard_template import DASHBOARD_TEMPLATE

    assert "function fmtClock(" in DASHBOARD_TEMPLATE
    assert "fmtClockHour(" in DASHBOARD_TEMPLATE
    # The old inline formatting is gone from every render path.
    assert "pad2(d.getHours())" not in DASHBOARD_TEMPLATE
    assert "pad2(i) + ':00'" not in DASHBOARD_TEMPLATE
    assert "pad2(new Date(time).getHours())" not in DASHBOARD_TEMPLATE
