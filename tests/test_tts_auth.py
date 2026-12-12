from __future__ import annotations

import io
import json
from urllib.error import HTTPError

import pytest

from time_tracker.localization.i18n import t
from time_tracker.system import tts_auth


class _Response:
    def __init__(self, value: dict[str, object]) -> None:
        self._body = json.dumps(value).encode("utf-8")

    def __enter__(self) -> _Response:
        return self

    def __exit__(self, *_args: object) -> None:
        return None

    def read(self) -> bytes:
        return self._body


class _EmptyResponse:
    def __enter__(self) -> _EmptyResponse:
        return self

    def __exit__(self, *_args: object) -> None:
        return None

    def read(self) -> bytes:
        return b""


def test_login_sends_tenant_and_credentials_to_tracker_endpoint(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, object] = {}

    def fake_urlopen(request: object, timeout: int) -> _Response:
        captured["request"] = request
        captured["timeout"] = timeout
        return _Response(
            {
                "deviceToken": "device-token",
                "tenantIdentifier": "bussma",
                "login": {
                    "token": "access-token",
                    "expiryDate": "2026-11-27T00:00:00Z",
                    "userId": "employee-1",
                    "username": "Employee One",
                    "email": "employee@example.com",
                },
            }
        )

    monkeypatch.setattr(tts_auth, "urlopen", fake_urlopen)
    profile = tts_auth.TrackerAuthProfile("bussma", "employee@example.com", "device-id")

    session = tts_auth.TrackerAuthClient().login(profile, "secret-password")

    request = captured["request"]
    assert request.full_url == "https://apiv2.bussma.com/api/tracker/auth/login"
    assert request.get_header("X-tenant") == "bussma"
    assert json.loads(request.data) == {
        "email": "employee@example.com",
        "password": "secret-password",
        "deviceId": "device-id",
        "deviceName": tts_auth.device_name(),
    }
    assert session.access_token == "access-token"
    assert session.profile.device_token == "device-token"
    assert session.profile.tenant == "bussma"
    assert session.email == "employee@example.com"


