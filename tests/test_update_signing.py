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

import base64
import hashlib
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


# ----------------------------------------------------------------------
# The manifest's own signature: the updater half
# ----------------------------------------------------------------------


class TestManifestSigningPayload:
    def test_covers_every_field_except_the_signature(self):
        payload = updater.manifest_signing_payload(
            {"version": "1.0", "sha256": "ab", "signature": {"value": "x"}}
        )

        assert payload == b'{"sha256":"ab","version":"1.0"}'

    def test_key_order_and_whitespace_do_not_matter(self):
        first = updater.manifest_signing_payload({"b": 1, "a": [1, 2], "c": {"y": 1, "x": "e"}})
        second = updater.manifest_signing_payload({"c": {"x": "e", "y": 1}, "a": [1, 2], "b": 1})

        assert first == second

    def test_signer_and_client_agree_on_the_signed_bytes(self):
        """scripts/signing.py signs exactly what the shipped client verifies."""
        manifest = {"version": "1.8.2", "installer": "TimeTracker_Setup.exe", "sha256": "ab" * 32,
                    "notes": "notes", "signature": {"value": "sig", "certificate": "cert"}}

        assert updater.manifest_signing_payload(manifest) == signing.manifest_signing_payload(manifest)

    def test_editing_any_field_changes_the_payload(self):
        original = {"version": "1.0", "sha256": "a"}
        tampered = {"version": "1.0", "sha256": "b"}

        assert updater.manifest_signing_payload(original) != updater.manifest_signing_payload(tampered)


class TestVerifyManifestSignature:
    SIGNATURE = {"value": "c2ln", "certificate": "Y2VydA=="}

    def _answer(self, fake_powershell, trusted, valid, subject="CN=Bussma EA, O=Bussma"):
        calls, state = fake_powershell
        state["stdout"] = json.dumps({"Trusted": trusted, "Valid": valid, "Subject": subject}) + "\n"
        return fake_powershell

    def test_no_publisher_means_hash_only_trust(self, monkeypatch):
        def explode(*args, **kwargs):
            raise AssertionError("must not query the signature state")

        monkeypatch.setattr(updater.subprocess, "run", explode)

        assert updater.verify_manifest_signature({}, "") is True

    def test_unsigned_manifest_is_refused_without_a_query(self, fake_powershell):
        calls, _ = fake_powershell

        assert updater.verify_manifest_signature({"version": "9.9"}, "Bussma EA") is False
        assert calls == []

    def test_valid_trusted_matching_signer_is_accepted(self, fake_powershell):
        self._answer(fake_powershell, True, True)

        assert updater.verify_manifest_signature({"signature": self.SIGNATURE}, "Bussma EA") is True

    def test_untrusted_signer_is_refused(self, fake_powershell):
        """The root certificate is not installed on this machine."""
        self._answer(fake_powershell, False, True)

        assert updater.verify_manifest_signature({"signature": self.SIGNATURE}, "Bussma EA") is False

    def test_tampered_manifest_is_refused(self, fake_powershell):
        self._answer(fake_powershell, True, False)

        assert updater.verify_manifest_signature({"signature": self.SIGNATURE}, "Bussma EA") is False

    def test_wrong_publisher_is_refused(self, fake_powershell):
        self._answer(fake_powershell, True, True, "CN=Someone Else Ltd")

        assert updater.verify_manifest_signature({"signature": self.SIGNATURE}, "Bussma EA") is False

    def test_silence_is_refused(self, fake_powershell):
        calls, state = fake_powershell
        state["stdout"] = ""

        assert updater.verify_manifest_signature({"signature": self.SIGNATURE}, "Bussma EA") is False

    def test_inputs_travel_through_the_environment(self, fake_powershell):
        calls, _ = self._answer(fake_powershell, True, True)
        manifest = {"version": "1.0", "sha256": "ab", "signature": self.SIGNATURE}
        updater.verify_manifest_signature(manifest, "Bussma EA")

        command = calls[0]["args"][calls[0]["args"].index("-Command") + 1]
        assert command == updater._MANIFEST_VERIFY
        env = calls[0]["kwargs"]["env"]
        assert env["TT_CERT"] == "Y2VydA=="
        assert env["TT_SIG"] == "c2ln"
        assert env["TT_PAYLOAD"] == base64.b64encode(
            updater.manifest_signing_payload(manifest)
        ).decode("ascii")


