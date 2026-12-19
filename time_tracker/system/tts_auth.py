"""Authentication and per-Windows-user storage for the TTS server."""

from __future__ import annotations

import ctypes
import json
import logging
import os
import platform
import sys
import uuid
from ctypes import wintypes
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import Request

from time_tracker.core.config import get_app_dir
from time_tracker.system.http_safe import safe_api_urlopen as urlopen

logger = logging.getLogger(__name__)

_DEFAULT_TRACKER_API_BASE_URL = "https://apiv2.bussma.com"
#: Optional override for test environments (INT-005). Set before the app
#: starts; only absolute HTTPS URLs are accepted, so the production default
#: stands whenever the variable is missing or unsafe.  Ignored in the frozen
#: (installed) build: an environment variable must never be able to redirect
#: employee credentials to another server in production.
TRACKER_API_BASE_URL_OVERRIDE_ENV = "TTS_TRACKER_API_BASE_URL"


def _resolve_tracker_api_base_url() -> str:
    """Return the API base URL, honouring a safe HTTPS-only env override.

    The override is a development/test affordance only.  In the installed
    (frozen) build it is ignored so no local process or startup script can
    point the tracker at a different server and harvest sign-in credentials.
    """
    raw = (os.environ.get(TRACKER_API_BASE_URL_OVERRIDE_ENV) or "").strip().rstrip("/")
    if not raw:
        return _DEFAULT_TRACKER_API_BASE_URL
    if getattr(sys, "frozen", False):
        logger.warning(
            "Ignoring %s in the installed build: the API base URL is fixed to %s.",
            TRACKER_API_BASE_URL_OVERRIDE_ENV,
            _DEFAULT_TRACKER_API_BASE_URL,
        )
        return _DEFAULT_TRACKER_API_BASE_URL
    parts = urlsplit(raw)
    if parts.scheme != "https" or not parts.netloc or parts.username or parts.password:
        logger.warning(
            "Ignoring %s=%r: only an absolute https:// URL without embedded credentials is allowed.",
            TRACKER_API_BASE_URL_OVERRIDE_ENV,
            raw,
        )
        return _DEFAULT_TRACKER_API_BASE_URL
    logger.warning(
        "TTS API base URL overridden to %s via %s (test environment).",
        raw,
        TRACKER_API_BASE_URL_OVERRIDE_ENV,
    )
    return raw


TRACKER_API_BASE_URL = _resolve_tracker_api_base_url()
TRACKER_AUTH_TIMEOUT_SECONDS = 10
_CREDENTIALS_FILE = "tracker_device_auth.bin"


class TrackerCredentialStoreError(RuntimeError):
    """Raised when the device credentials cannot be safely persisted."""


class TrackerAuthError(RuntimeError):
    def __init__(self, status_code: int | None, code: str, message: str) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message

    @property
    def is_temporary(self) -> bool:
        return self.status_code is None or self.status_code == 429 or self.status_code >= 500


@dataclass(frozen=True)
class TrackerAuthProfile:
    tenant: str
    email: str
    device_id: str
    device_token: str = ""
    server_url: str = TRACKER_API_BASE_URL

    @classmethod
    def new(cls) -> TrackerAuthProfile:
        return cls("", "", str(uuid.uuid4()))


@dataclass(frozen=True)
class TrackerAuthSession:
    profile: TrackerAuthProfile
    access_token: str
    expiry_date: str | None
    user_id: str | None
    username: str | None
    email: str | None = None
    #: The Server answered the login but refuses every tracker route until the
    #: password is changed in the phone app (``isPasswordChanged: false``,
    #: INT-018). Signing in "successfully" into a tracker that cannot do
    #: anything is what made this look like a broken application.
    password_change_required: bool = False


class _DataBlob(ctypes.Structure):
    _fields_ = [
        ("cbData", wintypes.DWORD),
        ("pbData", ctypes.POINTER(ctypes.c_byte)),
    ]


def _dpapi() -> tuple[Any, Any]:
    if os.name != "nt":
        raise TrackerCredentialStoreError("Windows DPAPI is required to store tracker credentials.")
    return (
        ctypes.WinDLL("crypt32", use_last_error=True),
        ctypes.WinDLL("kernel32", use_last_error=True),
    )


