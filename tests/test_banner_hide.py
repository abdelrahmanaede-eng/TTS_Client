"""Regression tests for the Remote Active banner's Hide button."""

from __future__ import annotations

import threading
import tkinter as tk
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest import mock

from time_tracker.ui import banner as banner_module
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


def test_dismiss_closes_the_window_and_reports_it() -> None:
    # The ✕ button is the only way out of a topmost banner during a break, so
    # it must close the window *and* tell the state machine to stay quiet.
    banner = object.__new__(MissingClockinBanner)
    banner._window = mock.MagicMock()
    banner._live_timer_id = None
    banner._start_utc = None
    fired = threading.Event()
    banner._on_dismiss = fired.set

    banner._handle_dismiss()

    assert banner._window is None
    assert fired.wait(timeout=2.0)


def test_warning_banner_is_created_with_a_dismiss_callback() -> None:
    app = object.__new__(tray_module.TrayApp)
    app._mc_banner = None
    app._mc_banner_lock = threading.Lock()

    with (
        mock.patch.object(tray_module, "get_ui_root", return_value=mock.MagicMock()),
        mock.patch.object(tray_module, "MissingClockinBanner") as banner_cls,
    ):
        app._show_missing_clockin_banner("en", "Project")

    assert banner_cls.call_args.kwargs["on_dismiss"] == app._handle_mc_dismiss


def test_dismissing_the_banner_is_recorded_for_the_shift() -> None:
    app = object.__new__(tray_module.TrayApp)
    app._mc_banner = mock.MagicMock()
    app._mc_banner_lock = threading.Lock()
    app._mc_state_machine = mock.MagicMock()
    app._server_state_lock = threading.Lock()
    app._server_snapshot = None

    app._handle_mc_dismiss()

    app._mc_state_machine.set_dismissed.assert_called_once_with("unknown")
    assert app._mc_banner is None


def test_auto_closed_banner_explains_the_automatic_clock_out() -> None:
    """An automatic close must not read like "you forgot to clock in"."""
    win = mock.MagicMock()
    with (
        mock.patch.object(banner_module.tk, "Toplevel", return_value=win),
        mock.patch.object(banner_module.tk, "Frame", return_value=mock.MagicMock()),
        mock.patch.object(banner_module.tk, "Label", return_value=mock.MagicMock()),
        mock.patch.object(banner_module.ttk, "Button", return_value=mock.MagicMock()),
        mock.patch.object(MissingClockinBanner, "_position_window"),
        mock.patch.object(
            banner_module, "t", side_effect=lambda key, lang, **kw: key
        ) as fake_t,
    ):
        MissingClockinBanner(
            mock.MagicMock(), "en", auto_closed=True, away_minutes=7
        )

    keys = [call.args[0] for call in fake_t.call_args_list]
    assert "banner_auto_closed_title" in keys
    assert "banner_missing_clockin_title" not in keys
    message = [c for c in fake_t.call_args_list if c.args[0] == "banner_auto_closed_message"]
    assert message and message[0].kwargs["minutes"] == 7


def test_the_tray_asks_for_the_auto_closed_wording() -> None:
    app = object.__new__(tray_module.TrayApp)
    app._mc_banner = None
    app._mc_banner_lock = threading.Lock()

    with (
        mock.patch.object(tray_module, "get_ui_root", return_value=mock.MagicMock()),
        mock.patch.object(tray_module, "MissingClockinBanner") as banner_cls,
    ):
        app._show_missing_clockin_banner("en", "Project", auto_closed=True)

    assert banner_cls.call_args.kwargs["auto_closed"] is True
    assert banner_cls.call_args.kwargs["away_minutes"] == 5
