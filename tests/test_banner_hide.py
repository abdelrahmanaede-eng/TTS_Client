"""Regression tests for the Remote Active banner's Hide button."""

from __future__ import annotations

import threading
import tkinter as tk
from datetime import datetime, timedelta, timezone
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
    banner._day_total_provider = None
    banner._day_base_seconds = 0
    banner._day_base_at = None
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


# ── Remote Active mode: no "Project: None", real duration ─────────────────


def _switch_to_remote_active(project_name, started_at_utc):
    banner = object.__new__(MissingClockinBanner)
    banner._window = mock.MagicMock()
    banner._live_timer_id = None
    banner._start_utc = None
    banner._drag_offset = None
    with (
        mock.patch.object(banner_module.tk, "Frame", return_value=mock.MagicMock()),
        mock.patch.object(banner_module.tk, "Label", return_value=mock.MagicMock()),
        mock.patch.object(banner_module.ttk, "Button", return_value=mock.MagicMock()),
        mock.patch.object(MissingClockinBanner, "_position_window"),
        mock.patch.object(MissingClockinBanner, "_tick_duration"),
        mock.patch.object(
            banner_module, "t", side_effect=lambda key, lang, **kw: key
        ) as fake_t,
    ):
        banner.switch_to_remote_active(project_name, started_at_utc, "en")
    return banner, [call.args[0] for call in fake_t.call_args_list], fake_t


def test_remote_active_banner_hides_an_unknown_project_name() -> None:
    # "Project: None" over a real session reads as a broken app, not as
    # "no project" — the line is simply omitted.
    _banner, keys, _fake_t = _switch_to_remote_active(None, None)
    assert "banner_remote_active_project" not in keys


def test_remote_active_banner_shows_the_project_when_it_is_known() -> None:
    _banner, keys, fake_t = _switch_to_remote_active("ai model", None)
    assert "banner_remote_active_project" in keys
    project_calls = [
        c for c in fake_t.call_args_list if c.args[0] == "banner_remote_active_project"
    ]
    assert project_calls[0].kwargs["project"] == "ai model"


def test_remote_active_banner_duration_starts_at_the_check_in() -> None:
    # A session open for five hours must not read "Duration: 00:00:22" because
    # the app was restarted a moment ago.
    banner, keys, _fake_t = _switch_to_remote_active("ai model", "2026-12-07T07:49:00Z")
    assert banner._start_utc == datetime(2026, 12, 7, 7, 49, tzinfo=timezone.utc)
    assert "banner_remote_started_at" in keys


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

    # ✕ is a 30-minute snooze, not a permanent hide for the shift.
    app._mc_state_machine.set_dismissed.assert_called_once_with(
        "unknown", snooze_minutes=banner_module.SNOOZE_MINUTES
    )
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
    assert banner_cls.call_args.kwargs["away_minutes"] == 10


# ── Dragging a borderless banner (§5.2.2) ──────────────────────────────────


def _drag_banner() -> MissingClockinBanner:
    banner = object.__new__(MissingClockinBanner)
    window = mock.MagicMock()
    window.winfo_x.return_value = 100
    window.winfo_y.return_value = 40
    window.winfo_screenwidth.return_value = 1920
    window.winfo_screenheight.return_value = 1080
    window.winfo_width.return_value = banner_module.BANNER_WIDTH
    window.winfo_height.return_value = 200
    banner._window = window
    banner._drag_offset = None
    return banner


def test_drag_moves_the_banner_by_the_pointer_delta() -> None:
    banner = _drag_banner()
    label = mock.MagicMock()
    label.winfo_class.return_value = "Label"

    banner._drag_start(SimpleNamespace(widget=label, x_root=150, y_root=60))
    assert banner._drag_offset == (50, 20)

    banner._drag_move(SimpleNamespace(widget=label, x_root=450, y_root=260))
    banner._window.geometry.assert_called_once_with("+400+240")


def test_drag_ignores_presses_on_a_real_button() -> None:
    banner = _drag_banner()
    button = mock.MagicMock()
    button.winfo_class.return_value = "TButton"

    banner._drag_start(SimpleNamespace(widget=button, x_root=150, y_root=60))
    banner._drag_move(SimpleNamespace(widget=button, x_root=900, y_root=900))

    assert banner._drag_offset is None
    banner._window.geometry.assert_not_called()


