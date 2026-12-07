"""The updater's Authenticode check and the build-time signing guard.

Two separate jobs, both about the same failure: a release that no installed
client will accept. The updater decides at run time whether to trust an
installer; ``scripts/signing.py`` decides at build time whether the installer is
worth publishing at all.

The regression these tests exist for is subtle and was live for months: the
signature query passed the file path as a trailing argument after
``-Command``. PowerShell concatenates those into the command *text*, so
``$args`` stayed empty, ``Get-AuthenticodeSignature`` was handed ``$null``, and
the empty output meant "not Valid" -- every update refused once a publisher was
pinned. ``test_the_path_travels_through_the_environment`` fails if that pattern
comes back.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from time_tracker.system import updater


class _Completed:
    def __init__(self, stdout: str = "", returncode: int = 0) -> None:
        self.stdout = stdout
        self.stderr = ""
        self.returncode = returncode


@pytest.fixture()
def fake_powershell(monkeypatch):
    """Capture the PowerShell invocation and answer with a canned stdout."""

    calls: list[dict] = []
    state = {"stdout": ""}

    def fake_run(args, **kwargs):
        calls.append({"args": list(args), "kwargs": kwargs})
        return _Completed(state["stdout"])

    monkeypatch.setattr(updater.subprocess, "run", fake_run)
    monkeypatch.setattr(updater.sys, "platform", "win32")
    return calls, state


class TestQuerySignature:
    def test_reads_status_and_subject(self, fake_powershell):
        calls, state = fake_powershell
        state["stdout"] = "Valid\nCN=Bussma EA, O=Bussma, C=EG\n"

        status, subject = updater.query_signature(Path("C:/tmp/Setup.exe"))

        assert status == "Valid"
        assert subject == "CN=Bussma EA, O=Bussma, C=EG"
        assert len(calls) == 1

    def test_status_only_when_unsigned(self, fake_powershell):
        calls, state = fake_powershell
        state["stdout"] = "NotSigned\n"

        status, subject = updater.query_signature(Path("C:/tmp/Setup.exe"))

        assert status == "NotSigned"
        assert subject == ""

    def test_empty_output_is_unavailable_not_valid(self, fake_powershell):
        """Silence must never be read as success."""
        calls, state = fake_powershell
        state["stdout"] = ""

        status, subject = updater.query_signature(Path("C:/tmp/Setup.exe"))

        assert status == "Unavailable"
        assert subject == ""

    def test_the_path_travels_through_the_environment(self, fake_powershell):
        """Regression: the path must not be a trailing argument.

        Arguments after ``-Command`` are concatenated into the command text and
        run as extra statements, so ``$args[0]`` is always ``$null``.
        """
        calls, state = fake_powershell
        state["stdout"] = "Valid\nCN=Bussma EA\n"
        target = Path(r"C:\Users\HP 95\Downloads\TimeTracker_Setup (2).exe")

        updater.query_signature(target)

        args = calls[0]["args"]
        command = args[args.index("-Command") + 1]
        assert "$args" not in command
        assert "$env:TT_SIGN_PATH" in command
        assert str(target) not in args
        assert calls[0]["kwargs"]["env"]["TT_SIGN_PATH"] == str(target)

    def test_the_script_is_a_constant(self, fake_powershell):
        """Nothing is interpolated, so no path can break the command."""
        calls, state = fake_powershell
        state["stdout"] = "Valid\nCN=X\n"

        updater.query_signature(Path(r"C:\odd 'name' $var; & { }.exe"))

        command = calls[0]["args"][calls[0]["args"].index("-Command") + 1]
        assert command == updater._SIGNATURE_QUERY


class TestVerifyAuthenticode:
    def test_no_publisher_means_hash_only_trust(self, monkeypatch):
        """The default configuration must not shell out at all."""
        def explode(*args, **kwargs):
            raise AssertionError("must not query PowerShell")

        monkeypatch.setattr(updater.subprocess, "run", explode)

        assert updater.verify_authenticode(Path("C:/tmp/Setup.exe"), "") is True

    def test_valid_signature_with_matching_publisher(self, fake_powershell):
        calls, state = fake_powershell
        state["stdout"] = "Valid\nCN=Bussma EA, O=Bussma\n"

        assert updater.verify_authenticode(Path("C:/tmp/Setup.exe"), "Bussma EA") is True

    def test_publisher_match_is_case_insensitive(self, fake_powershell):
        calls, state = fake_powershell
        state["stdout"] = "Valid\nCN=BUSSMA EA\n"

        assert updater.verify_authenticode(Path("C:/tmp/Setup.exe"), "bussma ea") is True

    def test_valid_signature_with_wrong_publisher_is_refused(self, fake_powershell):
        calls, state = fake_powershell
        state["stdout"] = "Valid\nCN=Someone Else Ltd\n"

        assert updater.verify_authenticode(Path("C:/tmp/Setup.exe"), "Bussma EA") is False

    def test_unsigned_installer_is_refused(self, fake_powershell):
        calls, state = fake_powershell
        state["stdout"] = "NotSigned\n"

        assert updater.verify_authenticode(Path("C:/tmp/Setup.exe"), "Bussma EA") is False

    def test_unavailable_signature_is_refused(self, fake_powershell):
        """A machine that cannot answer must not be treated as a yes."""
        calls, state = fake_powershell
        state["stdout"] = "Unavailable\n"

        assert updater.verify_authenticode(Path("C:/tmp/Setup.exe"), "Bussma EA") is False

    def test_non_windows_host_refuses(self, monkeypatch):
        monkeypatch.setattr(updater.sys, "platform", "linux")

        assert updater.verify_authenticode(Path("/tmp/Setup.exe"), "Bussma EA") is False

    def test_a_failing_query_refuses_instead_of_raising(self, monkeypatch):
        monkeypatch.setattr(updater.sys, "platform", "win32")

        def explode(*args, **kwargs):
            raise OSError("powershell.exe missing")

        monkeypatch.setattr(updater.subprocess, "run", explode)

        assert updater.verify_authenticode(Path("C:/tmp/Setup.exe"), "Bussma EA") is False


# ----------------------------------------------------------------------
# scripts/signing.py -- the build-time half
# ----------------------------------------------------------------------

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import signing  # noqa: E402  (needs the path entry above)


class TestPublisherMatching:
    def test_empty_expected_accepts_anything(self):
        assert signing.publisher_matches("CN=Anything", "") is True

    def test_substring_match(self):
        assert signing.publisher_matches("CN=Bussma EA, O=Bussma", "Bussma EA") is True

    def test_mismatch(self):
        assert signing.publisher_matches("CN=Other Co", "Bussma EA") is False

    def test_whitespace_is_ignored(self):
        assert signing.publisher_matches("CN=Bussma EA", "  Bussma EA  ") is True


class TestReleaseGuard:
    """The guard decides whether a build is safe to publish."""

    def _pin(self, monkeypatch, publisher: str) -> None:
        monkeypatch.setattr(signing, "required_publisher", lambda: publisher)

    def _sign(self, monkeypatch, status: str, subject: str = "") -> None:
        monkeypatch.setattr(
            signing,
            "signature_info",
            lambda path: {"status": status, "subject": subject, "thumbprint": ""},
        )

    def test_unsigned_release_is_allowed_when_nothing_is_pinned(self, monkeypatch):
        self._pin(monkeypatch, "")
        self._sign(monkeypatch, "NotSigned")

        ok, reason = signing.release_guard(Path("Setup.exe"))

        assert ok is True
        assert "hash-only" in reason

    def test_unsigned_release_is_refused_when_a_publisher_is_pinned(self, monkeypatch):
        """This is the strand-every-employee case the guard exists for."""
        self._pin(monkeypatch, "Bussma EA")
        self._sign(monkeypatch, "NotSigned")

        ok, reason = signing.release_guard(Path("Setup.exe"))

        assert ok is False
        assert "reject this update" in reason

    def test_wrong_signer_is_refused(self, monkeypatch):
        self._pin(monkeypatch, "Bussma EA")
        self._sign(monkeypatch, "Valid", "CN=Someone Else Ltd")

        ok, reason = signing.release_guard(Path("Setup.exe"))

        assert ok is False
        assert "does not contain" in reason

    def test_correctly_signed_release_passes(self, monkeypatch):
        self._pin(monkeypatch, "Bussma EA")
        self._sign(monkeypatch, "Valid", "CN=Bussma EA, O=Bussma")

        ok, reason = signing.release_guard(Path("Setup.exe"))

        assert ok is True
        assert "signed by" in reason


class TestSigningConfig:
    def test_missing_file_is_empty(self, monkeypatch, tmp_path):
        monkeypatch.setattr(signing, "SIGNING_CONFIG_PATH", tmp_path / "absent.json")

        assert signing.load_signing_config() == {}

    def test_malformed_file_is_empty_not_fatal(self, monkeypatch, tmp_path):
        """A broken signing.json must not stop a build."""
        broken = tmp_path / "signing.json"
        broken.write_text("{not json", encoding="utf-8")
        monkeypatch.setattr(signing, "SIGNING_CONFIG_PATH", broken)

        assert signing.load_signing_config() == {}

    def test_non_object_file_is_empty(self, monkeypatch, tmp_path):
        array = tmp_path / "signing.json"
        array.write_text(json.dumps([1, 2, 3]), encoding="utf-8")
        monkeypatch.setattr(signing, "SIGNING_CONFIG_PATH", array)

        assert signing.load_signing_config() == {}

    def test_timestamp_defaults_and_can_be_overridden(self, monkeypatch, tmp_path):
        monkeypatch.setattr(signing, "SIGNING_CONFIG_PATH", tmp_path / "absent.json")
        assert signing.timestamp_url() == signing.DEFAULT_TIMESTAMP_URL

        configured = tmp_path / "signing.json"
        configured.write_text(json.dumps({"timestamp_url": "http://tsa.local"}), encoding="utf-8")
        monkeypatch.setattr(signing, "SIGNING_CONFIG_PATH", configured)
        assert signing.timestamp_url() == "http://tsa.local"
