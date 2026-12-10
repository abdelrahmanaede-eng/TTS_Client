"""Privacy notice version.

The accepted version is stored in the ``privacy_consent_accepted`` setting. When
the notice changes, bump :data:`PRIVACY_CONSENT_VERSION` so every employee reads
and accepts the new text before tracking starts again.

Version history:

* ``"1"`` — original notice.
* ``"2"`` — 2026-12-10 readiness decision D1: the app may send the title of the
  browser page the employee is on (never a URL or a page body) and the Server
  deletes those titles after 90 days. Decision 75 of 2026-12-11 kept the
  version at 2 — it was never released — and removed the site whitelist: the
  notice now names the page title itself as what is recorded.
"""

from __future__ import annotations

PRIVACY_CONSENT_VERSION = "2"


def consent_is_current(stored: str | None) -> bool:
    """True when the stored acceptance is for the current notice."""
    return str(stored or "").strip() == PRIVACY_CONSENT_VERSION
