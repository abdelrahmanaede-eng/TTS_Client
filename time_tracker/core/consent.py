"""Privacy notice version.

The accepted version is stored in the ``privacy_consent_accepted`` setting. When
the notice changes, bump :data:`PRIVACY_CONSENT_VERSION` so every employee reads
and accepts the new text before tracking starts again.

Version history:

* ``"1"`` — original notice.
* ``"2"`` — 2026-12-10 readiness decision D1: the app may send the name of a
  recognised site (never a page title) and the Server deletes those labels
  after 90 days.
"""

from __future__ import annotations

PRIVACY_CONSENT_VERSION = "2"


def consent_is_current(stored: str | None) -> bool:
    """True when the stored acceptance is for the current notice."""
    return str(stored or "").strip() == PRIVACY_CONSENT_VERSION
