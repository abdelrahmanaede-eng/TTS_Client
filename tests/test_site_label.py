"""Regression tests — the stored context is a recognised site name, never page text.

The dashboard shows ``chrome.exe · YouTube``. It must never show page text:
``chrome.exe · Q3 salaries.xlsx`` reveals what the employee was reading, and the
privacy notice promises no window titles are sent.

2026-12-10 readiness decision D1 / D8: the label is a name from
:data:`KNOWN_SITES` (or a meeting provider) found as one whole part of the
title. Anything else, including the start of the page title, a repository
name or a title with no separator, gives no label at all.
"""

from __future__ import annotations

import pytest

from time_tracker.core.meeting_detect import (
    KNOWN_SITES,
    MAX_LABEL_CHARS,
    context_label,
    site_label,
)


@pytest.mark.parametrize(
    ("title", "label"),
    [
        ("How to fix the build in 5 minutes - YouTube", "YouTube"),
        ("Inbox (3) - Gmail", "Gmail"),
        ("PROJ-123 Fix login - Jira", "Jira"),
        ("python - How to sort a dict - Stack Overflow", "Stack Overflow"),
        ("Quarterly numbers - Google Docs", "Google Docs"),
        ("Q3 salaries.xlsx - Google Sheets", "Google Sheets"),
        ("BUSSMA_TTS — Time Tracking System | Bussma", "Bussma"),
        ("GitHub - abdelrahmanaede-eng/HR-System", "GitHub"),
        ("WhatsApp Web", "WhatsApp Web"),
        ("inbox - gmail", "Gmail"),  # the list's spelling is sent, not the title's
    ],
)
def test_the_label_is_a_recognised_site(title: str, label: str) -> None:
    assert site_label(title) == label


@pytest.mark.parametrize(
    "title",
    [
        # Page text with no recognised site: nothing is sent.
        "Q3 salaries.xlsx",
        "Q3 salaries - Budget",
        "Commits · HR_Project_Ai",
        "abdelrahmanaede-eng/HR-System: HR Management System",
        "Pull requests · abdelrahmanaede-eng/HR-System",
        "إذاعة القران الكريم من القاهرة مباشر",
        "A very long page title that goes on and on and on and on",
        # A known name inside a part is not a whole part.
        "My YouTube notes",
    ],
)
def test_page_text_is_never_a_label(title: str) -> None:
    assert site_label(title) == ""


def test_every_known_site_fits_the_label_limit() -> None:
    assert all(len(name) <= MAX_LABEL_CHARS for name in KNOWN_SITES)


def test_a_title_with_nothing_usable_is_empty() -> None:
    assert site_label("New Tab") == ""
    assert site_label("") == ""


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
        "Failed to complete tunnel connection",
        "Aw, Snap!",
    ],
)
def test_an_error_page_is_not_a_site(title: str) -> None:
    """A dead page is not a destination — it must contribute no label."""
    assert site_label(title) == ""


def test_a_real_site_behind_an_error_word_survives() -> None:
    """The junk check is anchored to the whole title, not to a word in it."""
    assert site_label("Forbidden - YouTube") == "YouTube"
    assert site_label("404 - Wikipedia") == "Wikipedia"


def test_context_label_uses_the_site_label_for_browsers() -> None:
    assert context_label("chrome.exe", "Some video - YouTube - Google Chrome") == "YouTube"
    assert context_label("chrome.exe", "Q3 salaries.xlsx - Google Chrome") == ""


def test_context_label_still_hides_native_titles() -> None:
    assert context_label("code.exe", "main.py - timetracker - Visual Studio Code") == ""