def _protect(plaintext: bytes) -> bytes:
    crypt32, kernel32 = _dpapi()
    buffer = ctypes.create_string_buffer(plaintext, len(plaintext))
    blob_in = _DataBlob(len(plaintext), ctypes.cast(buffer, ctypes.POINTER(ctypes.c_byte)))
    blob_out = _DataBlob()
    if not crypt32.CryptProtectData(
        ctypes.byref(blob_in),
        "BUSSMA TTS device credentials",
        None,
        None,
        None,
        0x01,  # CRYPTPROTECT_UI_FORBIDDEN: never show a UI prompt
        ctypes.byref(blob_out),
    ):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        return ctypes.string_at(blob_out.pbData, blob_out.cbData)
    finally:
        kernel32.LocalFree(blob_out.pbData)


def _unprotect(ciphertext: bytes) -> bytes:
    crypt32, kernel32 = _dpapi()
    buffer = ctypes.create_string_buffer(ciphertext, len(ciphertext))
    blob_in = _DataBlob(len(ciphertext), ctypes.cast(buffer, ctypes.POINTER(ctypes.c_byte)))
    blob_out = _DataBlob()
    if not crypt32.CryptUnprotectData(
        ctypes.byref(blob_in),
        None,
        None,
        None,
        None,
        0,
        ctypes.byref(blob_out),
    ):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        return ctypes.string_at(blob_out.pbData, blob_out.cbData)
    finally:
        kernel32.LocalFree(blob_out.pbData)


def credentials_path() -> Path:
    return get_app_dir() / _CREDENTIALS_FILE


def validate_server_url(server_url: str) -> str:
    """Return a cleaned absolute HTTPS server URL or raise ``ValueError``.

    Shared by sign-in, profile storage and every request path so a stored or
    typed ``http://`` address can never receive credentials or bearer tokens.
    """
    cleaned = (server_url or "").strip()
    try:
        parts = urlsplit(cleaned)
        valid = (
            parts.scheme.lower() == "https"
            and bool(parts.hostname)
            and not parts.username
            and not parts.password
            and not parts.query
            and not parts.fragment
            and not any(char.isspace() for char in cleaned)
        )
        parts.port
    except ValueError:
        valid = False
    if not valid:
        raise ValueError("Enter a valid HTTPS server URL.")
    return cleaned.rstrip("/")


