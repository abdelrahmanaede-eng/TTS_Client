"""Redirect-safe HTTPS openers for the tracker's outbound HTTP calls.

``urllib.request`` follows HTTP redirects by default and copies every request
header -- including ``Authorization`` and ``X-Tenant`` -- to the redirect
target, even on another host or over cleartext HTTP.  A misconfigured or
compromised Server (or a custom ``server_url``) could therefore redirect one
request and receive the employee's bearer token.

The openers here install a redirect handler that refuses:

* any redirect that leaves HTTPS (no downgrade to cleartext), and
* for API calls, any redirect to a different host.

GitHub release downloads legitimately redirect from ``github.com`` to
``objects.githubusercontent.com``; those use :func:`safe_https_urlopen`, which
allows cross-host redirects as long as every hop stays HTTPS.
"""

from __future__ import annotations

import urllib.error
import urllib.parse
import urllib.request


class UnsafeRedirectError(urllib.error.URLError):
    """Raised when a redirect would downgrade to HTTP or leave the host."""


class _RedirectGuard(urllib.request.HTTPRedirectHandler):
    allow_cross_host = False

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: D401
        target = urllib.parse.urljoin(req.full_url, newurl)
        old = urllib.parse.urlsplit(req.full_url)
        new = urllib.parse.urlsplit(target)
        if new.scheme.lower() != "https":
            raise UnsafeRedirectError(f"Refused redirect to a non-HTTPS URL: {target}")
        if not self.allow_cross_host:
            if (new.hostname or "").lower() != (old.hostname or "").lower():
                raise UnsafeRedirectError(
                    f"Refused cross-host redirect: {old.hostname} -> {new.hostname}"
                )
        return super().redirect_request(req, fp, code, msg, headers, newurl)


class SameHostRedirectGuard(_RedirectGuard):
    allow_cross_host = False


class HttpsOnlyRedirectGuard(_RedirectGuard):
    allow_cross_host = True


_SAME_HOST_OPENER = urllib.request.build_opener(SameHostRedirectGuard())
_HTTPS_ONLY_OPENER = urllib.request.build_opener(HttpsOnlyRedirectGuard())


def _require_https(request_or_url: object) -> str:
    url = request_or_url.full_url if isinstance(request_or_url, urllib.request.Request) else str(request_or_url)
    parts = urllib.parse.urlsplit(url)
    if parts.scheme.lower() != "https" or not parts.hostname:
        raise UnsafeRedirectError(f"Refusing non-HTTPS request URL: {url}")
    return url


def safe_api_urlopen(request: urllib.request.Request, timeout: float = 10):
    """Open a tracker API request: HTTPS only, same-host redirects only."""
    _require_https(request)
    return _SAME_HOST_OPENER.open(request, timeout=timeout)


def safe_https_urlopen(request: urllib.request.Request, timeout: float = 10):
    """Open a public HTTPS download/manifest request: every redirect hop must be HTTPS."""
    _require_https(request)
    return _HTTPS_ONLY_OPENER.open(request, timeout=timeout)
