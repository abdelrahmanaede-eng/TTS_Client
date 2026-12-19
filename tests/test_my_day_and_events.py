"""Tests for the My Day / Events Center work (A1, A2, A3, A5).

* A1 — "My Day" window: seven-day history, pause action, refresh wiring.
* A2 — Events Center + normal OK/X event dialog instead of a Windows toast.
* A3 — upload-queue (Outbox) status summary for the UI.
* A5 — global hotkeys: registration, dispatch, partial conflict, stop.
"""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path

from time_tracker.core.config import Config, load_config
from time_tracker.core.database import Database
from time_tracker.core.event_center import EventCenter
from time_tracker.localization.i18n import t
from time_tracker.system import hotkeys as hotkeys_module
from time_tracker.system.hotkeys import (
    DEFAULT_HOTKEYS,
    GlobalHotkeyManager,
    WM_HOTKEY,
)
from time_tracker.ui import dialogs
from time_tracker.ui import tray as tray_module
from time_tracker.ui.tray import TrayApp, classify_notification


def _bare_app(config: Config, *, icon=None) -> TrayApp:
    app = object.__new__(TrayApp)
    app.config = config
    app._icon = icon
    return app


def _wait_for(predicate, timeout: float = 2.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return predicate()


# ---------------------------------------------------------------------------
# Events Center (A2)
# ---------------------------------------------------------------------------

class TestEventCenter:
    def test_add_recent_unread_and_mark_read(self) -> None:
        center = EventCenter()
        first = center.add("T", "first", level="warning", kind="connection")
        center.add("T", "second", level="error", kind="sync")
        assert [e.message for e in center.recent()] == ["second", "first"]
        assert first.id == 1
        assert center.unread_count() == 2
        center.mark_all_read()
        assert center.unread_count() == 0
        assert all(e.read for e in center.recent())
        center.clear()
        assert len(center) == 0
        assert center.recent() == []

    def test_bounded_to_max_events(self) -> None:
        center = EventCenter(max_events=3)
        for i in range(5):
            center.add("T", f"m{i}")
        assert [e.message for e in center.recent()] == ["m4", "m3", "m2"]

    def test_persists_and_restores_ids(self, tmp_path: Path) -> None:
        path = tmp_path / "events.json"
        center = EventCenter(path)
        center.add("Connection lost", "saved locally", level="warning", kind="connection")
        center.add("Sync failed", "retrying", level="error", kind="sync")
        center.mark_all_read()

        reopened = EventCenter(path)
        events = reopened.recent()
        assert [e.message for e in events] == ["retrying", "saved locally"]
        assert events[0].level == "error" and events[0].kind == "sync"
        assert all(e.read for e in events)
        third = reopened.add("T", "third")
        assert third.id == 3

    def test_corrupt_file_is_ignored(self, tmp_path: Path) -> None:
        path = tmp_path / "events.json"
        path.write_text("{not json", encoding="utf-8")
        center = EventCenter(path)
        assert center.recent() == []
        center.add("T", "ok")
        assert len(center) == 1

    def test_memory_only_center_writes_nothing(self, tmp_path: Path) -> None:
        center = EventCenter(path=None)
        center.add("T", "x")
        assert list(tmp_path.iterdir()) == []

    def test_unknown_level_falls_back_to_info(self) -> None:
        center = EventCenter()
        record = center.add("T", "x", level="loud")
        assert record.level == "info"


# ---------------------------------------------------------------------------
# Notification classification + dialog queue (A2)
# ---------------------------------------------------------------------------

class TestNotificationFunnel:
    def test_important_titles_want_a_dialog_in_both_languages(self) -> None:
        for key in (
            "notif_connection_lost_title",
            "notif_sync_failed_title",
            "notif_offline_capture_stopped_title",
            "notif_auto_clockout_title",
            "notif_session_closed_title",
            "notif_shift_end_title",
            "notif_remote_clockout_title",
        ):
            for lang in ("en", "ar"):
                level, kind, wants = classify_notification(t(key, lang), "")
                assert wants is True, (key, lang)
                assert level in ("info", "warning", "error")
                assert kind in ("connection", "sync", "session")

    def test_unknown_title_is_recorded_only(self) -> None:
        assert classify_notification("BUSSMA_TTS", "Settings saved") == ("info", "general", False)

    def test_records_every_event_and_shows_one_dialog_at_a_time(self, monkeypatch) -> None:
        calls: list[tuple[str, str, str, object]] = []

        def fake_dialog(title, message, lang="en", level="info", on_close=None):
            calls.append((title, message, level, on_close))

        monkeypatch.setattr(tray_module, "show_event_dialog_async", fake_dialog)
        app = _bare_app(Config(language="en"))
        lost = t("notif_connection_lost_title", "en")
        failed = t("notif_sync_failed_title", "en")

        app._on_notification("lost", lost)
        app._on_notification("failed", failed)

        # Both events are kept; only the first dialog is on screen.
        assert [e.message for e in app._events.recent()] == ["failed", "lost"]
        assert len(calls) == 1
        assert calls[0][0] == lost and calls[0][2] == "warning"
        assert callable(calls[0][3])

        # Closing it pops the queued one.
        calls[0][3]()
        assert len(calls) == 2
        assert calls[1][0] == failed and calls[1][2] == "error"
        calls[1][3]()
        assert app._event_dialog_open is False

    def test_info_notification_is_recorded_without_dialog(self, monkeypatch) -> None:
        calls: list[object] = []
        monkeypatch.setattr(tray_module, "show_event_dialog_async", lambda *a, **k: calls.append(a))
        app = _bare_app(Config(language="en"))
        app._on_notification("Settings saved", "BUSSMA_TTS")
        assert calls == []
        record = app._events.recent()[0]
        assert record.message == "Settings saved"
        assert record.level == "info" and record.kind == "general"

    def test_dialog_can_be_disabled_but_event_is_still_recorded(self, monkeypatch) -> None:
        calls: list[object] = []
        monkeypatch.setattr(tray_module, "show_event_dialog_async", lambda *a, **k: calls.append(a))
        app = _bare_app(Config(event_dialog_enabled=False))
        app._on_notification("lost", t("notif_connection_lost_title", "en"))
        assert calls == []
        assert len(app._events) == 1

    def test_toast_still_works_when_opted_in(self) -> None:
        from unittest.mock import MagicMock

        icon = MagicMock()
        app = _bare_app(Config(enable_notifications=True, event_dialog_enabled=False), icon=icon)
        app._on_notification("hello", "BUSSMA")
        icon.notify.assert_called_once_with("hello", "BUSSMA")

    def test_dialog_queue_is_bounded(self, monkeypatch) -> None:
        calls: list[tuple[str, str, str, object]] = []
        monkeypatch.setattr(
            tray_module,
            "show_event_dialog_async",
            lambda title, message, lang="en", level="info", on_close=None: calls.append(
                (title, message, level, on_close)
            ),
        )
        app = _bare_app(Config(language="en"))
        title = t("notif_connection_lost_title", "en")
        for i in range(10):
            app._on_notification(f"m{i}", title)
        # First is on screen, the queue keeps the latest 5 behind it.
        assert len(calls) == 1
        assert len(app._event_dialog_queue) == 5
        assert app._event_dialog_queue[-1][1] == "m9"

    def test_settings_defaults_and_persistence(self, tmp_path: Path) -> None:
        assert Config().event_dialog_enabled is True
        assert Config().enable_hotkeys is True

        cfg_path = tmp_path / "config.json"
        cfg_path.write_text(json.dumps({"language": "ar"}), encoding="utf-8")
        loaded = load_config(cfg_path)
        assert loaded.event_dialog_enabled is True
        assert loaded.enable_hotkeys is True

        cfg_path.write_text(
            json.dumps({"event_dialog_enabled": False, "enable_hotkeys": False}),
            encoding="utf-8",
        )
        loaded = load_config(cfg_path)
        assert loaded.event_dialog_enabled is False
        assert loaded.enable_hotkeys is False


# ---------------------------------------------------------------------------
# My Day data + upload queue (A1, A3)
# ---------------------------------------------------------------------------

class TestMyDayData:
    def test_seven_day_history_has_seven_rows_oldest_first(self, tmp_path: Path) -> None:
        db = Database(tmp_path / "data.db")
        try:
            app = _bare_app(Config(language="en"))
            app.db = db
            rows = app._seven_day_history()
        finally:
            db.close()
        assert len(rows) == 7
        assert [r["is_today"] for r in rows] == [False] * 6 + [True]
        assert all("seconds" in r and "weekday" in r and "date" in r for r in rows)
        assert rows[0]["date"] < rows[-1]["date"]

    def test_outbox_status_none_without_database(self) -> None:
        app = _bare_app(Config())
        assert app._outbox_status() is None

    def test_outbox_status_counts_waiting_failed_and_error(self, tmp_path: Path) -> None:
        db = Database(tmp_path / "data.db")
        try:
            base = 1_764_000_000
            db.record_input_event(base, "chrome.exe", "input", remote_attendance_id="att-1")
            db.record_input_event(base + 5, "chrome.exe", "input", remote_attendance_id="att-1")
            db.update_remote_event_outbox_state(
                event_ts=base + 5, state="failed", error_code="server_500"
            )

            app = _bare_app(Config())
            app.db = db
            status = app._outbox_status()
            assert status is not None
            assert status["waiting"] == 2
            assert status["failed"] == 1
            assert status["conflict"] == 0
            assert status["oldest_created_utc"]
            assert status["last_error_code"] == "server_500"

            db.update_remote_event_outbox_state(event_ts=base, state="synced", server_ack_status="saved")
            db.update_remote_event_outbox_state(event_ts=base + 5, state="synced", server_ack_status="saved")
            status = db.get_outbox_status()
            assert status["waiting"] == 0
            assert status["failed"] == 0
        finally:
            db.close()


# ---------------------------------------------------------------------------
# Global hotkeys (A5)
# ---------------------------------------------------------------------------

class _FakeMsg:
    def __init__(self) -> None:
        self.message = 0
        self.wParam = 0


class _FakeBackend:
    def __init__(self, *, fail_ids: set[int] | None = None) -> None:
        self.fail_ids = set(fail_ids or set())
        self.registered: list[tuple[int, int, int]] = []
        self.unregistered: list[int] = []
        self.quit_posted: list[int] = []
        self._messages: list[tuple[int, int]] = []
        self._quit = False
        self._cond = threading.Condition()

    def register(self, hotkey_id: int, modifiers: int, vk: int) -> bool:
        if hotkey_id in self.fail_ids:
            return False
        self.registered.append((hotkey_id, modifiers, vk))
        return True

    def unregister(self, hotkey_id: int) -> None:
        self.unregistered.append(hotkey_id)

    def current_thread_id(self) -> int:
        return 4242

    def new_message(self) -> _FakeMsg:
        return _FakeMsg()

    def push(self, message: int, wparam: int) -> None:
        with self._cond:
            self._messages.append((message, wparam))
            self._cond.notify_all()

    def wait_message(self, msg: _FakeMsg) -> int:
        with self._cond:
            while not self._messages and not self._quit:
                self._cond.wait(timeout=2)
            if self._messages:
                message, wparam = self._messages.pop(0)
                msg.message = message
                msg.wParam = wparam
                return 1
            return 0

    def post_quit(self, thread_id: int) -> None:
        with self._cond:
            self.quit_posted.append(thread_id)
            self._quit = True
            self._cond.notify_all()


class TestGlobalHotkeys:
    def test_registers_all_and_dispatches_actions(self) -> None:
        backend = _FakeBackend()
        fired: list[str] = []
        manager = GlobalHotkeyManager(
            {
                "pause": lambda: fired.append("pause"),
                "dashboard": lambda: fired.append("dashboard"),
                "status": lambda: fired.append("status"),
            },
            backend=backend,
        )
        assert manager.start() is True
        assert sorted(manager.registered_labels) == sorted(s.label for s in DEFAULT_HOTKEYS)
        assert len(backend.registered) == len(DEFAULT_HOTKEYS)

        pause_id = next(s.id for s in DEFAULT_HOTKEYS if s.action == "pause")
        dashboard_id = next(s.id for s in DEFAULT_HOTKEYS if s.action == "dashboard")
        backend.push(WM_HOTKEY, pause_id)
        backend.push(WM_HOTKEY, dashboard_id)
        assert _wait_for(lambda: fired == ["pause", "dashboard"])

        manager.stop()
        assert sorted(backend.unregistered) == sorted(s.id for s in DEFAULT_HOTKEYS)
        assert manager.running is False
        assert backend.quit_posted == [4242]

    def test_conflict_skips_only_that_shortcut(self) -> None:
        pause_spec = next(s for s in DEFAULT_HOTKEYS if s.action == "pause")
        backend = _FakeBackend(fail_ids={pause_spec.id})
        fired: list[str] = []
        manager = GlobalHotkeyManager(
            {
                "pause": lambda: fired.append("pause"),
                "dashboard": lambda: fired.append("dashboard"),
            },
            backend=backend,
        )
        assert manager.start() is True
        assert manager.registered_labels == ("Ctrl+Alt+D", "Ctrl+Alt+S")

        backend.push(WM_HOTKEY, pause_spec.id)  # not registered -> ignored
        backend.push(WM_HOTKEY, 2)
        assert _wait_for(lambda: fired == ["dashboard"])
        manager.stop()
        assert fired == ["dashboard"]

    def test_all_taken_reports_not_running(self) -> None:
        backend = _FakeBackend(fail_ids={s.id for s in DEFAULT_HOTKEYS})
        manager = GlobalHotkeyManager({"pause": lambda: None}, backend=backend)
        assert manager.start() is False
        assert manager.running is False
        manager.stop()

    def test_tray_wires_hotkeys_when_enabled(self, monkeypatch) -> None:
        events: list[object] = []

        class FakeManager:
            def __init__(self, actions):
                events.append(("init", sorted(actions)))
                self.actions = actions

            def start(self):
                events.append("start")
                return True

            def stop(self):
                events.append("stop")

        monkeypatch.setattr(hotkeys_module, "GlobalHotkeyManager", FakeManager)
        app = _bare_app(Config(enable_hotkeys=True))
        app._start_hotkeys()
        app._stop_hotkeys()
        assert events[0] == ("init", ["dashboard", "pause", "status"])
        assert "start" in events and "stop" in events

    def test_tray_skips_hotkeys_when_disabled(self, monkeypatch) -> None:
        events: list[object] = []

        class FakeManager:
            def __init__(self, actions):
                events.append("init")

        monkeypatch.setattr(hotkeys_module, "GlobalHotkeyManager", FakeManager)
        app = _bare_app(Config(enable_hotkeys=False))
        app._start_hotkeys()
        assert events == []


# ---------------------------------------------------------------------------
# Tk dialogs (skipped silently when Tk is unavailable)
# ---------------------------------------------------------------------------

class TestMyDayDialogs:
    def test_event_dialog_shows_and_closes_with_callback(self, monkeypatch) -> None:
        if not dialogs._tk_available:
            return
        master = dialogs.ensure_ui_thread()
        if master is None:
            return
        closed: list[bool] = []
        monkeypatch.setattr(dialogs, "dispatch_to_ui", lambda fn, fallback=None: fn())
        dialogs.show_event_dialog_async(
            "Connection lost",
            "Activity is saved locally",
            lang="ar",
            level="warning",
            on_close=lambda: closed.append(True),
        )
        win = dialogs._event_alert_win
        assert win is not None
        assert win.winfo_exists()
        # Invoke the title-bar X handler (WM_DELETE_WINDOW).
        win.tk.call(win.protocol("WM_DELETE_WINDOW"))
        assert closed == [True]
        assert dialogs._event_alert_win is None

    def test_my_day_window_renders_full_payload(self, monkeypatch) -> None:
        if not dialogs._tk_available:
            return
        master = dialogs.ensure_ui_thread()
        if master is None:
            return
        monkeypatch.setattr(dialogs, "dispatch_to_ui", lambda fn, fallback=None: fn())
        summary = {
            "tracker_status": "نشط",
            "tracker_state_raw": "Active",
            "today_worked": "06:40",
            "today_meetings": "00:55",
            "current_app": "chrome.exe",
            "top_app": "VS Code (02:10)",
            "employee": "Ahmed Ali",
            "connection_status": "متصل",
            "connection_ok": True,
            "session_status": "نشطة",
            "project": "Bussma ERP",
            "tracking_allowed": "نعم",
            "recording": "شغال",
            "recording_ok": True,
            "last_sync": "06:15 PM",
            "sync_failed": False,
        }
        history = [
            {"date": f"2026-12-1{i}", "weekday": i % 7, "seconds": 3600 * (i % 4), "is_today": i == 6}
            for i in range(7)
        ]
        events = [
            {
                "id": i + 1,
                "ts": 1_764_000_000 + i * 60,
                "title": "TTS Connection Lost",
                "message": f"event {i}",
                "level": "warning" if i % 2 else "info",
                "kind": "connection",
                "read": False,
            }
            for i in range(8)
        ]
        outbox = {
            "waiting": 3,
            "failed": 1,
            "conflict": 0,
            "oldest_created_utc": "2026-12-19T09:00:00Z",
            "last_error_code": "server_500",
        }
        dialogs.show_status_summary_dialog_async(
            summary=summary,
            lang="ar",
            on_open_dashboard=lambda: None,
            on_pause=lambda: None,
            pause_label="إيقاف مؤقت",
            on_sync_now=lambda: None,
            on_refresh=lambda: None,
            on_mark_events_read=lambda: None,
            on_clear_events=lambda: None,
            history=history,
            events=events,
            outbox=outbox,
        )
        win = dialogs._status_summary_win
        assert win is not None
        assert win.winfo_exists()
        win.destroy()
        dialogs._status_summary_win = None
