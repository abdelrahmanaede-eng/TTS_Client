"""Tests for the local (offline) auto-update support (Part B5)."""

from __future__ import annotations

import json
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

import time_tracker.system.updater as updater
from time_tracker.system.updater import (
    check_for_update,
    is_newer,
    launch_installer,
    parse_version,
    sha256_file,
    verify_sha256,
)

INSTALLER_BYTES = b"fake installer payload"


class TestVersionComparison(unittest.TestCase):
    def test_parse_version(self) -> None:
        self.assertEqual(parse_version("1.3.0"), (1, 3))
        self.assertEqual(parse_version("v2.0.1.4"), (2, 0, 1, 4))
        self.assertEqual(parse_version(""), (0,))

    def test_is_newer(self) -> None:
        self.assertTrue(is_newer("1.4.0", "1.3.0"))
        self.assertTrue(is_newer("2.0", "1.9.9"))
        self.assertFalse(is_newer("1.3.0", "1.3.0"))
        self.assertFalse(is_newer("1.2.9", "1.3.0"))


class TestLocalUpdateSource(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.share = Path(self.tmp_dir.name)
        self.installer = self.share / "TimeTracker_Setup_1.4.0.exe"
        self.installer.write_bytes(INSTALLER_BYTES)
        self.digest = sha256_file(self.installer)
        self.write_manifest({"version": "1.4.0", "installer": self.installer.name, "sha256": self.digest})

    def tearDown(self) -> None:
        self.tmp_dir.cleanup()

    def write_manifest(self, payload: dict | str) -> None:
        text = payload if isinstance(payload, str) else json.dumps(payload)
        (self.share / "version.json").write_text(text, encoding="utf-8")

    def test_detects_newer_version(self) -> None:
        info = check_for_update(self.share, "1.3.0")
        assert info is not None
        self.assertEqual(info.version, "1.4.0")
        self.assertEqual(info.installer_path, self.installer.resolve())
        self.assertEqual(info.sha256, self.digest)

    def test_same_or_older_version_ignored(self) -> None:
        self.assertIsNone(check_for_update(self.share, "1.4.0"))
        self.assertIsNone(check_for_update(self.share, "1.5.0"))

    def test_empty_source_disabled(self) -> None:
        self.assertIsNone(check_for_update("", "1.0.0"))
        self.assertIsNone(check_for_update("   ", "1.0.0"))

    def test_missing_or_invalid_manifest(self) -> None:
        (self.share / "version.json").unlink()
        self.assertIsNone(check_for_update(self.share, "1.0.0"))

        self.write_manifest("{not json")
        self.assertIsNone(check_for_update(self.share, "1.0.0"))

    def test_checksum_mismatch_is_refused(self) -> None:
        self.write_manifest({"version": "1.4.0", "installer": self.installer.name, "sha256": "0" * 64})
        self.assertIsNone(check_for_update(self.share, "1.0.0"))

    def test_missing_sha_is_refused(self) -> None:
        self.write_manifest({"version": "1.4.0", "installer": self.installer.name})
        self.assertIsNone(check_for_update(self.share, "1.0.0"))

    def test_missing_installer_is_refused(self) -> None:
        self.installer.unlink()
        self.assertIsNone(check_for_update(self.share, "1.0.0"))

    def test_verify_sha256(self) -> None:
        self.assertTrue(verify_sha256(self.installer, self.digest.upper()))
        self.assertFalse(verify_sha256(self.installer, "abc"))
        self.assertFalse(verify_sha256(self.installer, ""))

    def test_launch_installer_silently(self) -> None:
        info = check_for_update(self.share, "1.0.0")
        assert info is not None
        with mock.patch.object(updater.subprocess, "Popen") as popen:
            self.assertTrue(launch_installer(info))
        popen.assert_called_once()
        args = popen.call_args[0][0]
        # Windows may hand back an 8.3 short path for temp folders; compare names.
        self.assertEqual(Path(args[0]).name, self.installer.name)
        self.assertTrue(Path(args[0]).exists())
        self.assertIn("/VERYSILENT", args)
        self.assertIn("/SUPPRESSMSGBOXES", args)

    def test_launch_installer_starts_manual_open_prompt(self) -> None:
        info = check_for_update(self.share, "1.0.0")
        assert info is not None
        installer_process = mock.Mock(pid=1234)
        with (
            mock.patch.object(updater.subprocess, "Popen", return_value=installer_process),
            mock.patch.object(updater, "_launch_post_update_prompt", return_value=True) as prompt,
        ):
            self.assertTrue(launch_installer(info, prompt_after_install=True, language="ar"))
        prompt.assert_called_once_with(1234, Path(updater.sys.executable).resolve(), "ar")

    def test_launch_refuses_tampered_installer(self) -> None:
        info = check_for_update(self.share, "1.0.0")
        assert info is not None
        self.installer.write_bytes(b"tampered")
        with mock.patch.object(updater.subprocess, "Popen") as popen:
            self.assertFalse(launch_installer(info))
        popen.assert_not_called()


class TestOnlineUpdateSource(unittest.TestCase):
    def test_normalize_update_source(self) -> None:
        self.assertEqual(
            updater.normalize_update_source("owner/repo"),
            "https://raw.githubusercontent.com/owner/repo/main/version.json",
        )
        self.assertEqual(
            updater.normalize_update_source("https://github.com/owner/repo"),
            "https://raw.githubusercontent.com/owner/repo/main/version.json",
        )
        self.assertEqual(
            updater.normalize_update_source("https://example.com/manifest.json"),
            "https://example.com/manifest.json",
        )
        self.assertEqual(
            updater.normalize_update_source("C:\\Updates"),
            "C:\\Updates",
        )

    def test_online_update_detected(self) -> None:
        manifest = {
            "version": "1.5.0",
            "installer": "TimeTracker_Setup.exe",
            "download_url": "https://example.com/releases/TimeTracker_Setup.exe",
            "sha256": "a" * 64,
            "notes": "Bug fixes",
        }
        with mock.patch.object(updater, "read_manifest", return_value=manifest):
            info = check_for_update("https://example.com/version.json", "1.4.0")
            assert info is not None
            self.assertEqual(info.version, "1.5.0")
            self.assertEqual(info.download_url, "https://example.com/releases/TimeTracker_Setup.exe")
            self.assertEqual(info.sha256, "a" * 64)
            self.assertEqual(info.notes, "Bug fixes")

    def test_fallback_download_url_keeps_the_dotted_release_tag(self) -> None:
        """No ``download_url`` in the manifest must still point at the real tag.

        ``build_installer.bat`` writes ``version.json`` without ``download_url``,
        so this fallback is the normal path for a locally built release. The tag
        is ``v1.5.4``; ``safe_version_slug`` turns it into ``v1_5_4``, which 404s.
        """
        manifest = {
            "version": "1.5.4",
            "installer": "TimeTracker_Setup.exe",
            "sha256": "a" * 64,
        }
        with mock.patch.object(updater, "read_manifest", return_value=manifest):
            info = check_for_update(
                "https://raw.githubusercontent.com/owner/repo/main/version.json", "1.5.3"
            )
        assert info is not None
        self.assertEqual(
            info.download_url,
            "https://github.com/owner/repo/releases/download/v1.5.4/TimeTracker_Setup.exe",
        )
        self.assertNotIn("v1_5_4", info.download_url)

    def test_fallback_download_url_accepts_a_v_prefixed_version(self) -> None:
        manifest = {"version": "v2.0.1", "installer": "Setup.exe", "sha256": "b" * 64}
        with mock.patch.object(updater, "read_manifest", return_value=manifest):
            info = check_for_update(
                "https://raw.githubusercontent.com/owner/repo/main/version.json", "1.9.9"
            )
        assert info is not None
        self.assertEqual(
            info.download_url,
            "https://github.com/owner/repo/releases/download/v2.0.1/Setup.exe",
        )

    def test_download_installer_verification(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            dest = Path(tmp_dir) / "downloaded.exe"
            data = b"installer download test content"
            expected_hash = hashlib_hash = updater.hashlib.sha256(data).hexdigest()

            # Mock the updater's redirect-safe opener
            mock_resp = mock.MagicMock()
            mock_resp.headers = {"Content-Length": str(len(data))}
            mock_resp.read.side_effect = [data, b""]
            mock_resp.__enter__.return_value = mock_resp

            with mock.patch.object(updater, "urlopen", return_value=mock_resp):
                # Valid hash
                self.assertTrue(updater.download_installer("https://example.com/app.exe", dest, expected_hash))
                self.assertTrue(dest.exists())
                self.assertEqual(dest.read_bytes(), data)

                # Invalid hash should fail and clean up
                mock_resp.read.side_effect = [data, b""]
                dest.unlink(missing_ok=True)
                self.assertFalse(updater.download_installer("https://example.com/app.exe", dest, "0" * 64))
                self.assertFalse(dest.exists())

    def test_read_manifest_github_raw_bypasses_cache_via_api(self) -> None:
        raw_url = "https://raw.githubusercontent.com/owner/repo/main/version.json"
        manifest_data = b'{"version": "1.5.0", "sha256": "' + b"0" * 64 + b'"}'

        mock_resp = mock.MagicMock()
        mock_resp.read.return_value = manifest_data
        mock_resp.__enter__.return_value = mock_resp

        with mock.patch.object(updater, "urlopen", return_value=mock_resp) as mock_urlopen:
            result = updater.read_manifest(raw_url)
            self.assertIsNotNone(result)
            self.assertEqual(result["version"], "1.5.0")
            # Verify the first call targeted the GitHub API with no-cache headers
            called_req = mock_urlopen.call_args[0][0]
            self.assertIn("api.github.com/repos/owner/repo/contents/version.json", called_req.full_url)
            self.assertIn("_nocache=", called_req.full_url)
            self.assertEqual(called_req.headers.get("Pragma"), "no-cache")
            self.assertEqual(called_req.headers.get("Cache-control"), "no-cache, no-store, must-revalidate")

    def test_read_manifest_fallback_appends_nocache(self) -> None:
        raw_url = "https://raw.githubusercontent.com/owner/repo/main/version.json"
        manifest_data = b'{"version": "1.5.0", "sha256": "' + b"0" * 64 + b'"}'

        mock_api_resp = mock.MagicMock()
        # First call (GitHub API) fails with 403 / rate limit
        mock_resp_fallback = mock.MagicMock()
        mock_resp_fallback.read.return_value = manifest_data
        mock_resp_fallback.__enter__.return_value = mock_resp_fallback

        with mock.patch.object(updater, "urlopen", side_effect=[urllib.error.HTTPError(raw_url, 403, "Rate limit", {}, None), mock_resp_fallback]) as mock_urlopen:
            result = updater.read_manifest(raw_url)
            self.assertIsNotNone(result)
            self.assertEqual(result["version"], "1.5.0")
            self.assertEqual(mock_urlopen.call_count, 2)
            fallback_req = mock_urlopen.call_args_list[1][0][0]
            self.assertIn("raw.githubusercontent.com", fallback_req.full_url)
            self.assertIn("_nocache=", fallback_req.full_url)


class TestAutoRelaunchAndSilentUpdate(unittest.TestCase):
    def test_launch_installer_auto_relaunch_cleans_only_temp_installer(self) -> None:
        with tempfile.TemporaryDirectory() as share_dir:
            share_installer = Path(share_dir) / "TimeTracker_Setup.exe"
            share_installer.write_bytes(b"installer-bytes")
            digest = sha256_file(share_installer)
            proc = mock.Mock(pid=4321)

            with (
                mock.patch.object(updater.subprocess, "Popen", return_value=proc),
                mock.patch.object(updater, "_launch_post_update_prompt", return_value=True) as prompt,
            ):
                # share_dir is inside tempfile.gettempdir(), so mock gettempdir to a different dir
                with mock.patch.object(updater.tempfile, "gettempdir", return_value=str(Path(share_dir) / "other_temp")):
                    self.assertTrue(
                        launch_installer(
                            share_installer,
                            sha256=digest,
                            auto_relaunch=True,
                            cleanup_temp_installer=True,
                            language="ar",
                        )
                    )
            prompt.assert_called_once_with(
                4321,
                Path(updater.sys.executable).resolve(),
                "ar",
                auto_relaunch=True,
                cleanup_installer_path=None,
            )

    def test_launch_installer_auto_relaunch_passes_temp_cleanup_path(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            temp_installer = Path(tmp_dir) / "TimeTracker_Setup_1_9_0.exe"
            temp_installer.write_bytes(b"installer-bytes")
            digest = sha256_file(temp_installer)
            proc = mock.Mock(pid=5678)

            with (
                mock.patch.object(updater.subprocess, "Popen", return_value=proc),
                mock.patch.object(updater, "_launch_post_update_prompt", return_value=True) as prompt,
                mock.patch.object(updater.tempfile, "gettempdir", return_value=tmp_dir),
            ):
                self.assertTrue(
                    launch_installer(
                        temp_installer,
                        sha256=digest,
                        auto_relaunch=True,
                        cleanup_temp_installer=True,
                        language="en",
                    )
                )
            prompt.assert_called_once_with(
                5678,
                Path(updater.sys.executable).resolve(),
                "en",
                auto_relaunch=True,
                cleanup_installer_path=temp_installer.resolve(),
            )

    def test_post_update_prompt_passes_auto_relaunch_flags(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            scripts_dir = root / "scripts"
            scripts_dir.mkdir()
            (scripts_dir / "post_update_prompt.ps1").write_text("Write-Output 'ok'", encoding="utf-8")
            cleanup_path = root / "TimeTracker_Setup.exe"

            with (
                mock.patch.object(updater, "get_app_root", return_value=root),
                mock.patch.object(updater.subprocess, "Popen") as popen,
            ):
                ok = updater._launch_post_update_prompt(
                    999,
                    root / "TimeTracker.exe",
                    "ar",
                    auto_relaunch=True,
                    cleanup_installer_path=cleanup_path,
                )
            self.assertTrue(ok)
            cmd = popen.call_args[0][0]
            self.assertIn("-AutoRelaunch", cmd)
            self.assertIn("-CleanupInstallerPath", cmd)
            self.assertIn(str(cleanup_path), cmd)

    def test_post_update_prompt_strips_duplicate_bom(self) -> None:
        """The bundled script is executed in place with exactly one UTF-8 BOM.

        PowerShell 5.1 reads a BOM-less .ps1 as ANSI (mangling the Arabic
        prompt), so the shipped file carries one BOM and is never copied to
        %TEMP% -- running the installed copy closes the tampering window.
        """
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            scripts_dir = root / "scripts"
            scripts_dir.mkdir()
            (scripts_dir / "post_update_prompt.ps1").write_bytes(
                b"\xef\xbb\xbfparam([int]$InstallerProcessId)"
            )
            launched: list[Path] = []

            def fake_popen(cmd, **_kwargs):
                file_idx = cmd.index("-File") + 1
                launched.append(Path(cmd[file_idx]))
                return mock.Mock(pid=1)

            with (
                mock.patch.object(updater, "get_app_root", return_value=root),
                mock.patch.object(updater.subprocess, "Popen", side_effect=fake_popen),
            ):
                ok = updater._launch_post_update_prompt(999, root / "TimeTracker.exe", "en", auto_relaunch=True)
            self.assertTrue(ok)
            self.assertEqual(launched, [scripts_dir / "post_update_prompt.ps1"])
            content = launched[0].read_bytes()
            self.assertTrue(content.startswith(b"\xef\xbb\xbfparam("))
            self.assertFalse(content.startswith(b"\xef\xbb\xbf\xef\xbb\xbf"))

    def test_bundled_post_update_script_has_one_bom(self) -> None:
        script = Path(updater.__file__).resolve().parent.parent.parent / "scripts" / "post_update_prompt.ps1"
        data = script.read_bytes()
        self.assertTrue(data.startswith(b"\xef\xbb\xbf"))
        self.assertFalse(data.startswith(b"\xef\xbb\xbf\xef\xbb\xbf"))

    def test_tray_auto_update_runs_silently_even_in_autostart(self) -> None:
        from time_tracker.core.config import Config
        from time_tracker.ui import tray as tray_mod

        fake_tray = mock.MagicMock()
        fake_tray.config = Config(auto_update_enabled=True, language="ar")
        fake_tray.launch_mode = "autostart"
        fake_tray._quit_in_progress = False
        fake_tray._update_in_progress = False
        fake_tray._update_in_progress_lock = __import__("threading").Lock()

        info = updater.UpdateInfo(
            version="9.9.9",
            download_url="https://example.com/TimeTracker_Setup.exe",
            sha256="a" * 64,
        )

        with (
            mock.patch.object(tray_mod, "download_installer", return_value=True) as dl_mock,
            mock.patch.object(tray_mod, "launch_installer", return_value=True) as launch_mock,
            mock.patch.object(tray_mod, "show_update_dialog_async") as dialog_mock,
        ):
            # Run worker synchronously by patching Thread
            class SyncThread:
                def __init__(self, target=None, **_kwargs):
                    self._target = target

                def start(self):
                    self._target()

            with mock.patch.object(tray_mod.threading, "Thread", SyncThread):
                tray_mod.TrayApp._on_update_available(fake_tray, info, is_manual=False)
                # _start_silent_auto_update was called on fake_tray? No, call real method:
                fake_tray._start_silent_auto_update.assert_called_once_with(info)
                tray_mod.TrayApp._start_silent_auto_update(fake_tray, info)

        dl_mock.assert_called_once()
        launch_mock.assert_called_once()
        self.assertTrue(launch_mock.call_args.kwargs.get("auto_relaunch"))
        self.assertFalse(launch_mock.call_args.kwargs.get("prompt_after_install"))
        self.assertTrue(launch_mock.call_args.kwargs.get("cleanup_temp_installer"))
        fake_tray._quit_for_update.assert_called_once()
        dialog_mock.assert_not_called()

    def test_tray_manual_update_preserves_dialog_flow(self) -> None:
        from time_tracker.core.config import Config
        from time_tracker.ui import tray as tray_mod

        fake_tray = mock.MagicMock()
        fake_tray.config = Config(auto_update_enabled=True, language="en")
        fake_tray.launch_mode = "manual"

        info = updater.UpdateInfo(
            version="9.9.9",
            download_url="https://example.com/TimeTracker_Setup.exe",
            sha256="a" * 64,
        )

        with mock.patch.object(tray_mod, "show_update_dialog_async") as dialog_mock:
            tray_mod.TrayApp._on_update_available(fake_tray, info, is_manual=True)

        dialog_mock.assert_called_once()
        fake_tray._start_silent_auto_update.assert_not_called()


if __name__ == "__main__":
    unittest.main()