class TestCheckForUpdateManifestGate:
    """A pinned publisher must have signed the manifest, not only the installer."""

    def _share(self, tmp_path):
        installer = tmp_path / "TimeTracker_Setup.exe"
        installer.write_bytes(b"fake installer")
        digest = updater.sha256_file(installer)
        (tmp_path / "version.json").write_text(
            json.dumps({"version": "9.0.0", "installer": installer.name, "sha256": digest}),
            encoding="utf-8",
        )
        return tmp_path

    def test_unsigned_manifest_is_offered_when_nothing_is_pinned(self, tmp_path, monkeypatch):
        def explode(*args, **kwargs):
            raise AssertionError("must not verify the manifest")

        monkeypatch.setattr(updater, "verify_manifest_signature", explode)

        assert updater.check_for_update(self._share(tmp_path), "1.0.0") is not None

    def test_pinned_publisher_rejects_a_manifest_without_signature(self, tmp_path, monkeypatch):
        monkeypatch.setattr(updater.sys, "platform", "win32")
        reasons = []

        info = updater.check_for_update(
            self._share(tmp_path), "1.0.0", on_reject=reasons.append, required_publisher="Bussma EA"
        )

        assert info is None
        assert reasons == ["manifest is not signed by the required publisher"]

    def test_pinned_publisher_accepts_a_verified_manifest(self, tmp_path, monkeypatch):
        monkeypatch.setattr(updater, "verify_manifest_signature", lambda manifest, publisher: publisher == "Bussma EA")

        info = updater.check_for_update(self._share(tmp_path), "1.0.0", required_publisher="Bussma EA")

        assert info is not None and info.version == "9.0.0"


# ----------------------------------------------------------------------
# scripts/signing.py -- the one-step release signer
# ----------------------------------------------------------------------


class TestFindSigntool:
    def _sdk(self, tmp_path, version):
        path = tmp_path / "Windows Kits" / "10" / "bin" / version / "x64"
        path.mkdir(parents=True)
        (path / "signtool.exe").write_bytes(b"")
        return path / "signtool.exe"

    def test_newest_versioned_sdk_folder_wins(self, monkeypatch, tmp_path):
        self._sdk(tmp_path, "10.0.19041.0")
        newest = self._sdk(tmp_path, "10.0.26100.0")
        monkeypatch.setattr(signing.shutil, "which", lambda name: None)
        monkeypatch.setattr(signing, "SIGNTOOL_CANDIDATES", ())
        monkeypatch.setattr(signing, "SIGNTOOL_SDK_DIRS", (str(tmp_path / "Windows Kits" / "10" / "bin"),))

        assert signing.find_signtool() == str(newest)

    def test_no_sdk_means_none(self, monkeypatch, tmp_path):
        monkeypatch.setattr(signing.shutil, "which", lambda name: None)
        monkeypatch.setattr(signing, "SIGNTOOL_CANDIDATES", ())
        monkeypatch.setattr(signing, "SIGNTOOL_SDK_DIRS", (str(tmp_path / "absent"),))

        assert signing.find_signtool() is None


class TestSignRelease:
    CERT = {"thumbprint": "AB" * 20, "subject": "CN=Bussma EA", "not_after": "2036-12-15", "source": "configured"}

    def _layout(self, monkeypatch, tmp_path):
        (tmp_path / "TimeTracker").mkdir()
        (tmp_path / "TimeTracker" / "TimeTracker.exe").write_bytes(b"app")
        installer = tmp_path / "TimeTracker_Setup.exe"
        installer.write_bytes(b"setup")
        monkeypatch.setattr(signing, "APP_EXE", tmp_path / "TimeTracker" / "TimeTracker.exe")
        monkeypatch.setattr(signing, "INSTALLER_EXE", installer)
        monkeypatch.setattr(signing, "LOCAL_MANIFEST", tmp_path / "version.json")
        return installer

    def _certificate(self, monkeypatch, cert=CERT):
        monkeypatch.setattr(signing, "resolve_certificate", lambda: cert)

    def test_no_certificate_reports_and_signs_nothing(self, monkeypatch, tmp_path):
        self._layout(monkeypatch, tmp_path)
        self._certificate(monkeypatch, None)
        monkeypatch.setattr(signing, "sign_file", lambda *a, **k: pytest.fail("must not sign"))

        report = signing.sign_release()

        assert report["signed"] == [] and report["manifest"] == ""
        assert any("no signing certificate" in problem for problem in report["failed"])

    def test_signs_both_binaries_then_writes_a_manifest_of_the_signed_bytes(self, monkeypatch, tmp_path):
        installer = self._layout(monkeypatch, tmp_path)
        self._certificate(monkeypatch)
        events = []
        monkeypatch.setattr(signing, "already_signed_by", lambda path, thumb: False)
        monkeypatch.setattr(signing, "sign_manifest", lambda manifest: {"value": "sig"})
        monkeypatch.setattr(
            signing,
            "signature_info",
            lambda path: {"status": "Valid", "subject": "CN=Bussma EA", "thumbprint": "AB" * 20},
        )
        monkeypatch.setattr(signing, "app_version", lambda: "1.8.2")

        def fake_sign(path, thumbprint):
            events.append(path.name)
            # Signing changes the file; the manifest hash must see the new bytes.
            path.write_bytes(path.read_bytes() + b"-signed")
            return True

        monkeypatch.setattr(signing, "sign_file", fake_sign)

        report = signing.sign_release()

        assert events == ["TimeTracker.exe", "TimeTracker_Setup.exe"]
        assert report["signed"] == events and report["failed"] == []
        assert report["manifest"] == "signed"
        manifest = json.loads((tmp_path / "version.json").read_text(encoding="utf-8"))
        assert manifest["sha256"] == signing.sha256_file(installer) == hashlib.sha256(b"setup-signed").hexdigest()
        assert manifest["signature"] == {"value": "sig"} and manifest["signed"] is True

    def test_files_already_signed_by_this_certificate_are_left_alone(self, monkeypatch, tmp_path):
        self._layout(monkeypatch, tmp_path)
        self._certificate(monkeypatch)
        monkeypatch.setattr(signing, "already_signed_by", lambda path, thumb: True)
        monkeypatch.setattr(signing, "sign_file", lambda *a, **k: pytest.fail("must not re-sign"))
        monkeypatch.setattr(signing, "sign_manifest", lambda manifest: None)

        report = signing.sign_release()

        assert report["signed"] == [] and report["failed"] == []
        assert all("already signed" in name for name in report["skipped"])
        assert report["manifest"] == "unsigned"

    def test_a_signing_failure_is_reported_not_hidden(self, monkeypatch, tmp_path):
        self._layout(monkeypatch, tmp_path)
        self._certificate(monkeypatch)
        monkeypatch.setattr(signing, "already_signed_by", lambda path, thumb: False)
        monkeypatch.setattr(signing, "sign_file", lambda path, thumb: False)

        report = signing.sign_release(include_manifest=False)

        assert report["failed"] == [
            "signing failed: " + str(tmp_path / "TimeTracker" / "TimeTracker.exe"),
            "signing failed: " + str(tmp_path / "TimeTracker_Setup.exe"),
        ]

    def test_missing_installer_is_a_failure_missing_app_is_only_a_skip(self, monkeypatch, tmp_path):
        installer = self._layout(monkeypatch, tmp_path)
        signing.APP_EXE.unlink()
        installer.unlink()
        self._certificate(monkeypatch)

        report = signing.sign_release(include_manifest=False)

        assert report["failed"] == [f"not found: {installer}"]
        assert report["skipped"] == ["TimeTracker.exe not built"]


