"""Regression tests — the stored context is a site label, not a page title.

The dashboard shows ``chrome.exe · YouTube``. What it must never show is the
whole page title: ``chrome.exe · How to fix the build in 5 minutes - YouTube``
is unreadable in a table cell, and it also splits one site into dozens of
Segments a day (every video, every email would be its own row).

So ``context_label`` keeps the *site*: the trailing segment most sites append to
their own title. When that segment is not name-shaped (``Commits · owner/repo``)
the leading one is used, and a title with no separator is trimmed at a word
break. The Server's 80-character column limit is untouched; the product limit is
:data:`MAX_LABEL_CHARS` for a multi-word label and
:data:`MAX_SINGLE_TOKEN_CHARS` for a one-word name.
"""

from __future__ import annotations

import pytest

from time_tracker.core.meeting_detect import (
    MAX_LABEL_CHARS,
    MAX_SINGLE_TOKEN_CHARS,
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
        ("BUSSMA_TTS — Time Tracking System | Bussma", "Bussma"),
        ("Commits · HR_Project_Ai", "HR_Project_Ai"),
        ("WhatsApp Web", "WhatsApp Web"),
        ("إذاعة القران الكريم من القاهرة مباشر", "إذاعة القران الكريم"),
    ],
)
def test_the_label_is_the_site_not_the_page(title: str, label: str) -> None:
    assert site_label(title) == label


@pytest.mark.parametrize(
    "title",
    [
        # The shape GitHub puts in the tab: ``owner/repo: description``.
        "abdelrahmanaede-eng/HR-System: HR Management System",
        "abdelrahmanaede-eng/HR-System",
        "Commits · abdelrahmanaede-eng/HR-System",
        "Pull requests · abdelrahmanaede-eng/HR-System",
        "GitHub - abdelrahmanaede-eng/HR-System",
    ],
)
def test_a_repository_name_is_never_cut_in_the_middle(title: str) -> None:
    """A live run stored ``abdelrahmanaede-eng/HR-…`` — a name nobody can read.

    The 24-character product limit fell inside the slug, so the Server received a
    truncated word: not a site, not a name, and impossible to search for. A
    one-word label is now kept whole up to :data:`MAX_SINGLE_TOKEN_CHARS`.
    """
    label = site_label(title)
    assert label == "abdelrahmanaede-eng/HR-System"
    assert "…" not in label


@pytest.mark.parametrize(
    "title",
    [
        "averylongorganizationname/HR-System-Extra-Long",  # slug over the ceiling
        "internationalizationconfiguration another word",  # first word too long
        "x" * (MAX_SINGLE_TOKEN_CHARS + 1),
    ],
)
def test_a_name_that_does_not_fit_is_dropped_not_shortened(title: str) -> None:
    """No label beats a label that is half a word."""
    assert site_label(title) == ""


def test_label_is_short() -> None:
    label = site_label("A very long page title that goes on and on and on and on")
    assert len(label) <= MAX_LABEL_CHARS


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
    """A dead page is not a destination — it must contribute no label.

    A live run stored ``ERR_NGROK_6024`` as the site name, so the dashboard
    showed ``chrome.exe · ERR_NGROK_6024``: a row that means nothing to the
    reader and one extra Segment for the same browsing stretch.
    """
    assert site_label(title) == ""


def test_a_real_site_behind_an_error_word_survives() -> None:
    """The junk check is anchored to the whole title, not to a word in it."""
    assert site_label("Forbidden - YouTube") == "YouTube"
    assert site_label("404 - Wikipedia") == "Wikipedia"


def test_context_label_uses_the_site_label_for_browsers() -> None:
    assert context_label("chrome.exe", "Some video - YouTube - Google Chrome") == "YouTube"


def test_context_label_still_hides_native_titles() -> None:
    assert context_label("code.exe", "main.py - timetracker - Visual Studio Code") == ""
