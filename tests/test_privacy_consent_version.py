"""The privacy notice is versioned: a changed notice is accepted again.

Decision 75 (2026-12-11): the notice says the app records the browser page title
(capped at 80 characters) and that the Server deletes those titles after 90 days.
An employee who accepted the older text must read and accept the new one before
tracking starts again.
"""

from __future__ import annotations

import pytest

from time_tracker.core.consent import PRIVACY_CONSENT_VERSION, consent_is_current
from time_tracker.localization.i18n import t


@pytest.mark.parametrize("stored", [None, "", "1", "0", "garbage"])
def test_an_older_or_missing_consent_must_be_accepted_again(stored) -> None:
    assert consent_is_current(stored) is False


def test_the_current_version_is_accepted() -> None:
    assert consent_is_current(PRIVACY_CONSENT_VERSION) is True
    assert PRIVACY_CONSENT_VERSION != "1"


@pytest.mark.parametrize("lang", ["en", "ar"])
def test_the_notice_names_the_page_title_and_its_90_days(lang) -> None:
    tracked = t("consent_tracked_body", lang)
    never = t("consent_never_tracked_body", lang)
    assert "90" in tracked
    # Decision 75: the browser page title is what is recorded, and the notice has
    # to say so in as many words in both languages.
    words = ("page", "title") if lang == "en" else ("الصفحة", "عنوان")
    assert all(word in tracked for word in words)
    # The never-list must not contradict the tracked list any more: the old
    # sentence claimed page titles were never recorded at all.
    if lang == "en":
        assert "page and window titles" not in never.lower()
    else:
        assert "عناوين صفحات" not in never
