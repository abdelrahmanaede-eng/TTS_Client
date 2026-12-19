"""Regression tests for the 2026-12-19 security hardening round.

Covers:
* item 4  -- dashboard reload auth via server-scoped path (no 127.0.0.1 cookie),
             CSP hashes instead of 'unsafe-inline', security headers;
* item 5  -- redirect guard refuses HTTPS downgrade and cross-host redirects;
* item 6  -- post-update prompt runs the bundled script, not a %TEMP% copy;
* item 8  -- log/bundle redaction of emails, bearer tokens and secrets;
* item 9  -- database and backups encrypted at rest with DPAPI;
* items 11-13 -- custom server URL warning helper, env overrides ignored when
             frozen, https validation on every request/profile path.
"""

from __future__ import annotations

import json
import logging
import os
import re
import urllib.error
import urllib.request
import zipfile
from datetime import date
from pathlib import Path

import pytest

from time_tracker.core import crypto
from time_tracker.core.config import Config
from time_tracker.core.database import Database, get_backups_dir
from time_tracker.reporting import visualizer
from time_tracker.system import logging_setup, tts_auth, updater
from time_tracker.system.http_safe import (
    SameHostRedirectGuard,
    UnsafeRedirectError,
    safe_api_urlopen,
)


# ---------------------------------------------------------------------------
# item 9: encryption at rest
# ---------------------------------------------------------------------------

def test_crypto_roundtrip_hides_plaintext(tmp_path: Path) -> None:
    target = tmp_path / "secret.db"
    payload = b"SQLite format 3\x00" + b"sensitive-activity-data" * 50
    target.write_bytes(payload)

    assert crypto.is_encrypted_file(target) is False
    assert crypto.encrypt_file_in_place(target) is True
    assert crypto.is_encrypted_file(target) is True
    assert target.read_bytes().startswith(crypto.MAGIC)
    assert b"sensitive-activity-data" not in target.read_bytes()
    # Idempotent
    assert crypto.encrypt_file_in_place(target) is True
    # Round-trip
    assert crypto.decrypt_file_in_place(target) is True
    assert target.read_bytes() == payload
    assert crypto.decrypt_file_in_place(target) is False


def test_database_is_encrypted_when_closed_and_reopens(tmp_path: Path) -> None:
    path = tmp_path / "data.db"
    db = Database(path)
    db.record_input_event(1_700_000_000, app_name="chrome.exe")
    assert not crypto.is_encrypted_file(path)  # readable while running

    db.close()
    assert crypto.is_encrypted_file(path)
    assert b"chrome.exe" not in path.read_bytes()

    # Reopening transparently decrypts and keeps the data.
    db.record_input_event(1_700_000_060, app_name="notepad.exe")
    rows = db._get_connection().execute("SELECT COUNT(*) FROM input_events").fetchone()[0]
    assert rows == 2
    db.close()


def test_database_backup_is_encrypted(tmp_path: Path) -> None:
    db = Database(tmp_path / "data.db")
    try:
        db.record_input_event(1_700_000_000, app_name="chrome.exe")
        backup = db.backup_database(tmp_path / "backups")
    finally:
        db.close()
    assert crypto.is_encrypted_file(backup)
    assert b"chrome.exe" not in backup.read_bytes()
    # Overwriting a same-day encrypted backup must still work.
    db2 = Database(tmp_path / "data.db")
    try:
        db2.record_input_event(1_700_000_010, app_name="notepad.exe")
        backup2 = db2.backup_database(tmp_path / "backups")
    finally:
        db2.close()
    assert backup2 == backup
    assert crypto.is_encrypted_file(backup2)


def test_recursive_acl_hardening_keeps_files_readable(tmp_path: Path) -> None:
    """Regression: icacls /T with (OI)(CI) stripped every file's DACL.

    The app calls ``restrict_to_current_user(app_dir, recursive=True)`` before
    opening the database.  On Windows that left data.db/config/log files with an
    empty DACL, so the next SQLite open failed with "unable to open database
    file" and the app could not start at all.
    """
    if os.name != "nt":
        pytest.skip("Windows ACL hardening only")
    root = tmp_path / "data"
    nested = root / "Backups"
    nested.mkdir(parents=True)
    top_file = root / "data.db"
    nested_file = nested / "backup.db"
    top_file.write_bytes(b"SQLite format 3\x00top")
    nested_file.write_bytes(b"SQLite format 3\x00nested")

    assert crypto.restrict_to_current_user(root, recursive=True) is True

    # Every file (and folder) must still be readable/writable by this user.
    assert top_file.read_bytes() == b"SQLite format 3\x00top"
    assert nested_file.read_bytes() == b"SQLite format 3\x00nested"
    assert os.access(top_file, os.R_OK | os.W_OK)
    assert os.access(nested_file, os.R_OK | os.W_OK)
    (root / "new.db").write_bytes(b"new")
    assert (root / "new.db").read_bytes() == b"new"


