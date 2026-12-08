"""Regression tests — a dropped connection must not cost the release.

Uploading a 15 MB installer is one long-lived TLS connection. On a flaky link it
dies mid-body:

    ssl.SSLEOFError: EOF occurred in violation of protocol (_ssl.c:2427)

The uploader treated that as a final answer, and — worse — it had already
deleted the previous asset before starting, so a single dropped connection left
the GitHub release with **no installer at all**. Re-running is the obvious repair,
so re-running has to be safe: an asset that is already uploaded is left alone, and
a transient network error is retried instead of ending the run.
"""

from __future__ import annotations

import importlib.util
import io
import urllib.error
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "upload_release.py"


def _load_module():
    spec = importlib.util.spec_from_file_location("upload_release_under_test", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


@pytest.fixture()
def uploader():
    return _load_module()


class _Response:
    """Minimal stand-in for the object ``urlopen`` returns."""

    def __init__(self, body: bytes = b'{"ok": true}') -> None:
        self._body = body

    def read(self) -> bytes:
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *exc) -> bool:
        return False


def test_an_uploaded_asset_is_not_deleted_and_resent(uploader, tmp_path) -> None:
    installer = tmp_path / "TimeTracker_Setup.exe"
    installer.write_bytes(b"x" * 1000)
    release = {
        "tag_name": "v1.5.9",
        "assets": [
            {
                "name": "TimeTracker_Setup.exe",
                "size": 1000,
                "state": "uploaded",
                "browser_download_url": "https://example.test/installer",
            }
        ],
    }

    calls: list[str] = []

    def _no_network(*args, **kwargs):
        calls.append("network")
        raise AssertionError("an already-uploaded asset must not touch the network")

    uploader.api_request = _no_network
    url = uploader.upload_release_asset("https://uploads.test/x{?name,label}", "t", installer, release, "o/r")

    assert url == "https://example.test/installer"
    assert calls == []


def test_a_transient_network_error_is_retried(uploader, monkeypatch) -> None:
    monkeypatch.setattr(uploader, "RETRY_BASE_SECONDS", 0.0)
    attempts = {"n": 0}

    def _flaky(req, timeout=None):
        attempts["n"] += 1
        if attempts["n"] < 3:
            raise urllib.error.URLError(
                "EOF occurred in violation of protocol (_ssl.c:2427)"
            )
        return _Response(b'{"tag_name": "v1.5.9"}')

    monkeypatch.setattr("urllib.request.urlopen", _flaky)

    result = uploader.api_request("https://api.test/x", "t", attempts=4)

    assert result == {"tag_name": "v1.5.9"}
    assert attempts["n"] == 3, "the retry loop should have recovered on the third try"


def test_a_bad_token_is_not_retried(uploader, monkeypatch) -> None:
    monkeypatch.setattr(uploader, "RETRY_BASE_SECONDS", 0.0)
    attempts = {"n": 0}

    def _unauthorised(req, timeout=None):
        attempts["n"] += 1
        raise urllib.error.HTTPError(
            "https://api.test/x", 401, "Unauthorized", {}, io.BytesIO(b'{"message":"Bad credentials"}')
        )

    monkeypatch.setattr("urllib.request.urlopen", _unauthorised)

    with pytest.raises(RuntimeError) as exc:
        uploader.api_request("https://api.test/x", "t", attempts=4)

    assert "401" in str(exc.value)
    assert attempts["n"] == 1, "repeating a 401 cannot change the answer"


def test_exhausted_retries_say_what_to_do_next(uploader, monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(uploader, "RETRY_BASE_SECONDS", 0.0)
    installer = tmp_path / "TimeTracker_Setup.exe"
    installer.write_bytes(b"x" * 100)
    release = {"tag_name": "v1.5.9", "assets": []}

    def _dead(req, timeout=None):
        raise urllib.error.URLError("getaddrinfo failed")

    monkeypatch.setattr("urllib.request.urlopen", _dead)

    with pytest.raises(RuntimeError) as exc:
        uploader.upload_release_asset("https://uploads.test/x{?name,label}", "t", installer, release, "o/r")

    message = str(exc.value)
    assert "Re-run" in message
    assert "getaddrinfo failed" in message
