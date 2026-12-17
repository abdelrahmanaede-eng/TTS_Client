"""Version entry validation for build_installer.bat (scripts/set_version.py)."""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

_SPEC = importlib.util.spec_from_file_location(
    "set_version", Path(__file__).resolve().parent.parent / "scripts" / "set_version.py"
)
set_version_mod = importlib.util.module_from_spec(_SPEC)
assert _SPEC.loader is not None
_SPEC.loader.exec_module(set_version_mod)


def _config(tmp_path: Path, version: str = "1.9.8") -> Path:
    path = tmp_path / "config.py"
    path.write_text(f'APP_VERSION = "{version}"\nOTHER = 1\n', encoding="utf-8")
    return path


def test_a_higher_three_part_version_is_written(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = _config(tmp_path)
    monkeypatch.setattr(set_version_mod, "CONFIG_PATH", path)

    assert set_version_mod.set_version("1.9.9") == "1.9.9"
    assert set_version_mod.get_version() == "1.9.9"

    # Numeric comparison: 1.10.0 is higher than 1.9.9.
    assert set_version_mod.set_version("1.10.0") == "1.10.0"
    assert set_version_mod.get_version() == "1.10.0"


def test_a_lower_version_is_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = _config(tmp_path)
    monkeypatch.setattr(set_version_mod, "CONFIG_PATH", path)

    with pytest.raises(ValueError, match="lower than the current version"):
        set_version_mod.set_version("1.9.7")
    assert set_version_mod.get_version() == "1.9.8"


def test_the_same_version_is_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = _config(tmp_path)
    monkeypatch.setattr(set_version_mod, "CONFIG_PATH", path)

    with pytest.raises(ValueError, match="same as the current version"):
        set_version_mod.set_version("1.9.8")
    assert set_version_mod.get_version() == "1.9.8"


@pytest.mark.parametrize("bad", ["1.9", "1.9.8.1", "1.9.x", "abc", "1.9.8-beta"])
def test_only_three_dot_separated_numbers_are_accepted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bad: str
) -> None:
    path = _config(tmp_path)
    monkeypatch.setattr(set_version_mod, "CONFIG_PATH", path)

    with pytest.raises(ValueError, match="three numbers separated by dots"):
        set_version_mod.set_version(bad)
    assert set_version_mod.get_version() == "1.9.8"
