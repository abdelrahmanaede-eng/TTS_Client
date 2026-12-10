"""Regression tests — the browser context is the page title itself.

The timeline has to answer *which* page, not only which site: ``chrome.exe ·
How to fix the build - YouTube`` says the employee was watching that video, and
``chrome.exe · Q3 salaries.xlsx`` says which spreadsheet was open.

Decision 75 (2026-12-11, product owner) replaced the 2026-12-10 whitelist
(D1 / D8): a label is no longer restricted to :data:`KNOWN_SITES`, and it is no
longer cut down to a site name. Any site is labelled, the whole title is kept,
and only the length is capped at :data:`MAX_CONTEXT_CHARS`.

The privacy notice carries the matching sentence — page titles are recorded —
because that is what the employee is now agreeing to.
"""

from __future__ import annotations

import pytest

from time_tracker.core.meeting_detect import (
    MAX_CONTEXT_CHARS,
    context_label,
    normalize_page_title,
)


@pytest.mark.parametrize(
    ("title", "label"),
    [
        ("How to fix the build in 5 minutes - YouTube", "How to fix the build in 5 minutes - YouTube"),
        ("Inbox (3) - Gmail", "Inbox (3) - Gmail"),
        ("PROJ-123 Fix login - Jira", "PROJ-123 Fix login - Jira"),
        ("Q3 salaries.xlsx - Google Sheets", "Q3 salaries.xlsx - Google Sheets"),
        ("Commits · HR_Project_Ai", "Commits · HR_Project_Ai"),
        ("Pull requests · abdelrahmanaede-eng/HR-System", "Pull requests · abdelrahmanaede-eng/HR-System"),
        ("إذاعة القران الكريم من القاهرة مباشر", "إذاعة القران الكريم من القاهرة مباشر"),
        ("A very long page title that goes on and on", "A very long page title that goes on and on"),
        ("My YouTube notes", "My YouTube notes"),
    ],
)
def test_the_whole_page_title_is_the_label(title: str, label: str) -> None:
    assert normalize_page_title(title) == label


def test_a_site_outside_any_list_is_still_labelled() -> None:
    """Decision 75: no whitelist. An internal tool or an unknown site is labelled."""
    assert normalize_page_title("Deploy run 412 - build.internal") == "Deploy run 412 - build.internal"


def test_the_browser_name_is_not_part_of_the_label() -> None:
    assert context_label("chrome.exe", "How to fix the build - YouTube - Google Chrome") == (
        "How to fix the build - YouTube"
    )
    assert context_label("msedge.exe", "Q3 salaries.xlsx - Microsoft Edge") == "Q3 salaries.xlsx"


def test_the_label_is_capped_and_the_cut_is_visible() -> None:
    label = normalize_page_title("x" * 500)
    assert len(label) == MAX_CONTEXT_CHARS
    assert label.endswith("…")


def test_a_title_with_nothing_usable_is_empty() -> None:
    assert normalize_page_title("New Tab") == ""
    assert normalize_page_title("") == ""


@pytest.mark.parametrize(
    "title",
    [
        "ERR_NGROK_6024",
        "ERR_CONNECTION_REFUSED",
        "404 Not Found",
        "502 Bad Gateway",
        "Privacy error",
        "Just a moment...",
        "This site can't be reached",
        "Aw, Snap!",
    ],
)
def test_an_error_page_is_not_a_destination(title: str) -> None:
    """A dead page says nothing about what the employee was doing."""
    assert normalize_page_title(title) == ""


def test_an_error_word_inside_a_real_title_survives() -> None:
    """The junk check is anchored to the whole title, not to a word in it."""
    assert normalize_page_title("Forbidden - YouTube") == "Forbidden - YouTube"
    assert normalize_page_title("404 - Wikipedia") == "404 - Wikipedia"


def test_a_meeting_still_wins_over_the_page_title() -> None:
    assert context_label("chrome.exe", "Meet - abc-defg-hij - Google Chrome") == "Google Meet"
    assert context_label("Zoom.exe", "Zoom Meeting") == "Zoom"


def test_a_native_app_title_is_still_never_stored() -> None:
    assert context_label("code.exe", "main.py - timetracker - Visual Studio Code") == ""
    assert context_label("WINWORD.EXE", "Q3 report.docx - Word") == ""
