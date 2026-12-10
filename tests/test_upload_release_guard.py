"""The uploader refuses to publish an installer older than the code.

Publishing a stale ``dist/TimeTracker_Setup.exe`` is silent and expensive:
``version.json`` advertises the new version, every client installs the old
build, reads the old ``APP_VERSION``, and updates again on the next check. The
symptom looks like a broken updater, and the only fix is a rebuild nobody knows
they needed. These tests pin the guard that catches it before the upload.
"""

from __future__ import annotations

import importlib.util
import os
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture(scope="module")
def uploader():
    spec = importlib.util.spec_from_file_location(
        "upload_release_under_test", ROOT / "scripts" / "upload_release.py"
    )
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def _age(path: Path, seconds_ago: float) -> None:
    """Set an mtime relative to now, so the test never depends on the clock."""
    stamp = os.stat(path).st_mtime - seconds_ago
    os.utime(path, (stamp, stamp))


def _project(tmp_path: Path, *, source_age: float, installer_age: float) -> tuple[Path, Path]:
    (tmp_path / "time_tracker").mkdir()
    source = tmp_path / "time_tracker" / "main.py"
    source.write_text("APP_VERSION = '1.6.7'\n", encoding="utf-8")
    _age(source, source_age)

    dist = tmp_path / "dist"
    dist.mkdir()
    installer = dist / "TimeTracker_Setup.exe"
    installer.write_bytes(b"MZ")
    _age(installer, installer_age)
    return source, installer


def test_a_fresh_installer_passes(uploader, tmp_path: Path) -> None:
    # Built one minute ago, sources touched two hours ago.
    _source, installer = _project(tmp_path, source_age=7200, installer_age=60)
    assert uploader.stale_installer_reason(installer, tmp_path) == ""


def test_an_installer_older_than_the_code_is_refused(uploader, tmp_path: Path) -> None:
    _source, installer = _project(tmp_path, source_age=60, installer_age=7200)
    reason = uploader.stale_installer_reason(installer, tmp_path)

    assert reason, "a stale installer must be refused"
    assert "build_installer.bat" in reason, "the message must say how to fix it"
    assert "main.py" in reason, "the message must name the file that changed"
    assert uploader.APP_VERSION in reason, "the message must name the version at risk"


def test_a_source_edited_after_the_build_is_caught(uploader, tmp_path: Path) -> None:
    """The exact trap: bump the version, forget to rebuild, upload anyway."""
    source, installer = _project(tmp_path, source_age=3600, installer_age=300)
    assert uploader.stale_installer_reason(installer, tmp_path) == ""

    source.write_text("APP_VERSION = '1.6.8'\n", encoding="utf-8")
    assert uploader.stale_installer_reason(installer, tmp_path) != ""


def test_a_project_with_no_build_inputs_never_blocks(uploader, tmp_path: Path) -> None:
    dist = tmp_path / "dist"
    dist.mkdir()
    installer = dist / "TimeTracker_Setup.exe"
    installer.write_bytes(b"MZ")

    assert uploader.stale_installer_reason(installer, tmp_path) == ""


def test_a_missing_installer_is_reported_not_raised(uploader, tmp_path: Path) -> None:
    _source, installer = _project(tmp_path, source_age=10, installer_age=10)
    installer.unlink()

    reason = uploader.stale_installer_reason(installer, tmp_path)
    assert reason.startswith("cannot read"), reason


def test_the_escape_hatch_exists_for_a_deliberate_republish(uploader) -> None:
    """A rebuild that produces identical bytes still has an older mtime."""
    parser_source = (ROOT / "scripts" / "upload_release.py").read_text(encoding="utf-8")
    assert "--allow-stale" in parser_source
    assert "args.allow_stale" in parser_source


def test_the_guard_covers_the_files_that_go_into_the_build(uploader) -> None:
    patterns = uploader.BUILD_INPUT_PATTERNS
    assert any("time_tracker" in p for p in patterns)
    assert any("installer.iss" in p for p in patterns)
    assert any("TimeTracker.spec" in p for p in patterns)
