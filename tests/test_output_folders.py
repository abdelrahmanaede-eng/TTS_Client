"""Where the Desktop writes the dashboard and the diagnostics bundle.

Bug F4 (E2E 2026-12-11): both went to ``Documents\\TimeTracker`` — one folder
shared by every profile on the machine — so a second profile (or a test run)
overwrote the first one's files. They belong in the app data folder, which is
per profile, with Documents kept as the fallback for an install where AppData is
unwritable.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from time_tracker.reporting import visualizer
from time_tracker.system import logging_setup


def _profile(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, name: str) -> Path:
    """Point both writers at one profile's app data folder."""
    app_dir = tmp_path / name
    app_dir.mkdir()
    monkeypatch.setattr(visualizer, "get_app_dir", lambda: app_dir)
    monkeypatch.setattr(logging_setup, "get_app_dir", lambda: app_dir)
    return app_dir


def test_the_dashboard_lives_in_the_app_data_folder(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    app_dir = _profile(monkeypatch, tmp_path, "profile-a")

    path = visualizer.get_dashboard_html_path()

    assert path.parent == app_dir / "Dashboard"
    assert path.name == "Dashboard.html"


def test_the_diagnostics_bundle_lives_in_the_app_data_folder(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    app_dir = _profile(monkeypatch, tmp_path, "profile-a")

    assert logging_setup.get_diagnostics_dir() == app_dir / "Diagnostics"


def test_two_profiles_do_not_share_the_same_files(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    first = _profile(monkeypatch, tmp_path, "profile-a")
    first_dashboard = visualizer.get_dashboard_html_path()
    first_diagnostics = logging_setup.get_diagnostics_dir()

    second = _profile(monkeypatch, tmp_path, "profile-b")
    second_dashboard = visualizer.get_dashboard_html_path()
    second_diagnostics = logging_setup.get_diagnostics_dir()

    assert first_dashboard != second_dashboard
    assert first_diagnostics != second_diagnostics
    assert second_dashboard.is_relative_to(second) and first_dashboard.is_relative_to(first)