def save_profile(profile: TrackerAuthProfile) -> Path:
    """Encrypt the server and device profile with the current user's DPAPI key."""
    if not profile.device_id.strip():
        raise ValueError("A device id is required.")
    server_url = validate_server_url(profile.server_url)
    data = json.dumps(
        {
            "tenant": profile.tenant.strip(),
            "email": profile.email.strip(),
            "device_id": profile.device_id.strip(),
            "device_token": profile.device_token.strip(),
            "server_url": server_url,
        },
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode("utf-8")
    try:
        encrypted = _protect(data)
        path = credentials_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(encrypted)
        return path
    except (OSError, UnicodeError, TrackerCredentialStoreError) as exc:
        raise TrackerCredentialStoreError("Could not securely save the TTS device credentials.") from exc


def load_profile() -> TrackerAuthProfile | None:
    """Load the encrypted profile; return None when this Windows user has not signed in."""
    path = credentials_path()
    if not path.exists():
        return None
    try:
        data = json.loads(_unprotect(path.read_bytes()).decode("utf-8"))
        if not isinstance(data, dict):
            raise ValueError("Stored tracker profile is not an object.")
        values = (
            data.get("tenant", ""),
            data.get("email", ""),
            data.get("device_id", ""),
            data.get("device_token", ""),
            data.get("server_url", TRACKER_API_BASE_URL),
        )
        if not all(isinstance(value, str) for value in values):
            raise ValueError("Stored tracker profile contains invalid values.")
        profile = TrackerAuthProfile(
            tenant=values[0],
            email=values[1],
            device_id=values[2],
            device_token=values[3],
            server_url=validate_server_url(values[4]),
        )
        if not profile.device_id.strip():
            raise ValueError("Stored tracker profile has no device id.")
        return profile
    except (OSError, UnicodeError, ValueError, json.JSONDecodeError, TrackerCredentialStoreError) as exc:
        logger.warning("Stored TTS credentials could not be read; asking the employee to sign in again: %s", exc)
        return None


def clear_profile() -> bool:
    """Forget the device login but remember where it signed in.

    Signing out used to delete the whole profile, so the server address went with
    it: the next sign-in pointed at production again and an employee on a custom
    server had to type the address (and the company) every time (bug F6, E2E
    2026-12-11).

    The device token is the credential the Server revokes, so it is what gets
    dropped — an empty token is already what a revoked device leaves behind, and
    it is what makes the next launch ask for the password. The address, the
    company and the email stay so the sign-in dialog is pre-filled.

    Returns whether there was a device login to forget.
    """
    profile = load_profile()
    if profile is None or not profile.device_token:
        return False
    save_profile(replace(profile, device_token=""))
    return True


def device_name() -> str:
    return platform.node()[:200] or "Windows desktop"


class TrackerAuthClient:
    def __init__(
        self,
        base_url: str = TRACKER_API_BASE_URL,
        timeout: int = TRACKER_AUTH_TIMEOUT_SECONDS,
    ) -> None:
        try:
            server_url = validate_server_url(base_url)
        except ValueError as exc:
            raise TrackerAuthError(
                400,
                "tracker.server_url_invalid",
                "Enter a valid HTTPS server URL.",
            ) from exc
        self.base_url = server_url
        self.timeout = timeout

    def login(self, profile: TrackerAuthProfile, password: str) -> TrackerAuthSession:
        if not profile.tenant.strip() or not profile.email.strip() or not password:
            raise ValueError("Tenant, email, and password are required.")
        payload = self._post(
            "/api/tracker/auth/login",
            profile.tenant,
            {
                "email": profile.email.strip(),
                "password": password,
                "deviceId": profile.device_id,
                "deviceName": device_name(),
            },
        )
        return self._session(payload, profile)

    def refresh(self, profile: TrackerAuthProfile) -> TrackerAuthSession:
        if not profile.device_token:
            raise ValueError("A device token is required to refresh the tracker login.")
        payload = self._post(
            "/api/tracker/auth/token",
            profile.tenant,
            {"deviceId": profile.device_id, "deviceToken": profile.device_token},
        )
        return self._session(payload, profile)

    def logout(self, profile: TrackerAuthProfile) -> None:
        if not profile.device_token:
            raise ValueError("A device token is required to log out of the tracker.")
        self._post(
            "/api/tracker/auth/logout",
            profile.tenant,
            {"deviceId": profile.device_id, "deviceToken": profile.device_token},
            allow_empty=True,
        )

    def _post(
        self,
        route: str,
        tenant: str,
        payload: dict[str, str],
        *,
        allow_empty: bool = False,
    ) -> dict[str, Any]:
        request = Request(
            self.base_url + route,
            data=json.dumps(payload).encode("utf-8"),
            headers={
                "Accept": "application/json",
                "Content-Type": "application/json",
                "X-Tenant": tenant.strip(),
            },
            method="POST",
        )
        try:
            with urlopen(request, timeout=self.timeout) as response:
                body = response.read()
        except HTTPError as exc:
            try:
                error_body = json.loads(exc.read().decode("utf-8"))
            except (UnicodeError, json.JSONDecodeError):
                error_body = {}
            code, message = problem_details(error_body)
            raise TrackerAuthError(exc.code, code, message) from exc
        except (URLError, TimeoutError, OSError) as exc:
            raise TrackerAuthError(None, "network_error", str(exc) or "The ERP server is unavailable.") from exc

        if not body and allow_empty:
            return {}
        try:
            result = json.loads(body.decode("utf-8"))
        except (UnicodeError, json.JSONDecodeError) as exc:
            raise TrackerAuthError(200, "invalid_response", "The ERP server returned an invalid response.") from exc
        if not isinstance(result, dict):
            raise TrackerAuthError(200, "invalid_response", "The ERP server returned an invalid response.")
        return result

    @staticmethod
    def _session(payload: dict[str, Any], profile: TrackerAuthProfile) -> TrackerAuthSession:
        login = payload.get("login")
        if not isinstance(login, dict):
            raise TrackerAuthError(200, "invalid_response", "The ERP server returned an incomplete login response.")
        access_token = login.get("token")
        device_token = payload.get("deviceToken", profile.device_token)
        if not isinstance(access_token, str) or not access_token or not isinstance(device_token, str) or not device_token:
            raise TrackerAuthError(200, "invalid_response", "The ERP server returned an incomplete login response.")
        updated_profile = TrackerAuthProfile(
            tenant=str(payload.get("tenantIdentifier") or profile.tenant).strip(),
            email=profile.email.strip(),
            device_id=profile.device_id,
            device_token=device_token,
            server_url=profile.server_url,
        )
        user_id = login.get("userId")
        username = login.get("username")
        email = login.get("email")
        # INT-018: an account that still uses its temporary password signs in
        # fine and is then refused with 403 on every route. The Server says so
        # in the login reply; reading it lets the Desktop explain the refusal
        # instead of looking broken.
        password_change_required = _password_change_required(payload, login)
        return TrackerAuthSession(
            profile=updated_profile,
            access_token=access_token,
            expiry_date=login.get("expiryDate") if isinstance(login.get("expiryDate"), str) else None,
            user_id=str(user_id) if user_id is not None else None,
            username=str(username) if username is not None else None,
            email=email if isinstance(email, str) else None,
            password_change_required=password_change_required,
        )


def _password_change_required(payload: dict[str, Any], login: dict[str, Any]) -> bool:
    """Does this account still use its temporary password (INT-018)?

    The Server answers the login, then refuses every tracker route with 403
    until the password is changed in the phone app. It flags that in the login
    reply as ``isPasswordChanged: false``; the field is read at the root of the
    response and inside ``login`` because the contract puts it at the root and
    a wrapper would not be surprising. A Server that omits it keeps the old
    behaviour (``False``): an unknown flag must never block a sign-in.
    """
    for source in (payload, login):
        value = source.get("isPasswordChanged")
        if isinstance(value, bool):
            return not value
        if isinstance(value, str) and value.strip().casefold() in {"true", "false"}:
            return value.strip().casefold() == "false"
    return False


def problem_details(data: Any) -> tuple[str, str]:
    if not isinstance(data, dict):
        return "http_error", "The ERP server rejected the request."
    extensions = data.get("extensions")
    error = data.get("error")
    candidates = [data, extensions, error]
    code = ""
    message = ""
    for candidate in candidates:
        if not isinstance(candidate, dict):
            continue
        if not code:
            value = candidate.get("code") or candidate.get("errorCode")
            if isinstance(value, str):
                code = value
        if not message:
            value = candidate.get("detail") or candidate.get("message") or candidate.get("title")
            if isinstance(value, str):
                message = value
    # An ASP.NET model-state rejection answers with a generic title ("One or
    # more validation errors occurred.") and puts the only useful part in
    # ``errors``: the field and why it was refused. Without this the Desktop
    # logged a 400 that named nothing — which is how a clock-out missing
    # ``userId`` stayed invisible for days (DECISIONS §64).
    details = _validation_errors(data)
    if details:
        message = details
    return code or "http_error", message or "The ERP server rejected the request."


def _validation_errors(data: dict) -> str:
    """Flatten a ``ValidationProblemDetails.errors`` map into one line."""
    errors = data.get("errors")
    if not isinstance(errors, dict) or not errors:
        return ""
    parts: list[str] = []
    for field, messages in list(errors.items())[:4]:
        if isinstance(messages, (list, tuple)):
            text = "; ".join(str(item) for item in list(messages)[:2])
        else:
            text = str(messages)
        text = text.strip()
        if not text:
            continue
        parts.append(f"{field}: {text}" if field else text)
    return " | ".join(parts)
