"""Wiring tests for tray actions that are only reachable by clicking a menu item.

The tray builds its menu from ``self._...`` callables, so a missing module-level
import is invisible to every other test: the action simply fails at click time
with a ``NameError`` that the action's own ``except Exception`` turns into a
generic "it did not work" notification. ``create_diagnostics_bundle`` shipped
like that, which meant the only support artefact the app can produce never got
written. These tests execute the real handlers so that class of regression
fails here instead of on an employee's machine.
"""

from __future__ import annotations

import os
from pathlib import Path
from types import SimpleNamespace

from time_tracker.ui import tray as tray_module


class _InlineThread:
    """Runs the worker on ``start()`` so a handler can be asserted synchronously."""

    def __init__(self, target=None, name=None, daemon=None, args=(), kwargs=None):
        self._target = target
        self._args = args
        self._kwargs = kwargs or {}

    def start(self) -> None:
        if self._target is not None:
            self._target(*self._args, **self._kwargs)


def _bare_tray_app(tmp_path: Path, notifications: list[tuple[str, str]]):
    """A TrayApp without its tray/threads: only the attributes a handler reads."""
    app = object.__new__(tray_module.TrayApp)
    app.config = SimpleNamespace(language="en")
    app.tracker = SimpleNamespace(current_status="Active")
    app.db = SimpleNamespace(db_path=tmp_path / "data.db")
    app._on_notification = lambda message, title: notifications.append((message, title))
    return app


def test_diagnostics_action_is_wired(monkeypatch, tmp_path) -> None:
    """The handler must call the real builder, not raise ``NameError``."""
    assert hasattr(tray_module, "create_diagnostics_bundle"), (
        "tray.py uses create_diagnostics_bundle but never imports it"
    )

    bundle = tmp_path / "diagnostics.zip"
    bundle.write_bytes(b"PK")
    captured: dict[str, object] = {}

    def fake_bundle(extra=None):
        captured["extra"] = dict(extra or {})
        return bundle

    monkeypatch.setattr(tray_module, "create_diagnostics_bundle", fake_bundle)
    monkeypatch.setattr(tray_module.threading, "Thread", _InlineThread)
    monkeypatch.setattr(os, "startfile", lambda _path: None, raising=False)

    notifications: list[tuple[str, str]] = []
    app = _bare_tray_app(tmp_path, notifications)

    app._create_diagnostics()

    assert captured["extra"]["current_status"] == "Active"
    assert captured["extra"]["database"].endswith("data.db")
    assert notifications, "the employee is never told the bundle was created"
    assert "diagnostics.zip" in notifications[0][0]


def test_diagnostics_failure_is_reported(monkeypatch, tmp_path) -> None:
    """A builder failure must still notify, with the reason instead of a crash."""

    def failing_bundle(extra=None):
        raise OSError("disk full")

    monkeypatch.setattr(tray_module, "create_diagnostics_bundle", failing_bundle)
    monkeypatch.setattr(tray_module.threading, "Thread", _InlineThread)

    notifications: list[tuple[str, str]] = []
    app = _bare_tray_app(tmp_path, notifications)

    app._create_diagnostics()

    assert notifications, "a failed bundle must not be silent"
    assert "disk full" in notifications[0][0]


def test_tray_module_has_no_unresolved_globals() -> None:
    """Every name the tray module dereferences at run time must exist on it.

    ``pyflakes`` reports this statically, but it is an optional developer tool;
    this check keeps the guarantee inside the test suite.
    """
    missing = [
        name
        for name in (
            "create_diagnostics_bundle",
            "describe_exception",
            "get_log_dir",
            "open_log_folder",
            "log_throttled",
            "set_level",
        )
        if not hasattr(tray_module, name)
    ]
    assert missing == [], f"tray.py references names it never imported: {missing}"