def test_startup_restores_data_access_before_config(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """main() must repair the data folder ACLs before load_config() reads them."""
    from time_tracker import main as app_main

    calls: list[tuple[Path, bool]] = []
    monkeypatch.setattr(app_main, "get_app_dir", lambda: tmp_path / "app")
    monkeypatch.setattr(app_main, "get_backups_dir", lambda: tmp_path / "app" / "Backups")
    monkeypatch.setattr(
        crypto,
        "restrict_to_current_user",
        lambda path, recursive=False: calls.append((Path(path), recursive)) or True,
    )
    assert app_main._restore_local_data_access() is True
    assert calls == [(tmp_path / "app", True)]

    source = Path(app_main.__file__).read_text(encoding="utf-8")
    main_body = source[source.index("def main() -> None:") :]
    assert main_body.index("_restore_local_data_access()") < main_body.index("setup_logging(")


def test_backups_dir_prefers_local_appdata(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.delenv("TIMETRACKER_BACKUPS_DIR", raising=False)
    monkeypatch.setattr("time_tracker.core.database.get_app_dir", lambda: tmp_path / "app")
    assert get_backups_dir() == tmp_path / "app" / "Backups"


def test_backups_dir_env_override_ignored_when_frozen(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("TIMETRACKER_BACKUPS_DIR", str(tmp_path / "elsewhere"))
    monkeypatch.setattr("time_tracker.core.database.get_app_dir", lambda: tmp_path / "app")
    monkeypatch.setattr("time_tracker.core.database.sys.frozen", True, raising=False)
    assert get_backups_dir() == tmp_path / "app" / "Backups"


# ---------------------------------------------------------------------------
# item 5: redirects
# ---------------------------------------------------------------------------

class _FakeRequest:
    def __init__(self, url: str) -> None:
        self.full_url = url
        self.headers: dict[str, str] = {}
        self.origin_req_host = ""
        self.unverifiable = False

    def get_method(self) -> str:
        return "GET"


def test_redirect_guard_blocks_https_downgrade() -> None:
    guard = SameHostRedirectGuard()
    with pytest.raises(UnsafeRedirectError):
        guard.redirect_request(
            _FakeRequest("https://apiv2.bussma.com/api/x"), None, 302, "Found", {},
            "http://apiv2.bussma.com/api/x",
        )


def test_redirect_guard_blocks_cross_host() -> None:
    guard = SameHostRedirectGuard()
    with pytest.raises(UnsafeRedirectError):
        guard.redirect_request(
            _FakeRequest("https://apiv2.bussma.com/api/x"), None, 302, "Found", {},
            "https://evil.example/collect",
        )


def test_redirect_guard_allows_same_host_https() -> None:
    guard = SameHostRedirectGuard()
    new = guard.redirect_request(
        _FakeRequest("https://apiv2.bussma.com/api/x"), None, 302, "Found", {},
        "https://apiv2.bussma.com/api/y",
    )
    assert new is not None
    assert new.full_url == "https://apiv2.bussma.com/api/y"


def test_safe_api_urlopen_refuses_http() -> None:
    with pytest.raises(UnsafeRedirectError):
        safe_api_urlopen(urllib.request.Request("http://apiv2.bussma.com/api/x"), timeout=1)


# ---------------------------------------------------------------------------
# items 11-13: server URL validation / env overrides / profile
# ---------------------------------------------------------------------------

def test_request_refuses_non_https_server_url() -> None:
    from time_tracker.system.tts_api import TrackerApiClient, TrackerApiError

    profile = tts_auth.TrackerAuthProfile(
        "bussma", "e@example.com", "device-1", "token", "http://apiv2.bussma.com"
    )
    session = tts_auth.TrackerAuthSession(profile, "access", None, "1", "u")
    client = TrackerApiClient(session)
    with pytest.raises(TrackerApiError) as raised:
        client._request_once("GET", "/api/x", None, session)
    assert raised.value.code == "tracker.server_url_invalid"


def test_save_profile_rejects_http_server_url(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(tts_auth, "get_app_dir", lambda: tmp_path)
    profile = tts_auth.TrackerAuthProfile(
        "bussma", "e@example.com", "device-1", "token", "http://apiv2.bussma.com"
    )
    with pytest.raises(ValueError):
        tts_auth.save_profile(profile)


def test_load_profile_rejects_stored_http_server_url(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(tts_auth, "get_app_dir", lambda: tmp_path)
    blob = tts_auth._protect(
        json.dumps(
            {
                "tenant": "bussma",
                "email": "e@example.com",
                "device_id": "device-1",
                "device_token": "token",
                "server_url": "http://apiv2.bussma.com",
            }
        ).encode("utf-8")
    )
    (tmp_path / "tracker_device_auth.bin").write_bytes(blob)
    assert tts_auth.load_profile() is None


def test_env_api_override_ignored_when_frozen(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TTS_TRACKER_API_BASE_URL", "https://attacker.example")
    monkeypatch.setattr(tts_auth.sys, "frozen", True, raising=False)
    assert tts_auth._resolve_tracker_api_base_url() == "https://apiv2.bussma.com"


def test_custom_server_url_helper() -> None:
    from time_tracker.ui.dialogs import _is_official_server

    assert _is_official_server("https://apiv2.bussma.com") is True
    assert _is_official_server("https://apiv2.bussma.com/") is True
    assert _is_official_server("https://evil.example") is False
    assert _is_official_server("not a url") is False


# ---------------------------------------------------------------------------
# item 4: dashboard hardening
# ---------------------------------------------------------------------------

def test_dashboard_csp_uses_hashes_and_no_cookie(tmp_path: Path) -> None:
    db = Database(tmp_path / "d.db")
    try:
        db.record_input_event(1_700_000_000, app_name="chrome.exe")
        html = visualizer.generate_dashboard_html(
            {"date_str": date(2026, 12, 19).isoformat()},
            server_port=8765,
            server_token="tok",
        )
    finally:
        db.close()
    csp = re.search(r'Content-Security-Policy" content="([^"]+)"', html)
    assert csp is not None
    policy = csp.group(1)
    script_src = re.search(r"script-src ([^;]+);", policy).group(1)
    assert "'unsafe-inline'" not in script_src
    assert "'sha256-" in script_src
    assert "document.cookie" not in html
    assert "/s/" in html


def test_dashboard_sends_security_headers_and_rejects_cookie(tmp_path: Path) -> None:
    db = Database(tmp_path / "s.db")
    db.record_input_event(1_700_000_000, app_name="chrome.exe")
    srv = visualizer.DashboardServer(db, Config(), port=0)
    try:
        base = f"http://127.0.0.1:{srv.port}"
        req = urllib.request.Request(
            f"{base}/api/ping", headers={"Authorization": f"Bearer {srv.token}"}
        )
        with urllib.request.urlopen(req, timeout=5) as resp:
            assert resp.headers.get("X-Content-Type-Options") == "nosniff"
            assert resp.headers.get("X-Frame-Options") == "DENY"
            assert resp.headers.get("Referrer-Policy") == "no-referrer"
        with pytest.raises(urllib.error.HTTPError) as raised:
            urllib.request.urlopen(
                urllib.request.Request(f"{base}/api/ping", headers={"Cookie": f"tt_dash_token={srv.token}"}),
                timeout=5,
            )
        assert raised.value.code == 401
        # Path-scoped reload works without a cookie.
        with urllib.request.urlopen(f"{base}/s/{srv.token}/", timeout=5) as resp:
            assert resp.status == 200
    finally:
        srv.shutdown()
        db.close()


# ---------------------------------------------------------------------------
# item 8: redaction
# ---------------------------------------------------------------------------

def test_redact_text_masks_pii_and_secrets() -> None:
    text = (
        "login ok for abdelrahman.ae.de@gmail.com; "
        "Authorization: Bearer abcdef1234567890; "
        "password=hunter2 token=xyz123"
    )
    cleaned = logging_setup.redact_text(text)
    assert "abdelrahman.ae.de@gmail.com" not in cleaned
    assert "a***@gmail.com" in cleaned
    assert "abcdef1234567890" not in cleaned
    assert "hunter2" not in cleaned
    assert "xyz123" not in cleaned


def test_diagnostics_bundle_redacts_logs(tmp_path: Path) -> None:
    log_dir = tmp_path / "logs"
    logging_setup.reset_logging()
    logging_setup.setup_logging(level="INFO", log_dir=log_dir, console=False)
    try:
        logging.getLogger("sec").warning("user a.b@example.com logged in token=supersecret")
        bundle = logging_setup.create_diagnostics_bundle(dest_dir=tmp_path / "diag", include_config=False)
        with zipfile.ZipFile(bundle) as archive:
            payload = "".join(
                archive.read(name).decode("utf-8", "replace")
                for name in archive.namelist()
                if name.startswith("logs/")
            )
        assert "a.b@example.com" not in payload
        assert "supersecret" not in payload
        assert "a***@example.com" in payload
        assert "README.txt" in archive.namelist()
    finally:
        logging_setup.reset_logging()


# ---------------------------------------------------------------------------
# item 6: updater prompt uses the bundled script with an absolute PowerShell path
# ---------------------------------------------------------------------------

def test_post_update_prompt_uses_bundled_script_and_absolute_powershell(tmp_path: Path) -> None:
    root = tmp_path
    scripts = root / "scripts"
    scripts.mkdir()
    (scripts / "post_update_prompt.ps1").write_bytes(b"\xef\xbb\xbfparam([int]$InstallerProcessId)")

    captured: dict[str, list[str]] = {}

    def fake_popen(cmd, **_kwargs):
        captured["cmd"] = list(cmd)
        return object()

    import unittest.mock as mock

    with (
        mock.patch.object(updater, "get_app_root", return_value=root),
        mock.patch.object(updater.subprocess, "Popen", side_effect=fake_popen),
    ):
        assert updater._launch_post_update_prompt(123, root / "TimeTracker.exe", "ar") is True

    cmd = captured["cmd"]
    assert cmd[0].lower().endswith("powershell.exe")
    assert Path(cmd[0]).is_absolute()
    assert Path(cmd[cmd.index("-File") + 1]) == scripts / "post_update_prompt.ps1"
