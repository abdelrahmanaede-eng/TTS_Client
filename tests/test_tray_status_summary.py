"""Tests for left-click tray status summary dialog and wiring."""

from __future__ import annotations

import threading
from types import SimpleNamespace

from pystray._util import win32

from time_tracker.core.missing_clockin_state import MCState
from time_tracker.ui import dialogs
from time_tracker.ui import tray as tray_module


def _make_tray_app(*, lang: str = "ar", signalr_status: str = "connected"):
    app = object.__new__(tray_module.TrayApp)
    app.config = SimpleNamespace(language=lang)
    app.tracker = SimpleNamespace(
        current_status="Active",
        today_worked_formatted="03:45",
        top_app_formatted="VS Code (02:10)",
        cached_app_label="Code.exe · tray.py",
        can_resume_tracking=False,
        can_pause_tracking=True,
    )
    app._server_state_lock = threading.Lock()
    app._server_load_state = "ready"
    app._server_snapshot = SimpleNamespace(
        session=SimpleNamespace(
            is_open=True,
            project_name="Bussma ERP",
            tracker_allowed=True,
        )
    )
    app._employee_display_name = "Ahmed Ali"
    app._remote_sync_failed = False
    app.api_client = SimpleNamespace(session=SimpleNamespace(email="ahmed@bussma.com", username="ahmed"))
    app.auth_session = app.api_client.session
    app.signalr_client = object()
    app._signalr_status = signalr_status
    app._capture_policy = None
    app._remote_uploader = None
    app._server_request_in_progress = False
    app._mc_state_machine = SimpleNamespace(state=MCState.IDLE)
    app._active_overtime = lambda: None
    app._open_dashboard = lambda: None
    app._retry_server_session = lambda: None
    return app


def test_left_click_hook_opens_status_summary_without_menu(monkeypatch) -> None:
    app = _make_tray_app()
    called: list[str] = []
    orig_calls: list[tuple[int, int]] = []

    app._show_status_summary = lambda: called.append("summary")
    app._build_menu = lambda: "MENU"

    def orig_on_notify(wparam, lparam):
        orig_calls.append((wparam, lparam))
        return "ORIG"

    app._icon = SimpleNamespace(
        _on_notify=orig_on_notify,
        _message_handlers={win32.WM_NOTIFY: orig_on_notify},
        menu=None,
    )

    app._hook_icon_menu_events()
    handler = app._icon._message_handlers[win32.WM_NOTIFY]

    # Left-click triggers status summary and does not forward to orig_on_notify
    assert handler(0, win32.WM_LBUTTONUP) is None
    assert called == ["summary"]
    assert orig_calls == []

    # Right-click still rebuilds menu and forwards to orig_on_notify
    assert handler(0, win32.WM_RBUTTONUP) == "ORIG"
    assert app._icon.menu == "MENU"
    assert orig_calls == [(0, win32.WM_RBUTTONUP)]


def test_build_menu_has_hidden_default_status_summary_item(monkeypatch) -> None:
    app = _make_tray_app(lang="en")
    called: list[str] = []
    app._show_status_summary = lambda: called.append("summary")

    menu = app._build_menu()
    defaults = [item for item in menu.items if item.default]
    assert len(defaults) == 1
    assert defaults[0].visible is False

    # Invoking the menu (fallback left-click path) triggers _show_status_summary
    menu(None)
    assert called == ["summary"]


def test_show_status_summary_passes_tracker_and_erp_fields(monkeypatch) -> None:
    app = _make_tray_app(lang="ar", signalr_status="connected")
    captured: dict[str, object] = {}

    def fake_dialog(*, summary, lang, on_open_dashboard, on_retry, **extra):
        captured["summary"] = summary
        captured["lang"] = lang
        captured["on_open_dashboard"] = on_open_dashboard
        captured["on_retry"] = on_retry
        captured.update(extra)

    monkeypatch.setattr(tray_module, "show_status_summary_dialog_async", fake_dialog)

    app._show_status_summary()

    assert captured["lang"] == "ar"
    summary = captured["summary"]
    assert summary["tracker_status"] == "نشط"
    assert summary["today_worked"] == "03:45"
    assert summary["current_app"] == "Code.exe · tray.py"
    assert summary["top_app"] == "VS Code (02:10)"
    assert summary["employee"] == "Ahmed Ali"
    assert summary["connection_ok"] is True
    assert summary["project"] == "Bussma ERP"
    assert summary["recording_ok"] is True
    assert callable(captured["on_open_dashboard"])
    assert callable(captured["on_retry"])
    # My Day 2.0 wiring (A1/A2/A3): the window gets the pause action, refresh,
    # events controls and the optional history/events/outbox sections.
    assert callable(captured["on_pause"])
    assert captured["pause_label"] == "إيقاف مؤقت"
    assert callable(captured["on_refresh"])
    assert callable(captured["on_mark_events_read"])
    assert callable(captured["on_clear_events"])
    assert captured["on_sync_now"] is None  # no uploader on the bare app
    assert captured["history"] == []  # no database on the bare app
    assert captured["events"] == []
    assert captured["outbox"] is None


def test_status_summary_dialog_renders_and_centers_when_tk_available(monkeypatch) -> None:
    if not dialogs._tk_available:
        return

    master = dialogs.ensure_ui_thread()
    if master is None:
        return

    summary = {
        "tracker_status": "نشط",
        "tracker_state_raw": "Active",
        "today_worked": "02:30",
        "current_app": "chrome.exe",
        "top_app": "VS Code",
        "employee": "Ahmed Ali",
        "connection_status": "متصل؛ التحديثات المباشرة تعمل",
        "connection_ok": True,
        "session_status": "نشطة",
        "project": "Bussma ERP",
        "tracking_allowed": "نعم",
        "recording": "شغال",
        "recording_ok": True,
        "last_sync": "06:15 PM",
        "sync_failed": False,
    }

    # Run synchronously on UI thread by intercepting dispatch_to_ui
    monkeypatch.setattr(dialogs, "dispatch_to_ui", lambda fn, fallback=None: fn())
    dialogs.show_status_summary_dialog_async(summary=summary, lang="ar")

    win = dialogs._status_summary_win
    assert win is not None
    assert win.winfo_exists()
    win.destroy()
    dialogs._status_summary_win = None