def test_refresh_reports_relogin_required_without_hiding_http_code(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_urlopen(request: object, timeout: int) -> None:
        raise HTTPError(
            request.full_url,
            401,
            "Unauthorized",
            None,
            io.BytesIO(b'{"code":"tracker.relogin_required","detail":"Sign in again."}'),
        )

    monkeypatch.setattr(tts_auth, "urlopen", fake_urlopen)
    profile = tts_auth.TrackerAuthProfile("bussma", "employee@example.com", "device-id", "device-token")

    with pytest.raises(tts_auth.TrackerAuthError) as raised:
        tts_auth.TrackerAuthClient().refresh(profile)

    assert raised.value.status_code == 401
    assert raised.value.code == "tracker.relogin_required"


def test_logout_uses_saved_device_token_and_accepts_empty_success(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, object] = {}

    def fake_urlopen(request: object, timeout: int) -> _EmptyResponse:
        captured["request"] = request
        return _EmptyResponse()

    monkeypatch.setattr(tts_auth, "urlopen", fake_urlopen)
    profile = tts_auth.TrackerAuthProfile(
        "bussma",
        "employee@example.com",
        "device-id",
        "device-token",
    )

    tts_auth.TrackerAuthClient().logout(profile)

    request = captured["request"]
    assert request.full_url == "https://apiv2.bussma.com/api/tracker/auth/logout"
    assert request.get_header("X-tenant") == "bussma"
    assert json.loads(request.data) == {"deviceId": "device-id", "deviceToken": "device-token"}


def test_server_url_must_use_https() -> None:
    with pytest.raises(tts_auth.TrackerAuthError) as raised:
        tts_auth.TrackerAuthClient("http://apiv2.bussma.com")

    assert raised.value.code == "tracker.server_url_invalid"


def test_configured_server_url_is_used_for_login(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, object] = {}

    def fake_urlopen(request: object, timeout: int) -> _Response:
        captured["request"] = request
        return _Response(
            {
                "deviceToken": "device-token",
                "tenantIdentifier": "bussma",
                "login": {"token": "access-token"},
            }
        )

    monkeypatch.setattr(tts_auth, "urlopen", fake_urlopen)
    profile = tts_auth.TrackerAuthProfile(
        "bussma",
        "employee@example.com",
        "device-id",
        server_url="https://tracker.example.test",
    )

    tts_auth.TrackerAuthClient(profile.server_url).login(profile, "secret-password")

    assert captured["request"].full_url == "https://tracker.example.test/api/tracker/auth/login"


def test_saved_profile_is_encrypted_and_round_trips(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    protected_values: dict[bytes, bytes] = {}

    def protect(data: bytes) -> bytes:
        protected_values[b"opaque-dpapi-ciphertext"] = data
        return b"opaque-dpapi-ciphertext"

    monkeypatch.setattr(tts_auth, "get_app_dir", lambda: tmp_path)
    monkeypatch.setattr(tts_auth, "_protect", protect)
    monkeypatch.setattr(tts_auth, "_unprotect", lambda data: protected_values[data])
    profile = tts_auth.TrackerAuthProfile(
        "bussma",
        "employee@example.com",
        "device-id",
        "private-device-token",
        "https://tracker.example.test",
    )

    path = tts_auth.save_profile(profile)

    assert b"private-device-token" not in path.read_bytes()
    assert b"employee@example.com" not in path.read_bytes()
    assert tts_auth.load_profile() == profile


def test_clear_profile_forgets_the_token_but_keeps_the_server(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    """F6 (E2E 2026-12-11): signing out deleted the server address with the
    token, so the next sign-in pointed at production again and a custom server
    had to be typed every time."""
    monkeypatch.setattr(tts_auth, "get_app_dir", lambda: tmp_path)
    profile = tts_auth.TrackerAuthProfile(
        tenant="bussma",
        email="employee@example.com",
        device_id="device-id",
        device_token="device-token",
        server_url="https://tts.example.com",
    )
    tts_auth.save_profile(profile)

    assert tts_auth.clear_profile()

    kept = tts_auth.load_profile()
    assert kept is not None
    assert kept.device_token == "", "the Server revokes the token, not the address"
    assert kept.server_url == "https://tts.example.com"
    assert kept.tenant == "bussma"
    assert kept.email == "employee@example.com"
    # Nothing left to forget, so a second call says so.
    assert not tts_auth.clear_profile()


def test_clear_profile_without_a_saved_profile_is_a_no_op(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    monkeypatch.setattr(tts_auth, "get_app_dir", lambda: tmp_path)

    assert not tts_auth.clear_profile()
    assert tts_auth.load_profile() is None


def test_startup_prompts_again_when_device_refresh_is_revoked(monkeypatch: pytest.MonkeyPatch) -> None:
    from time_tracker import main as app_main
    from time_tracker.core.config import Config
    from time_tracker.ui import dialogs

    old_profile = tts_auth.TrackerAuthProfile(
        "bussma",
        "employee@example.com",
        "stable-device-id",
        "revoked-device-token",
        server_url="https://tracker.example.test",
    )
    new_profile = tts_auth.TrackerAuthProfile(
        "bussma",
        "employee@example.com",
        "stable-device-id",
        "fresh-device-token",
        server_url="https://tracker.example.test",
    )
    expected_session = tts_auth.TrackerAuthSession(
        new_profile,
        "fresh-access-token",
        "2026-11-27T00:00:00Z",
        "employee-1",
        "Employee One",
    )
    saved_profiles: list[tts_auth.TrackerAuthProfile] = []
    prompt: dict[str, str] = {}
    client_urls: list[str] = []

    class _Client:
        def __init__(self, server_url: str) -> None:
            client_urls.append(server_url)

        def refresh(self, _profile: tts_auth.TrackerAuthProfile) -> tts_auth.TrackerAuthSession:
            raise tts_auth.TrackerAuthError(401, "tracker.relogin_required", "Sign in again.")

        def login(self, profile: tts_auth.TrackerAuthProfile, password: str) -> tts_auth.TrackerAuthSession:
            assert profile.tenant == "bussma"
            assert profile.email == "employee@example.com"
            assert profile.device_id == "stable-device-id"
            assert password == "new-password"
            return expected_session

    def show_login(on_submit, _on_cancel, **kwargs: object) -> None:
        prompt["message"] = str(kwargs["error_message"])
        on_submit("bussma", "employee@example.com", "new-password", str(kwargs["server_url"]))

    wait_timeouts: list[float | None] = []
    real_event = app_main.threading.Event

    class _WaitEvent:
        def __init__(self) -> None:
            self._event = real_event()

        def set(self) -> None:
            self._event.set()

        def wait(self, timeout: float | None = None) -> bool:
            wait_timeouts.append(timeout)
            return self._event.wait(timeout)

    monkeypatch.setattr(app_main.threading, "Event", _WaitEvent)
    monkeypatch.setattr(app_main, "load_profile", lambda: old_profile)
    monkeypatch.setattr(app_main, "save_profile", saved_profiles.append)
    monkeypatch.setattr(app_main, "TrackerAuthClient", _Client)
    monkeypatch.setattr(dialogs, "show_tracker_login_dialog_async", show_login)

    session = app_main._authenticate_tracker_at_startup(Config())

    assert session == expected_session
    assert wait_timeouts == [None]
    assert prompt["message"] == "Your saved sign-in is no longer valid. Sign in again; your password may have changed or device access may have been revoked."
    assert client_urls == ["https://tracker.example.test", "https://tracker.example.test"]
    # INT-007: nothing is written before the Server answers, so a failed or
    # cancelled sign-in can no longer erase the stored device token. The only
    # profile saved is the successful one.
    assert [profile.device_token for profile in saved_profiles] == ["fresh-device-token"]
    assert saved_profiles[-1] == new_profile


# ---------------------------------------------------------------------------
# INT-007: a startup network error must not stop the tracker
# ---------------------------------------------------------------------------


def test_startup_keeps_the_stored_token_when_the_server_is_unreachable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A logon before Wi-Fi/VPN is up answers a temporary error.

    The tracker must start on the stored profile — with the token untouched —
    and refresh later, instead of exiting quietly for the whole day.
    """
    from time_tracker import main as app_main
    from time_tracker.core.config import Config

    stored = tts_auth.TrackerAuthProfile(
        "bussma",
        "employee@example.com",
        "stable-device-id",
        "stored-device-token",
        server_url="https://tracker.example.test",
    )
    saved_profiles: list[tts_auth.TrackerAuthProfile] = []

    class _Client:
        def __init__(self, _server_url: str) -> None:
            pass

        def refresh(self, _profile: tts_auth.TrackerAuthProfile) -> tts_auth.TrackerAuthSession:
            raise tts_auth.TrackerAuthError(None, "network_error", "No connection.")

    monkeypatch.setattr(app_main, "load_profile", lambda: stored)
    monkeypatch.setattr(app_main, "save_profile", saved_profiles.append)
    monkeypatch.setattr(app_main, "TrackerAuthClient", _Client)

    # Autostart mode: the one that used to exit with no message at all.
    session = app_main._authenticate_tracker_at_startup(Config(), interactive=False)

    assert session is not None
    assert session.profile.device_token == "stored-device-token"
    assert saved_profiles == [], "a temporary error must not rewrite the profile"


def test_startup_asks_for_a_password_again_only_when_the_token_is_dead(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from time_tracker import main as app_main
    from time_tracker.core.config import Config

    stored = tts_auth.TrackerAuthProfile(
        "bussma",
        "employee@example.com",
        "stable-device-id",
        "revoked-device-token",
        server_url="https://tracker.example.test",
    )

    class _Client:
        def __init__(self, _server_url: str) -> None:
            pass

        def refresh(self, _profile: tts_auth.TrackerAuthProfile) -> tts_auth.TrackerAuthSession:
            raise tts_auth.TrackerAuthError(401, "tracker.relogin_required", "Sign in again.")

    monkeypatch.setattr(app_main, "load_profile", lambda: stored)
    monkeypatch.setattr(app_main, "TrackerAuthClient", _Client)

    assert app_main._authenticate_tracker_at_startup(Config(), interactive=False) is None


# ---------------------------------------------------------------------------
# INT-005: HTTPS-only test-environment override for the API base URL
# ---------------------------------------------------------------------------


def test_base_url_override_env_takes_effect(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TTS_TRACKER_API_BASE_URL", "https://tts-test.example.com/")
    assert tts_auth._resolve_tracker_api_base_url() == "https://tts-test.example.com"


def test_base_url_override_rejects_non_https_and_creds(monkeypatch: pytest.MonkeyPatch) -> None:
    for unsafe in ("http://tts-test.example.com", "https://user:pass@tts-test.example.com", "not a url"):
        monkeypatch.setenv("TTS_TRACKER_API_BASE_URL", unsafe)
        assert tts_auth._resolve_tracker_api_base_url() == tts_auth._DEFAULT_TRACKER_API_BASE_URL


def test_base_url_without_env_keeps_production_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("TTS_TRACKER_API_BASE_URL", raising=False)
    assert tts_auth._resolve_tracker_api_base_url() == "https://apiv2.bussma.com"
    assert tts_auth.TRACKER_API_BASE_URL == "https://apiv2.bussma.com"


# ---------------------------------------------------------------------------
# A model-state rejection must name the field it refused
# ---------------------------------------------------------------------------


def test_problem_details_names_the_field_a_validation_problem_refused() -> None:
    """The generic ASP.NET title is useless on its own.

    A body that fails model validation answers with
    ``title: "One or more validation errors occurred."`` and the real cause in
    ``errors``. Reading only the title is how the Desktop logged three clock-out
    failures that said nothing (DECISIONS 64).
    """
    code, message = tts_auth.problem_details(
        {
            "type": "https://tools.ietf.org/html/rfc9110#section-15.5.1",
            "title": "One or more validation errors occurred.",
            "status": 400,
            "errors": {"UserId": ["The UserId field is required."]},
        }
    )

    assert code == "http_error"
    assert message == "UserId: The UserId field is required."


def test_problem_details_keeps_the_domain_error_code() -> None:
    # A code the Server did send must keep winning over the flattened fields.
    code, message = tts_auth.problem_details(
        {
            "title": "attendance.already_closed",
            "code": "attendance.already_closed",
            "detail": "Nothing open to close.",
        }
    )

    assert code == "attendance.already_closed"
    assert message == "Nothing open to close."


# ---------------------------------------------------------------------------
# INT-018: an account that must change its password
# ---------------------------------------------------------------------------


def test_login_reads_the_password_change_flag(monkeypatch: pytest.MonkeyPatch) -> None:
    payload = {
        "login": {"token": "access", "userId": "employee-1", "username": "Employee One"},
        "deviceToken": "device-token",
        "tenantIdentifier": "bussma",
        "isPasswordChanged": False,
    }

    def fake_urlopen(request: object, timeout: int) -> _Response:
        return _Response(payload)

    monkeypatch.setattr(tts_auth, "urlopen", fake_urlopen)
    profile = tts_auth.TrackerAuthProfile("bussma", "employee@example.com", "device-id")

    session = tts_auth.TrackerAuthClient("https://apiv2.bussma.com").login(profile, "temporary")

    assert session.password_change_required is True


def test_a_changed_password_needs_no_extra_step(monkeypatch: pytest.MonkeyPatch) -> None:
    payload = {
        "login": {"token": "access", "userId": "employee-1"},
        "deviceToken": "device-token",
        "tenantIdentifier": "bussma",
        "isPasswordChanged": True,
    }

    def fake_urlopen(request: object, timeout: int) -> _Response:
        return _Response(payload)

    monkeypatch.setattr(tts_auth, "urlopen", fake_urlopen)
    profile = tts_auth.TrackerAuthProfile("bussma", "employee@example.com", "device-id")

    session = tts_auth.TrackerAuthClient("https://apiv2.bussma.com").login(profile, "real")

    assert session.password_change_required is False


def test_a_server_that_omits_the_flag_is_not_blocked(monkeypatch: pytest.MonkeyPatch) -> None:
    payload = {
        "login": {"token": "access", "userId": "employee-1"},
        "deviceToken": "device-token",
        "tenantIdentifier": "bussma",
    }

    def fake_urlopen(request: object, timeout: int) -> _Response:
        return _Response(payload)

    monkeypatch.setattr(tts_auth, "urlopen", fake_urlopen)
    profile = tts_auth.TrackerAuthProfile("bussma", "employee@example.com", "device-id")

    session = tts_auth.TrackerAuthClient("https://apiv2.bussma.com").login(profile, "real")

    assert session.password_change_required is False


def test_startup_explains_a_temporary_password(monkeypatch: pytest.MonkeyPatch) -> None:
    """Signing in "successfully" into a tracker that 403s on everything."""
    from time_tracker import main as app_main
    from time_tracker.core.config import Config
    from time_tracker.ui import dialogs

    profile = tts_auth.TrackerAuthProfile(
        "bussma",
        "employee@example.com",
        "stable-device-id",
        server_url="https://tracker.example.test",
    )
    session = tts_auth.TrackerAuthSession(
        profile, "access", None, "employee-1", "Employee One", password_change_required=True
    )
    prompts: list[str] = []
    real_event = app_main.threading.Event

    class _Client:
        def __init__(self, _server_url: str) -> None:
            pass

        def login(self, _profile, _password: str) -> tts_auth.TrackerAuthSession:
            return session

    def show_login(on_submit, on_cancel, **kwargs: object) -> None:
        prompts.append(str(kwargs["error_message"]))
        if len(prompts) == 1:
            on_submit("bussma", "employee@example.com", "temporary", str(kwargs["server_url"]))
        else:
            on_cancel()

    monkeypatch.setattr(app_main, "load_profile", lambda: profile)
    monkeypatch.setattr(app_main, "save_profile", lambda _profile: None)
    monkeypatch.setattr(app_main, "TrackerAuthClient", _Client)
    monkeypatch.setattr(app_main.threading, "Event", real_event)
    monkeypatch.setattr(dialogs, "show_tracker_login_dialog_async", show_login)

    assert app_main._authenticate_tracker_at_startup(Config()) is None
    # The first dialog has no error; the second carries the explanation and the
    # employee is asked again instead of being dropped into a dead tracker.
    assert prompts == [str(None), t("tracker_login_password_change_required", "en")]
