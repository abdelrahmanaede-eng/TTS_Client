"""Regression tests for the Remote Active banner's Hide button."""

from __future__ import annotations

import threading
import tkinter as tk
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest import mock

from time_tracker.ui import tray as tray_module
from time_tracker.ui.banner import MissingClockinBanner


def test_duration_timer_is_registered_on_the_toplevel() -> None:
    # An ``after`` registered on a child label makes Toplevel.destroy() raise
    # "can't delete Tcl command", leaving the banner stuck on screen.
    banner = object.__new__(MissingClockinBanner)
    banner._window = mock.MagicMock()
    banner._live_timer_id = None
    banner._start_utc = datetime.now(timezone.utc)
    label = mock.MagicMock()

    with mock.patch("time_tracker.ui.banner.tk.Label", return_value=label):
        banner._tick_duration(mock.MagicMock(), "en")

    banner._window.after.assert_called_once()
    label.after.assert_not_called()


def test_close_hides_window_even_when_destroy_fails() -> None:
    banner = object.__new__(MissingClockinBanner)
    window = mock.MagicMock()
    window.destroy.side_effect = tk.TclError("can't delete Tcl command")
    banner._window = window
    banner._live_timer_id = "after#1"
    banner._start_utc = datetime.now(timezone.utc)

    banner.close()

    assert banner._window is None
    assert banner._live_timer_id is None
    window.withdraw.assert_called_once()
    window.after_cancel.assert_called_once_with("after#1")
    window.destroy.assert_called_once()


def test_warning_banner_gets_hide_callback_when_it_switches_to_remote() -> None:
    app = object.__new__(tray_module.TrayApp)
    app._mc_banner = None
    app._mc_banner_lock = threading.Lock()
    app._mc_state_machine = SimpleNamespace(remote_active_info=None)
    app.config = SimpleNamespace(language="en")
    banner = mock.MagicMock()

    with (
        mock.patch.object(tray_module, "get_ui_root", return_value=mock.MagicMock()),
        mock.patch.object(tray_module, "MissingClockinBanner", return_value=banner),
    ):
        app._show_missing_clockin_banner("en", "Project")
        app._show_remote_active_banner("en", "Project", "att-1")

    banner.set_on_hide.assert_called_once_with(app._handle_mc_hide)
    banner.switch_to_remote_active.assert_called_once()