class TestAlreadySignedBy:
    def test_valid_or_untrusted_root_both_count_as_signed(self, monkeypatch):
        for status in ("Valid", "NotTrusted", "UnknownError"):
            monkeypatch.setattr(
                signing,
                "signature_info",
                lambda path, status=status: {"status": status, "subject": "", "thumbprint": "AB" * 20},
            )
            assert signing.already_signed_by(Path("Setup.exe"), "ab" * 20) is True

    def test_other_certificate_or_broken_signature_does_not(self, monkeypatch):
        monkeypatch.setattr(
            signing, "signature_info", lambda path: {"status": "Valid", "subject": "", "thumbprint": "CD" * 20}
        )
        assert signing.already_signed_by(Path("Setup.exe"), "AB" * 20) is False
        monkeypatch.setattr(
            signing, "signature_info", lambda path: {"status": "HashMismatch", "subject": "", "thumbprint": "AB" * 20}
        )
        assert signing.already_signed_by(Path("Setup.exe"), "AB" * 20) is False


class TestVerifyManifestSignatureReporting:
    SIGNED = {"signature": {"value": "s", "certificate": "c"}}

    def test_unsigned_manifest(self):
        ok, reason = signing.verify_manifest_signature({"version": "1.0"})

        assert ok is False and "no signature" in reason

    def test_reports_untrusted_root(self, monkeypatch):
        monkeypatch.setattr(
            signing,
            "_powershell_json",
            lambda script, env_extra: {"trusted": False, "valid": True, "subject": "CN=Bussma EA"},
        )

        ok, reason = signing.verify_manifest_signature(self.SIGNED)

        assert ok is False and "not trusted" in reason

    def test_reports_a_tampered_manifest(self, monkeypatch):
        monkeypatch.setattr(
            signing,
            "_powershell_json",
            lambda script, env_extra: {"trusted": True, "valid": False, "subject": "CN=Bussma EA"},
        )

        ok, reason = signing.verify_manifest_signature(self.SIGNED)

        assert ok is False and "does not match" in reason

    def test_reports_publisher_mismatch(self, monkeypatch):
        monkeypatch.setattr(
            signing,
            "_powershell_json",
            lambda script, env_extra: {"trusted": True, "valid": True, "subject": "CN=Other Co"},
        )

        ok, reason = signing.verify_manifest_signature(self.SIGNED, "Bussma EA")

        assert ok is False and "does not contain" in reason

    def test_accepts_a_trusted_matching_signature(self, monkeypatch):
        monkeypatch.setattr(
            signing,
            "_powershell_json",
            lambda script, env_extra: {"trusted": True, "valid": True, "subject": "CN=Bussma EA, O=Bussma"},
        )

        ok, reason = signing.verify_manifest_signature(self.SIGNED, "Bussma EA")

        assert ok is True and "signed by" in reason


class TestCommonName:
    def test_extracts_cn(self):
        assert signing.common_name("CN=Bussma EA, O=Bussma, C=EG") == "Bussma EA"

    def test_falls_back_to_the_subject(self):
        assert signing.common_name("O=Bussma") == "O=Bussma"
        assert signing.common_name("") == ""
