"""The privacy notice is versioned: a changed notice is accepted again.

2026-12-10 readiness decision D1: the notice now says the app may send the name
of a recognised site (never a page title) and that the Server deletes those
labels after 90 days. An employee who accepted the older text must read and
accept the new one before tracking starts again.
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
def test_the_notice_names_site_labels_and_their_90_days(lang) -> None:
    tracked = t("consent_tracked_body", lang)
    never = t("consent_never_tracked_body", lang)
    assert "YouTube" in tracked
    assert "90" in tracked
    # The old promise that no window title is ever involved is now precise:
    # page titles are never sent, a recognised site name may be.
    assert "YouTube" not in never