def test_drag_keeps_the_banner_on_screen() -> None:
    banner = _drag_banner()
    label = mock.MagicMock()
    label.winfo_class.return_value = "Label"

    banner._drag_start(SimpleNamespace(widget=label, x_root=150, y_root=60))
    # Drag far past the bottom-right corner: the banner must stay reachable.
    banner._drag_move(SimpleNamespace(widget=label, x_root=99999, y_root=99999))
    banner._window.geometry.assert_called_once_with("+1400+880")


def test_drag_is_wired_on_the_window() -> None:
    win = mock.MagicMock()
    with (
        mock.patch.object(banner_module.tk, "Toplevel", return_value=win),
        mock.patch.object(banner_module.tk, "Frame", return_value=mock.MagicMock()),
        mock.patch.object(banner_module.tk, "Label", return_value=mock.MagicMock()),
        mock.patch.object(banner_module.ttk, "Button", return_value=mock.MagicMock()),
        mock.patch.object(MissingClockinBanner, "_position_window"),
        mock.patch.object(banner_module, "t", side_effect=lambda key, lang, **kw: key),
    ):
        MissingClockinBanner(mock.MagicMock(), "en")

    bound = [call.args[0] for call in win.bind.call_args_list]
    assert "<Button-1>" in bound
    assert "<B1-Motion>" in bound


def _build_warning_banner(**kwargs) -> list[str]:
    """Build a warning banner with Tk mocked out; return the i18n keys used."""
    with (
        mock.patch.object(banner_module.tk, "Toplevel", return_value=mock.MagicMock()),
        mock.patch.object(banner_module.tk, "Frame", return_value=mock.MagicMock()),
        mock.patch.object(banner_module.tk, "Label", return_value=mock.MagicMock()),
        mock.patch.object(banner_module.ttk, "Button", return_value=mock.MagicMock()),
        mock.patch.object(MissingClockinBanner, "_position_window"),
        mock.patch.object(
            banner_module, "t", side_effect=lambda key, lang, **kw: key
        ) as fake_t,
    ):
        MissingClockinBanner(mock.MagicMock(), "en", **kwargs)
    return [call.args[0] for call in fake_t.call_args_list]


def test_a_quit_is_explained_as_a_quit_not_as_idleness() -> None:
    # Telling someone who closed the app that "there was no activity for five
    # minutes" is the same kind of small lie as "Project: None".
    keys = _build_warning_banner(auto_closed=True, close_reason="quit", away_minutes=5)
    assert "banner_quit_closed_title" in keys
    assert "banner_quit_closed_message" in keys
    assert "banner_auto_closed_title" not in keys


def test_an_idle_close_keeps_the_five_minute_wording() -> None:
    keys = _build_warning_banner(auto_closed=True, close_reason="away", away_minutes=5)
    assert "banner_auto_closed_title" in keys
    assert "banner_auto_closed_message" in keys
    assert "banner_quit_closed_title" not in keys


def test_the_banner_counts_the_day_not_this_attendance() -> None:
    """A clock-out and clock-in at lunch must not restart the day at 00:00:00.

    The banner used to count from the attendance's own start, so after a lunch
    clock-out it read "Duration: 00:00:20" while the morning was already worked.
    """
    banner = object.__new__(MissingClockinBanner)
    banner._window = mock.MagicMock()
    banner._live_timer_id = None
    banner._start_utc = datetime.now(timezone.utc) - timedelta(seconds=20)
    banner._day_total_provider = lambda: 6660  # 1h 51m already worked today
    banner._day_base_seconds = 6660
    banner._day_base_at = datetime.now(timezone.utc) - timedelta(seconds=20)
    label = mock.MagicMock()

    with mock.patch("time_tracker.ui.banner.tk.Label", return_value=label):
        banner._tick_duration(mock.MagicMock(), "en")

    text = label.config.call_args.kwargs["text"]
    assert text.startswith("Today: 01:51:"), text


def test_without_a_day_total_the_banner_still_counts_the_session() -> None:
    banner = object.__new__(MissingClockinBanner)
    banner._window = mock.MagicMock()
    banner._live_timer_id = None
    banner._start_utc = datetime.now(timezone.utc) - timedelta(seconds=20)
    banner._day_total_provider = None
    banner._day_base_seconds = 0
    banner._day_base_at = None
    label = mock.MagicMock()

    with mock.patch("time_tracker.ui.banner.tk.Label", return_value=label):
        banner._tick_duration(mock.MagicMock(), "en")

    text = label.config.call_args.kwargs["text"]
    assert text.startswith("Duration: 00:00:"), text
