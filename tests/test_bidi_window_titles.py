"""Regression tests — a window title wrapped in bidi controls still gets cleaned.

On an RTL Windows locale the shell hands us the Chrome window title inside a
directional embedding: ``"\u202a<title> - Google Chrome\u202c"``. Those controls
are not whitespace, so they survived the whitespace normaliser and defeated both
anchored regexes in :mod:`time_tracker.core.meeting_detect`:

* the browser suffix is matched with ``$`` → ``… Chrome\u202c`` did not match, so
  the label kept a literal `` - Google Chrome``;
* the unread counter is matched with ``^`` → ``\u202a(31) Radio`` did not match,
  so the counter stayed in the label and in the 80-character budget.

The label also ended up in the dashboard with stray invisible characters.
"""

from __future__ import annotations

from time_tracker.core.meeting_detect import context_label, split_browser_title


def test_browser_suffix_is_removed_through_a_bidi_wrapper() -> None:
    title = "\u202aBUSSMA_TTS — Time Tracking System | Bussma - Google Chrome\u202c"
    assert split_browser_title(title) == (
        "BUSSMA_TTS — Time Tracking System | Bussma",
        "Google Chrome",
    )


def test_unread_counter_is_removed_through_a_bidi_wrapper() -> None:
    # Decision 75: the page title itself is the label — counter and bidi marks go,
    # the rest stays, so the timeline can say which page was open.
    title = "\u202b(31) بث مباشر - YouTube\u202c"
    assert context_label("chrome.exe", title) == "بث مباشر - YouTube"


def test_label_carries_no_invisible_controls() -> None:
    title = "\u202aCommits · HR_Project_Ai | GitHub - Google Chrome\u202c"
    label = context_label("chrome.exe", title)
    assert label == "Commits · HR_Project_Ai | GitHub"
    assert not any(0x200B <= ord(ch) <= 0x200F or 0x202A <= ord(ch) <= 0x202E for ch in label)


def test_meeting_detection_still_works_through_the_wrapper() -> None:
    assert context_label("chrome.exe", "\u202aMeet - abc-defg-hij - Google Chrome\u202c") == "Google Meet"
