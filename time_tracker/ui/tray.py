"""TTS Server-controlled tracker tray, essential settings, and support actions."""

from __future__ import annotations

import ctypes
import logging
import os
import sys
import threading
import time
from dataclasses import replace
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Callable

from PIL import Image, ImageDraw
import pystray
from pystray import Menu, MenuItem

from time_tracker.system.autostart import is_autostart_enabled, set_autostart
from time_tracker.core.config import APP_VERSION, Config
from time_tracker.core.database import Database
from time_tracker.core.remote_capture import RemoteSegmentCollector
from time_tracker.core.remote_eligibility import (
    evaluate_capture_policy,
    shift_window,
)
from time_tracker.core.remote_upload import RemoteUploader
from time_tracker.ui.dialogs import (
    bidi_text,
    dispatch_to_ui,
    show_about_dialog_async,
    show_download_progress_dialog,
    show_info_dialog_async,
    show_pause_dialog_async,
    show_settings_dialog_async,
    show_tracker_login_dialog_async,
    show_update_dialog_async,
    win32_message_box,
)
from time_tracker.localization.i18n import t
from time_tracker.system.logging_setup import describe_exception, get_log_dir, open_log_folder, set_level
from time_tracker.core.tracker import ActivityTracker
from time_tracker.system.updater import UpdateInfo, check_for_update, launch_installer
from time_tracker.reporting.visualizer import open_dashboard
from time_tracker.paths import get_app_root
from time_tracker.system.tts_auth import (
    TrackerAuthError,
    TrackerAuthProfile,
    TrackerAuthSession,
    TrackerCredentialStoreError,
    TrackerAuthClient,
    clear_profile,
    save_profile,
)
from time_tracker.system.tts_api import (
    TrackerApiClient,
    TrackerApiError,
    TrackerAttendanceState,
    TrackerDayTimeline,
    TrackerHelloData,
    TrackerReauthenticationRequired,
    TrackerServerSettings,
    TrackerWorkSession,
)
from time_tracker.system.tts_signalr import TrackerSignalRClient

logger = logging.getLogger(__name__)

SERVER_SESSION_FALLBACK_POLL_SECONDS = 15
REMOTE_SYNC_INTERVAL_SECONDS = 30
ELIGIBILITY_POLL_SECONDS = 60
HELLO_REFRESH_SECONDS = 600
SERVER_AUTHORITY_MAX_AGE_SECONDS = 150

ICON_COLOR_MAP = {
    "Active": ("icon_active.png", "#28a745"),
    "Idle": ("icon_idle.png", "#ffc107"),
    "Paused": ("icon_paused.png", "#dc3545"),
    "Error": ("icon_error.png", "#343a40"),
}


def get_asset_path(filename: str) -> Path:
    return get_app_root() / "assets" / filename


def create_fallback_icon(hex_color: str) -> Image.Image:
    img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    draw.ellipse([4, 4, 60, 60], fill=hex_color)
    return img


def is_popup_menu_open() -> bool:
    """Check if any Win32 popup menu is currently active on screen.

    Uses ``FindWindowExW`` with ``GetCurrentThreadId`` to scope the search to
    menus owned by this process's thread, avoiding false positives when other
    applications open their own Win32 context menus simultaneously.

    Falls back to the broader ``FindWindowW`` if the per-thread approach is
    unavailable, so the guard still works in degraded environments.
    """
    if sys.platform != "win32":
        return False
    try:
        user32 = ctypes.windll.user32
        kernel32 = ctypes.windll.kernel32
        # Try to check only windows on the current thread's message queue.
        tid = kernel32.GetCurrentThreadId()
        # EnumThreadWindows is unavailable via windll easily; check if any
        # "#32768" (popup menu) window belongs to this process.
        # GetWindowThreadProcessId lets us filter by PID.
        pid = os.getpid()
        hwnd = user32.FindWindowW("#32768", None)
        while hwnd:
            win_pid = ctypes.c_ulong(0)
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(win_pid))
            if win_pid.value == pid:
                return True
            hwnd = user32.FindWindowExW(0, hwnd, "#32768", None)
        return False
    except Exception:
        # Broad fallback: any popup menu on the desktop
        try:
            return ctypes.windll.user32.FindWindowW("#32768", None) != 0
        except Exception:
            return False


class TrayApp:
    def __init__(
        self,
        db: Database,
        config: Config,
        tracker: ActivityTracker,
        auth_session: TrackerAuthSession | None = None,
        api_client: TrackerApiClient | None = None,
        launch_mode: str = "manual",
    ) -> None:
        self.db = db
        self.config = config
        self.tracker = tracker
        self.auth_session = auth_session
        self.api_client = api_client
        self.launch_mode = "autostart" if str(launch_mode).lower() == "autostart" else "manual"
        self._last_eligibility_reason: str | None = None
        self._remote_sync_stop_event = threading.Event()
        self._remote_sync_thread: threading.Thread | None = None
        self._eligibility_watch_stop_event = threading.Event()
        self._eligibility_watch_thread: threading.Thread | None = None
        self._remote_collector = RemoteSegmentCollector(
            db, grace_seconds=int(getattr(config, "grace_period_seconds", 180) or 180)
        )
        self._remote_uploader = (
            RemoteUploader(db, api_client) if api_client is not None else None
        )
        self.tracker.set_launch_mode(self.launch_mode)
        self.tracker.set_server_eligible(False)
        self.tracker.set_server_tracking_enabled(False)
        self.tracker.set_server_app_tracking_enabled(False)
        self._server_state_lock = threading.RLock()
        self._server_snapshot: TrackerHelloData | None = None
        self._server_load_state = "loading" if api_client else "not_connected"
        self._hello_received_monotonic: float | None = None
        self._settings_received_monotonic: float | None = None
        self._attendance_state: TrackerAttendanceState | None = None
        self._attendance_state_status = "loading" if api_client else "not_connected"
        self._attendance_state_received_monotonic: float | None = None
        self._clockout_notifications_seen: set[str] = set()
        self._official_day_timelines: dict[str, TrackerDayTimeline] = {}
        self._server_request_in_progress = False
        self._signalr_status = "disconnected"
        self._menu_refresh_pending = False
        self._server_poll_stop_event = threading.Event()
        self._server_poll_thread: threading.Thread | None = None
        self._reauth_lock = threading.Lock()
        self._reauth_in_progress = False
        self.signalr_client = (
            TrackerSignalRClient(
                api_client,
                on_hello=self._on_signalr_hello,
                on_session_changed=self._on_signalr_session_changed,
                on_settings_changed=self._on_signalr_settings_changed,
                on_relogin_required=self._on_signalr_relogin_required,
                on_status_changed=self._on_signalr_status_changed,
                on_day_final=self._on_signalr_day_final,
            )
            if api_client is not None
            else None
        )
        if self.api_client is not None:
            self.api_client.set_relogin_handler(self._handle_relogin_required)
        try:
            active_remote = self.db.get_active_remote_work_session()
        except Exception:
            active_remote = None
        self.tracker.set_remote_work_snapshot(
            attendance_id=str(active_remote["attendance_id"]) if active_remote else None,
            project_id=str(active_remote["project_id"]) if active_remote and active_remote.get("project_id") is not None else None,
            project_name=str(active_remote["project_name"]) if active_remote and active_remote.get("project_name") else None,
            active=active_remote is not None,
            tracker_allowed=bool(int(active_remote.get("tracker_allowed") or 0)) if active_remote else True,
        )
        self._had_active_remote_session = active_remote is not None
        if active_remote is not None and not int(active_remote.get("tracker_allowed") or 0):
            try:
                self._remote_collector.discard(str(active_remote["attendance_id"]))
            except Exception as exc:
                logger.warning("Could not discard prohibited Remote Work evidence: %s", exc)

        self._icons: dict[str, Image.Image] = {}
        self._load_icons()

        self._icon: pystray.Icon | None = None
        self._current_icon_state: str = "Active"
        self._is_menu_open: bool = False
        self._logout_lock = threading.Lock()
        self._logout_in_progress = False
        # True only when the private pystray menu hook was installed; otherwise
        # the state-change path falls back to a plain menu rebuild (B21).
        self._menu_hook_active: bool = False

        self.tracker.on_state_change = self._on_tracker_state_change
        self.tracker.on_notification = self._on_notification
        self.tracker.on_update_available = self._on_update_available

    def _load_icons(self) -> None:
        for state, (filename, fallback_hex) in ICON_COLOR_MAP.items():
            path = get_asset_path(filename)
            if path.exists():
                try:
                    self._icons[state] = Image.open(path)
                except Exception as exc:
                    logger.warning("Failed to open %s: %s", path, exc)
                    self._icons[state] = create_fallback_icon(fallback_hex)
            else:
                self._icons[state] = create_fallback_icon(fallback_hex)

    def _get_icon_image(self, state: str) -> Image.Image:
        return self._icons.get(state, self._icons["Active"])

    def _format_tooltip(self) -> str:
        status = self.tracker.current_status
        lang = self.config.language
        worked = self.tracker.today_worked_formatted

        status_key = f"status_{status.lower().replace(' ', '_')}"
        localized_status = t(status_key, lang)

        return t(
            "tooltip_format",
            lang,
            status=localized_status,
            worked=worked,
        )

    def _server_retry_enabled(self) -> bool:
        with self._server_state_lock:
            return self.api_client is not None and not self._server_request_in_progress

    def _build_server_submenu(self, mt: Callable[..., str]) -> Menu:
        with self._server_state_lock:
            state = self._server_load_state
            snapshot = self._server_snapshot

        session = self.api_client.session if self.api_client is not None else self.auth_session
        email = (session.email if session else None) or (session.profile.email if session else "")
        username = session.username if session else None
        employee = username or email or t("erp_value_unavailable", self.config.language)
        if username and email and username.casefold() != email.casefold():
            employee = f"{username} ({email})"

        if state == "loading":
            status_text = mt("erp_status_loading")
        elif state == "reauth_required" or self._signalr_status == "reauth_required":
            status_text = mt("erp_status_relogin")
        elif state == "offline":
            status_text = mt("erp_status_offline")
        elif self._signalr_status == "connecting":
            status_text = mt("erp_status_connecting")
        elif self._signalr_status == "connected":
            status_text = mt("erp_status_connected")
        elif state == "ready" and self.signalr_client is None:
            status_text = mt("erp_status_connected")
        elif state == "ready":
            status_text = mt("erp_status_disconnected")
        elif state == "error":
            status_text = mt("erp_status_error")
        else:
            status_text = mt("erp_status_error")

        active_session = snapshot.session if snapshot else None
        if active_session and active_session.is_open:
            session_text = mt("erp_status_active_session")
            project = active_session.project_name or mt("menu_project_none")
            allowed = mt("erp_allowed_yes") if active_session.tracker_allowed else mt("erp_allowed_no")
        elif state == "ready" and self._signalr_status == "connected":
            session_text = mt("erp_status_no_session")
            project = mt("menu_project_none")
            allowed = mt("erp_value_unavailable")
        elif snapshot and active_session is None:
            session_text = mt("erp_status_no_session")
            project = mt("menu_project_none")
            allowed = mt("erp_value_unavailable")
        else:
            session_text = status_text
            project = mt("erp_value_unavailable")
            allowed = mt("erp_value_unavailable")

        return Menu(
            MenuItem(mt("erp_employee", employee=employee), None, enabled=False),
            MenuItem(mt("erp_connection_status", status=status_text), None, enabled=False),
            MenuItem(mt("erp_session", session=session_text), None, enabled=False),
            MenuItem(mt("erp_project", project=project), None, enabled=False),
            MenuItem(mt("erp_tracking_access", allowed=allowed), None, enabled=False),
            Menu.SEPARATOR,
            MenuItem(
                mt("erp_retry"),
                lambda icon, item: self._retry_server_session(),
                enabled=lambda item: self._server_retry_enabled(),
            ),
        )

    def _build_menu(self) -> Menu:
        worked_text = self.tracker.today_worked_formatted
        lang = self.config.language

        # RTL: wrap Latin/number runs with LRM so mixed labels such as
        # "لوحة البيانات المرئية (Dashboard)" keep their order in native menus.
        def mt(key: str, lang_arg: str | None = None, **kwargs: object) -> str:
            effective_lang = lang_arg or lang
            return bidi_text(t(key, effective_lang, **kwargs), effective_lang)

        # Information labels. Today's total is gated by the Server clock-in
        # state; weekly/monthly summaries belong to the official Server view.
        label_today = mt("menu_today_worked", worked=worked_text)
        label_top_app = mt("menu_top_app", app=self.tracker.top_app_formatted)

        # Pause/Resume exists only inside a clocked-in, recording attendance
        # session. The tracker enforces the same rules behind the menu.
        if self.tracker.can_resume_tracking:
            pause_action_text = mt("action_resume_tracking")
            pause_enabled = True
        else:
            pause_action_text = mt("action_pause_tracking")
            pause_enabled = bool(self.tracker.can_pause_tracking)

        # Keep the read-only local summary compact beside the Server controls.
        summary_submenu = Menu(
            MenuItem(label_today, None, enabled=False),
            MenuItem(label_top_app, None, enabled=False),
        )

        menu_items = [
            MenuItem(mt("erp_status_menu", lang), self._build_server_submenu(mt)),
            Menu.SEPARATOR,
            # 1. Progress summaries (single submenu)
            MenuItem(mt("menu_summary_group", lang), summary_submenu),
            # Separator
            Menu.SEPARATOR,
            # 2. Essential local control
            MenuItem(
                pause_action_text,
                lambda icon, item: self._toggle_pause(),
                enabled=lambda item: pause_enabled,
            ),
            # 3. Reports & Utilities
            MenuItem(mt("action_dashboard", lang), lambda icon, item: self._open_dashboard()),
            MenuItem(mt("action_open_logs", lang), lambda icon, item: self._open_log_folder()),
            MenuItem(mt("action_diagnostics", lang), lambda icon, item: self._create_diagnostics()),
            MenuItem(mt("action_check_update", lang), lambda icon, item: self._check_update_manual()),
            MenuItem(mt("action_settings", lang), lambda icon, item: self._open_settings()),
            MenuItem(mt("action_about", lang), lambda icon, item: self._show_about()),
            MenuItem(
                mt("action_logout", lang),
                lambda icon, item: self._logout(),
                enabled=lambda item: self.auth_session is not None,
            ),
            MenuItem(mt("action_quit", lang), lambda icon, item: self._quit()),
        ]

        return Menu(*menu_items)

    def _on_tracker_state_change(self) -> None:
        if not self._icon:
            return

        status = self.tracker.current_status
        tooltip = self._format_tooltip()

        try:
            self._icon.title = tooltip
        except Exception:
            pass

        if status != self._current_icon_state:
            self._current_icon_state = status
            try:
                self._icon.icon = self._get_icon_image(status)
            except Exception:
                pass

        # If a popup context menu is currently displayed, do NOT rebuild or destroy
        # the native Win32 menu handle! Destroying hmenu while TrackPopupMenuEx is
        # tracking mouse events causes the hover state on menu items to freeze/lock.
        if self._is_menu_open or is_popup_menu_open():
            return

        try:
            self._icon.menu = self._build_menu()
        except Exception:
            pass

    def _on_server_state_change(self) -> None:
        if not self._icon:
            return
        dispatch_to_ui(
            self._refresh_server_menu,
            fallback=self._mark_menu_refresh_pending,
        )

    def _refresh_server_menu(self) -> None:
        if not self._icon:
            return
        if self._is_menu_open or is_popup_menu_open():
            self._mark_menu_refresh_pending()
            return
        try:
            self._icon.menu = self._build_menu()
            with self._server_state_lock:
                self._menu_refresh_pending = False
        except Exception as exc:
            logger.warning("Could not refresh the server status menu: %s", exc)

    def _mark_menu_refresh_pending(self) -> None:
        with self._server_state_lock:
            self._menu_refresh_pending = True

    def _on_signalr_hello(self, snapshot: TrackerHelloData) -> None:
        with self._server_state_lock:
            self._server_snapshot = snapshot
            self._server_load_state = "ready"
            self._hello_received_monotonic = time.monotonic()
            self._settings_received_monotonic = time.monotonic()
        self.tracker.set_server_tracking_enabled(
            bool(snapshot.settings and snapshot.settings.tracking_enabled)
        )
        self.tracker.set_server_app_tracking_enabled(
            bool(snapshot.settings and snapshot.settings.app_tracking)
        )
        self._sync_remote_work_snapshot(snapshot.session, "hello")
        self._on_server_state_change()

    def _on_signalr_session_changed(self, session: TrackerWorkSession | None) -> None:
        with self._server_state_lock:
            previous_session = self._server_snapshot.session if self._server_snapshot else None
            previous_attendance = self._attendance_state
            attendance_received = self._attendance_state_received_monotonic
            attendance_is_fresh = (
                previous_attendance is not None
                and self._attendance_state_status == "ready"
                and attendance_received is not None
                and time.monotonic() - attendance_received <= SERVER_AUTHORITY_MAX_AGE_SECONDS
            )
            if self._server_snapshot is None:
                self._server_snapshot = TrackerHelloData(session, None, None, (), None)
            else:
                self._server_snapshot = replace(self._server_snapshot, session=session)
        was_capturing = bool(self.tracker.capture_allowed)
        closed_session = (
            previous_session
            if previous_session is not None
            and (
                session is None
                or not session.is_open
                or session.attendance_id != previous_session.attendance_id
            )
            else None
        )
        clockout_attendance_id = (
            str(closed_session.attendance_id)
            if closed_session is not None
            else (
                str(previous_attendance.attendance_id)
                if attendance_is_fresh
                and previous_attendance is not None
                and previous_attendance.attendance_active
                and previous_attendance.attendance_id
                else None
            )
        )
        self._sync_remote_work_snapshot(session, "signalr")
        self._on_server_state_change()
        self._evaluate_capture_eligibility()
        if clockout_attendance_id is not None and was_capturing:
            threading.Thread(
                target=self._confirm_remote_clockout,
                args=(clockout_attendance_id, was_capturing),
                name="TrackerClockoutConfirmation",
                daemon=True,
            ).start()

    def _confirm_remote_clockout(
        self,
        attendance_id: str,
        was_capturing: bool,
    ) -> None:
        """Notify only after Server attendance confirms clock-out and capture stops."""
        capture_allowed = self._refresh_capture_authority()
        with self._server_state_lock:
            state = self._attendance_state
            state_is_fresh = (
                self._attendance_state_status == "ready"
                and self._attendance_state_received_monotonic is not None
                and time.monotonic() - self._attendance_state_received_monotonic
                <= SERVER_AUTHORITY_MAX_AGE_SECONDS
            )
            if attendance_id in self._clockout_notifications_seen:
                return
            if (
                not was_capturing
                or capture_allowed
                or not state_is_fresh
                or state is None
                or state.attendance_id != attendance_id
                or state.clock_out_at_utc is None
            ):
                return
            self._clockout_notifications_seen.add(attendance_id)

        self._on_notification(
            t("notif_remote_clockout", self.config.language),
            t("notif_remote_clockout_title", self.config.language),
        )

    def _sync_remote_work_snapshot(
        self,
        session: TrackerWorkSession | None,
        source: str,
    ) -> None:
        """Persist and apply only server-provided Remote Work lifecycle state."""
        if session is not None and session.attendance_id and session.is_open:
            self._had_active_remote_session = True
            try:
                self.db.save_remote_work_session(
                    attendance_id=str(session.attendance_id),
                    project_id=session.project_id,
                    project_name=session.project_name,
                    check_in_utc=session.check_in_utc,
                    is_open=True,
                    tracker_allowed=session.tracker_allowed,
                    source=source,
                )
            except Exception as exc:
                logger.exception("Could not persist the TTS Remote Work session snapshot: %s", exc)
            self.tracker.set_remote_work_snapshot(
                attendance_id=session.attendance_id,
                project_id=session.project_id,
                project_name=session.project_name,
                active=True,
                tracker_allowed=session.tracker_allowed,
            )
            if not session.tracker_allowed:
                try:
                    self._remote_collector.discard(str(session.attendance_id))
                except Exception as exc:
                    logger.warning("Could not discard prohibited Remote Work evidence: %s", exc)
            self._evaluate_capture_eligibility()
            return

        active_attendance_id = None
        try:
            active_remote = self.db.get_active_remote_work_session()
            if active_remote is not None:
                active_attendance_id = str(active_remote["attendance_id"])
        except Exception:
            active_attendance_id = None
        try:
            self.db.clear_active_remote_work_sessions(source=source)
        except Exception as exc:
            logger.exception("Could not clear the TTS Remote Work session snapshot: %s", exc)
        self.tracker.set_remote_work_snapshot(
            attendance_id=None,
            project_id=None,
            project_name=None,
            active=False,
        )
        if self._had_active_remote_session:
            # Close Segments for the finished session without waiting for the timer.
            self._had_active_remote_session = False
            self._request_remote_flush(active_attendance_id)
        self._evaluate_capture_eligibility()

    def _on_signalr_day_final(self, payload: dict[str, Any]) -> None:
        """Reload the authoritative timeline after the Server finalizes a day."""
        logger.info(
            "Server finalized %s (finalAtUtc=%s, resultVersion=%s); refreshing its timeline.",
            payload.get("workDate"),
            payload.get("finalAtUtc"),
            payload.get("resultVersion"),
        )
        if self.api_client is None:
            return
        threading.Thread(
            target=self._refresh_finalized_day,
            args=(payload,),
            name="TrackerFinalizedDayRefresh",
            daemon=True,
        ).start()

    def _refresh_finalized_day(self, payload: dict[str, Any]) -> None:
        api_client = self.api_client
        work_date_value = payload.get("workDate")
        if api_client is None or not isinstance(work_date_value, str):
            return
        try:
            work_date = date.fromisoformat(work_date_value)
            timeline = api_client.get_tracker_timeline(work_date)
            if timeline.work_date != work_date_value or timeline.is_final is not True:
                raise TrackerApiError(
                    200,
                    "invalid_response",
                    "The refreshed timeline did not confirm the requested finalized day.",
                )
            announced_version = payload.get("resultVersion")
            if announced_version is not None and str(timeline.result_version) != str(announced_version):
                logger.warning(
                    "Timeline refresh for %s returned resultVersion=%s; DayFinal announced %s.",
                    work_date_value,
                    timeline.result_version,
                    announced_version,
                )
                return
            with self._server_state_lock:
                self._official_day_timelines[work_date_value] = timeline
            logger.info(
                "Loaded official Tracker timeline for %s (finalAtUtc=%s, resultVersion=%s).",
                work_date_value,
                timeline.final_at_utc,
                timeline.result_version,
            )
        except TrackerApiError as exc:
            logger.warning(
                "Could not refresh finalized Tracker day %s (%s): %s",
                work_date_value,
                exc.code,
                exc.message,
            )
        except (ValueError, TypeError) as exc:
            logger.warning("Ignoring invalid finalized day date %r: %s", work_date_value, exc)
        except Exception:
            logger.exception("Unexpected failure refreshing finalized Tracker day %s.", work_date_value)

    def get_official_day_timeline(self, work_date: date) -> TrackerDayTimeline | None:
        """Return the most recently fetched authoritative timeline for a date."""
        with self._server_state_lock:
            return self._official_day_timelines.get(work_date.isoformat())

    # ------------------------------------------------------------------
    # Server capture eligibility (contract 3.2)
    # ------------------------------------------------------------------
    def _refresh_capture_authority(self) -> bool:
        api_client = self.api_client
        if api_client is None:
            with self._server_state_lock:
                self._attendance_state = None
                self._attendance_state_status = "not_connected"
                self._attendance_state_received_monotonic = None
            return self._evaluate_capture_eligibility()
        try:
            state = api_client.get_attendance_state()
        except TrackerReauthenticationRequired as exc:
            logger.warning("Capture eligibility requires sign-in again: %s", exc.code)
            with self._server_state_lock:
                self._attendance_state = None
                self._attendance_state_status = "reauth_required"
                self._attendance_state_received_monotonic = None
        except TrackerApiError as exc:
            logger.warning("Could not refresh attendance/overtime eligibility (%s): %s", exc.code, exc.message)
            with self._server_state_lock:
                self._attendance_state = None
                self._attendance_state_status = "error"
                self._attendance_state_received_monotonic = None
        except Exception:
            logger.exception("Unexpected failure refreshing attendance/overtime eligibility.")
            with self._server_state_lock:
                self._attendance_state = None
                self._attendance_state_status = "error"
                self._attendance_state_received_monotonic = None
        else:
            with self._server_state_lock:
                self._attendance_state = state
                self._attendance_state_status = "ready"
                self._attendance_state_received_monotonic = time.monotonic()
        return self._evaluate_capture_eligibility()

    def _evaluate_capture_eligibility(self) -> bool:
        """Recompute Server authorization for either launch mode."""
        with self._server_state_lock:
            snapshot = self._server_snapshot
            load_state = self._server_load_state
            hello_received = self._hello_received_monotonic
            attendance_state = self._attendance_state
            attendance_status = self._attendance_state_status
            attendance_received = self._attendance_state_received_monotonic
            settings_received = getattr(self, "_settings_received_monotonic", None)
        now_monotonic = time.monotonic()
        hello_is_authoritative = (
            snapshot is not None
            and load_state == "ready"
            and hello_received is not None
            and now_monotonic - hello_received <= HELLO_REFRESH_SECONDS * 1.5
        )
        attendance_is_authoritative = (
            attendance_state is not None
            and attendance_status == "ready"
            and attendance_received is not None
            and now_monotonic - attendance_received <= SERVER_AUTHORITY_MAX_AGE_SECONDS
        )
        settings_are_authoritative = (
            snapshot is not None
            and snapshot.settings is not None
            and load_state == "ready"
            and settings_received is not None
            and now_monotonic - settings_received <= HELLO_REFRESH_SECONDS * 1.5
        )
        start, end = shift_window(snapshot.shift) if hello_is_authoritative and snapshot else (None, None)
        policy = evaluate_capture_policy(
            datetime.now(timezone.utc),
            shift_start_utc=start,
            shift_end_utc=end,
            attendance_active=(
                attendance_state.attendance_active if attendance_is_authoritative and attendance_state else False
            ),
            server_overtime_active=(
                attendance_state.can_clock_in_with_overtime if attendance_is_authoritative and attendance_state else False
            ),
            server_overtime_request_id=(
                attendance_state.overtime_request_id if attendance_is_authoritative and attendance_state else None
            ),
            tracking_enabled=(
                snapshot.settings.tracking_enabled
                if settings_are_authoritative and snapshot and snapshot.settings
                else False
            ),
            app_tracking_enabled=(
                snapshot.settings.app_tracking
                if settings_are_authoritative and snapshot and snapshot.settings
                else False
            ),
            tracker_allowed=getattr(
                self.tracker,
                "remote_session_collection_allowed",
                True,
            ),
        )
        result = policy.eligibility
        if result.eligible != self.tracker.server_eligible or result.reason != self._last_eligibility_reason:
            logger.info(
                "Server capture eligibility: eligible=%s reason=%s (shift=%s attendance=%s overtime=%s)",
                result.eligible,
                result.reason,
                result.shift_active,
                result.attendance_active,
                result.overtime_active,
            )
            self._last_eligibility_reason = result.reason
        self.tracker.set_server_eligible(policy.capture_allowed)
        self.tracker.set_server_tracking_enabled(policy.tracking_enabled)
        self.tracker.set_server_app_tracking_enabled(policy.app_tracking_enabled)
        self._apply_attendance_clock(attendance_state, attendance_is_authoritative)
        return policy.capture_allowed

    @staticmethod
    def _local_date_of_utc(value: str) -> date | None:
        """Local calendar date of a Server UTC timestamp (``None`` if unusable)."""
        text = str(value).strip()
        if text.endswith(("Z", "z")):
            text = text[:-1] + "+00:00"
        try:
            return datetime.fromisoformat(text).astimezone().date()
        except (TypeError, ValueError):
            return None

    def _apply_attendance_clock(self, attendance_state: Any, authoritative: bool) -> None:
        """Mirror Server attendance into the tracker's clock-in state.

        Only a fresh Server attendance may authorize a presence check, so an
        unknown/stale response clears the clock-in flag instead of reusing the
        previous value. The day flag stays set after a confirmed clock-out so
        the tray can show the finalized total, and is cleared at midnight or
        when the Server reports no attendance for today.
        """
        if not authoritative or attendance_state is None:
            self.tracker.set_clocked_in(False)
            return

        clocked_in = bool(getattr(attendance_state, "attendance_active", False))
        session_today = clocked_in
        if not clocked_in:
            clock_out_at = getattr(attendance_state, "clock_out_at_utc", None)
            if getattr(attendance_state, "attendance_id", None) and clock_out_at:
                session_today = self._local_date_of_utc(clock_out_at) == datetime.now().date()
        self.tracker.set_clocked_in(clocked_in)
        self.tracker.set_session_today(session_today)

    def _start_eligibility_watch(self) -> None:
        with self._server_state_lock:
            if self._eligibility_watch_thread is not None and self._eligibility_watch_thread.is_alive():
                return
            self._eligibility_watch_stop_event.clear()
            self._eligibility_watch_thread = threading.Thread(
                target=self._eligibility_watch_worker,
                name="ServerEligibilityWatch",
                daemon=True,
            )
            self._eligibility_watch_thread.start()

    def _eligibility_watch_worker(self) -> None:
        """Refresh authoritative shift, attendance, and overtime state."""
        last_hello = 0.0
        while not self._eligibility_watch_stop_event.is_set():
            self._refresh_capture_authority()
            if self.api_client is not None:
                if time.monotonic() - last_hello >= HELLO_REFRESH_SECONDS:
                    with self._server_state_lock:
                        can_refresh = not self._server_request_in_progress
                    if can_refresh:
                        last_hello = time.monotonic()
                        self._start_server_request(load_hello=True)
            if self._eligibility_watch_stop_event.wait(ELIGIBILITY_POLL_SECONDS):
                break

    # ------------------------------------------------------------------
    # Remote Work Segments and durable upload
    # ------------------------------------------------------------------
    def _start_remote_sync(self) -> None:
        if self._remote_uploader is None:
            return
        with self._server_state_lock:
            if self._remote_sync_thread is not None and self._remote_sync_thread.is_alive():
                return
            self._remote_sync_stop_event.clear()
            self._remote_sync_thread = threading.Thread(
                target=self._remote_sync_worker,
                name="RemoteWorkSync",
                daemon=True,
            )
            self._remote_sync_thread.start()

    def _remote_sync_worker(self) -> None:
        assert self._remote_uploader is not None
        self._remote_uploader.reset_stale()
        while not self._remote_sync_stop_event.wait(REMOTE_SYNC_INTERVAL_SECONDS):
            self._remote_sync_once()

    def _remote_sync_once(self) -> None:
        assert self._remote_uploader is not None
        try:
            with self._server_state_lock:
                snapshot = self._server_snapshot
                load_state = self._server_load_state
            settings = snapshot.settings if snapshot else None
            if load_state != "ready" or settings is None:
                return
            if settings.tracking_enabled:
                session = self.db.get_active_remote_work_session()
                now_epoch = int(time.time())
                if session is not None:
                    if self.tracker.capture_allowed and int(session.get("tracker_allowed") or 0):
                        self._remote_collector.collect(now_epoch, session)
                else:
                    self._remote_collector.flush(now_epoch)
            # Even with tracking disabled, drain already-held items so the
            # Server can return its final tracking_disabled disposition.
            self._remote_uploader.upload_pending()
        except Exception as exc:
            logger.warning("Remote Work synchronization cycle failed: %s", exc)

    def _request_remote_flush(self, attendance_id: str | None = None) -> None:
        if self._remote_uploader is None:
            return
        threading.Thread(
            target=self._flush_remote_activity,
            args=(attendance_id,),
            name="RemoteWorkFlush",
            daemon=True,
        ).start()

    def _flush_remote_activity(self, attendance_id: str | None = None) -> None:
        try:
            with self._server_state_lock:
                snapshot = self._server_snapshot
                load_state = self._server_load_state
            if self._remote_uploader is not None and load_state == "ready" and snapshot and snapshot.settings:
                if snapshot.settings.tracking_enabled:
                    self._remote_collector.flush(int(time.time()), attendance_id)
                self._remote_uploader.upload_pending()
        except Exception as exc:
            logger.warning("Could not flush Remote Work Segments: %s", exc)

    def _on_signalr_settings_changed(self, settings: TrackerServerSettings) -> None:
        with self._server_state_lock:
            if self._server_snapshot is None:
                self._server_snapshot = TrackerHelloData(None, settings, None, (), None)
            else:
                self._server_snapshot = replace(self._server_snapshot, settings=settings)
            self._settings_received_monotonic = time.monotonic()
        self.tracker.set_server_tracking_enabled(settings.tracking_enabled)
        self.tracker.set_server_app_tracking_enabled(settings.app_tracking)
        self._evaluate_capture_eligibility()

    def _on_signalr_relogin_required(self, reason: str | None) -> None:
        logger.info("The TTS server requested device reauthentication: %s", reason or "no reason provided")
        self._handle_relogin_required(reason)

    def _on_signalr_status_changed(self, status: str) -> None:
        with self._server_state_lock:
            self._signalr_status = status
            if status == "reauth_required":
                self._server_load_state = "reauth_required"
        self._on_server_state_change()

    def _start_server_fallback_polling(self) -> None:
        with self._server_state_lock:
            if self._server_poll_thread is not None and self._server_poll_thread.is_alive():
                return
            self._server_poll_stop_event.clear()
            self._server_poll_thread = threading.Thread(
                target=self._server_fallback_poll_worker,
                name="TrackerServerFallbackPoll",
                daemon=True,
            )
            self._server_poll_thread.start()

    def _server_fallback_poll_worker(self) -> None:
        while not self._server_poll_stop_event.wait(SERVER_SESSION_FALLBACK_POLL_SECONDS):
            self._refresh_server_session_if_signalr_unavailable()

    def _refresh_server_session_if_signalr_unavailable(self) -> None:
        with self._server_state_lock:
            should_refresh = (
                self.api_client is not None
                and self._server_snapshot is not None
                and self._signalr_status != "connected"
                and self._server_load_state not in {"loading", "reauth_required"}
                and not self._server_request_in_progress
            )
        if should_refresh:
            self._start_server_request(load_hello=False)

    def _start_server_request(self, *, load_hello: bool) -> None:
        if self.api_client is None:
            return
        with self._server_state_lock:
            if self._server_request_in_progress:
                return
            self._server_request_in_progress = True
            self._server_load_state = "loading"
        self._on_server_state_change()
        threading.Thread(
            target=self._server_request_worker,
            args=(load_hello,),
            name="TrackerServerState",
            daemon=True,
        ).start()

    def _server_request_worker(self, load_hello: bool) -> None:
        api_client = self.api_client
        if api_client is None:
            return
        loaded_hello = load_hello
        try:
            if load_hello:
                snapshot = api_client.hello()
            else:
                session = api_client.get_current_session()
                with self._server_state_lock:
                    snapshot = self._server_snapshot
                    signalr_connected = self._signalr_status == "connected"
                if snapshot is None:
                    snapshot = api_client.hello()
                    loaded_hello = True
                elif not signalr_connected:
                    snapshot = replace(snapshot, session=session)
            with self._server_state_lock:
                if load_hello or self._signalr_status != "connected":
                    self._server_snapshot = snapshot
                self._server_load_state = "ready"
                if loaded_hello:
                    self._hello_received_monotonic = time.monotonic()
                    self._settings_received_monotonic = time.monotonic()
            self.tracker.set_server_tracking_enabled(
                bool(snapshot.settings and snapshot.settings.tracking_enabled)
            )
            self.tracker.set_server_app_tracking_enabled(
                bool(snapshot.settings and snapshot.settings.app_tracking)
            )
            self._sync_remote_work_snapshot(snapshot.session, "hello" if load_hello else "poll")
            if load_hello and self.signalr_client is not None:
                self.signalr_client.start()
                self._start_server_fallback_polling()
        except TrackerReauthenticationRequired as exc:
            logger.warning("TTS device requires sign-in again: %s", exc.code)
            with self._server_state_lock:
                self._server_load_state = "reauth_required"
        except TrackerApiError as exc:
            logger.warning("Could not load TTS server state (%s): %s", exc.code, exc.message)
            with self._server_state_lock:
                self._server_load_state = "offline" if exc.is_temporary else "error"
        except Exception:
            logger.exception("Unexpected failure while loading TTS server state.")
            with self._server_state_lock:
                self._server_load_state = "error"
        finally:
            with self._server_state_lock:
                self._server_request_in_progress = False
            self._on_server_state_change()
            self._evaluate_capture_eligibility()

    def _retry_server_session(self) -> None:
        with self._server_state_lock:
            load_hello = self._server_snapshot is None
            state = self._server_load_state
            signalr_status = self._signalr_status
        if state == "reauth_required":
            return
        if self.signalr_client is not None and signalr_status != "connected":
            if self.signalr_client.is_running:
                self.signalr_client.retry()
            elif state == "ready":
                self.signalr_client.start()
            else:
                self._start_server_request(load_hello=True)
            return
        self._start_server_request(load_hello=load_hello)

    def _handle_relogin_required(self, reason: str | None = None) -> None:
        with self._reauth_lock:
            if self._reauth_in_progress:
                return
            self._reauth_in_progress = True
        with self._server_state_lock:
            self._server_load_state = "reauth_required"
        if self.signalr_client is not None:
            self.signalr_client.request_stop()
        self._on_server_state_change()

        session = self.api_client.session if self.api_client is not None else self.auth_session
        if session is None:
            self._quit()
            return
        profile_without_token = replace(session.profile, device_token="")
        try:
            save_profile(profile_without_token)
        except TrackerCredentialStoreError as exc:
            logger.error("Could not remove the revoked device token from secure storage: %s", exc)
            self._on_notification(
                t("tracker_login_secure_storage_error", self.config.language),
                "BUSSMA_TTS",
            )
            self._quit()
            return
        session_without_token = replace(session, profile=profile_without_token)
        self.auth_session = session_without_token
        if self.api_client is not None:
            self.api_client.replace_session(session_without_token)
        self._show_relogin_dialog(
            session_without_token,
            t("tracker_login_required_again", self.config.language),
        )

    def _show_relogin_dialog(self, session: TrackerAuthSession, error_message: str) -> None:
        def on_submit(tenant: str, email: str, password: str, server_url: str) -> None:
            profile = TrackerAuthProfile(
                tenant=tenant,
                email=email,
                device_id=session.profile.device_id,
                server_url=server_url,
            )
            threading.Thread(
                target=self._complete_relogin,
                args=(profile, password),
                name="TrackerRelogin",
                daemon=True,
            ).start()

        def on_cancel() -> None:
            with self._reauth_lock:
                self._reauth_in_progress = False
            self._quit()

        show_tracker_login_dialog_async(
            on_submit,
            on_cancel,
            tenant=session.profile.tenant,
            email=session.profile.email,
            server_url=session.profile.server_url,
            error_message=error_message,
            lang=self.config.language,
        )

    def _complete_relogin(self, profile: TrackerAuthProfile, password: str) -> None:
        try:
            session = TrackerAuthClient(profile.server_url).login(profile, password)
            save_profile(session.profile)
        except TrackerAuthError as exc:
            logger.warning("TTS sign-in after token revocation failed (%s).", exc.code)
            message = (
                t("tracker_login_server_unavailable", self.config.language)
                if exc.is_temporary
                else exc.message
            )
            current_session = self.api_client.session if self.api_client is not None else self.auth_session
            if current_session is not None:
                self._show_relogin_dialog(current_session, message)
            return
        except TrackerCredentialStoreError as exc:
            logger.error("Could not securely save the renewed TTS device credentials: %s", exc)
            self._on_notification(
                t("tracker_login_secure_storage_error", self.config.language),
                "BUSSMA_TTS",
            )
            self._quit()
            return
        finally:
            password = ""

        if self.signalr_client is not None:
            self.signalr_client.stop()
        if self.api_client is not None:
            self.api_client.replace_session(session)
        self.auth_session = session
        with self._reauth_lock:
            self._reauth_in_progress = False
        self._start_server_request(load_hello=True)

    def _on_notification(self, message: str, title: str) -> None:
        if self._icon:
            try:
                self._icon.notify(message, title)
            except Exception as exc:
                logger.warning("Notification error: %s", exc)

    def _toggle_pause(self) -> None:
        if self.tracker.is_paused():
            if self.tracker.can_resume_tracking:
                self.tracker.toggle_pause()
                self._on_tracker_state_change()
            return
        if not self.tracker.can_pause_tracking:
            return

        def on_selected(minutes: int | None) -> None:
            if minutes is None:
                return  # Tk-unavailable fallback (BUG-05)
            self.tracker.toggle_pause(minutes)
            self._on_tracker_state_change()

        show_pause_dialog_async(on_selected, lang=self.config.language)

    def _open_settings(self) -> None:
        def on_save(new_config: Config) -> None:
            self.config = new_config
            self.tracker.set_config(new_config)
            # Apply the persisted verbosity immediately (no restart needed).
            set_level(new_config.log_level)
            logging.getLogger(__name__).info("Settings saved; language=%s", new_config.language)
            # Update autostart registry key if changed
            set_autostart(new_config.autostart_enabled)

            self._on_tracker_state_change()
            if self._icon:
                self._icon.notify(t("notif_settings_saved", new_config.language), "BUSSMA_TTS")

        show_settings_dialog_async(self.config, on_save, db=self.db)

    def _open_dashboard(self) -> None:
        try:
            dashboard_file = open_dashboard(
                self.db,
                self.config,
                target_date=date.today(),
                api_client=self.api_client,
            )
            if self._icon:
                self._icon.notify(t("notif_dashboard_opened", self.config.language), "BUSSMA_TTS")
        except Exception as exc:
            logger.error("Error opening dashboard: %s", exc)
            if self._icon:
                self._icon.notify(f"Could not open dashboard: {exc}", "BUSSMA_TTS")

    def _check_update_manual(self) -> None:
        """Triggered when the user clicks 'Check for Updates' in tray menu."""
        lang = self.config.language
        if self._icon:
            try:
                self._icon.notify(t("update_checking", lang), "BUSSMA_TTS")
            except Exception:
                pass

        def _worker() -> None:
            source = (getattr(self.config, "update_source_path", "") or "").strip()
            if not source:
                from time_tracker.core.config import DEFAULT_CONFIG
                source = DEFAULT_CONFIG.get("update_source_path", "")

            error_reason: list[str | None] = [None]

            def on_reject(reason: str) -> None:
                error_reason[0] = reason

            try:
                info = check_for_update(source, APP_VERSION, on_reject=on_reject)
            except Exception as exc:
                logger.warning("Manual update check failed: %s", exc)
                info = None
                error_reason[0] = str(exc)

            if info:
                self._on_update_available(info, is_manual=True)
            elif error_reason[0]:
                show_info_dialog_async(
                    title=t("update_check_title", lang),
                    message=t("update_check_fail_msg", lang),
                    lang=lang,
                    is_success=False,
                )
            else:
                show_info_dialog_async(
                    title=t("update_check_title", lang),
                    message=t("update_up_to_date_msg", lang, version=APP_VERSION),
                    lang=lang,
                    is_success=True,
                )

        threading.Thread(target=_worker, daemon=True).start()

    def _on_update_available(self, info: UpdateInfo, is_manual: bool = False) -> None:
        """Offer to run or download the newer installer."""
        if self.launch_mode == "autostart" and not is_manual:
            # A hidden watcher must not open a dialog just because Windows
            # started it; the offer stays available from the tray menu.
            logger.info("Autostart launch: deferring the update offer for version %s.", info.version)
            return
        lang = self.config.language
        today_str = datetime.now().date().isoformat()

        def on_later() -> None:
            # Snooze for today: next day auto-checker will ask again
            try:
                self.db.set_setting("last_update_declined_date", today_str)
            except Exception as exc:
                logger.debug("Could not store update decline date: %s", exc)

        def on_install_ready(installer_path: Path) -> None:
            if not launch_installer(
                installer_path,
                info.sha256,
                required_publisher=getattr(self.config, "required_update_publisher", ""),
                prompt_after_install=True,
                language=lang,
            ):
                if self._icon:
                    self._icon.notify(t("update_launch_fail", lang), "BUSSMA_TTS")
                return
            logger.info("Installer launched for version %s; exiting.", info.version)
            self._quit()

        def on_click_install() -> None:
            if info.download_url:
                show_download_progress_dialog(info, on_install_ready, lang=lang)
            elif info.installer_path:
                on_install_ready(info.installer_path)

        show_update_dialog_async(info.version, info.notes, on_click_install, on_later=on_later, lang=lang)

    def _open_log_folder(self) -> None:
        """Reveal the log files from the tray menu."""
        logger.info("Opening the log folder from the tray menu.")
        if not open_log_folder():
            self._on_notification(
                t("notif_open_logs_failed", self.config.language, path=get_log_dir()),
                "BUSSMA_TTS",
            )

    def _create_diagnostics(self) -> None:
        """Zip logs + a system report in the background and reveal the result."""
        lang = self.config.language

        def _worker() -> None:
            extra: dict[str, object] = {}
            try:
                extra["current_status"] = self.tracker.current_status
                extra["database"] = str(self.db.db_path)
            except Exception:
                logger.debug("Could not collect tracker state for diagnostics", exc_info=True)

            try:
                bundle = create_diagnostics_bundle(extra)
            except Exception as exc:
                logger.error("Diagnostics bundle failed", exc_info=True)
                self._on_notification(
                    t("notif_diagnostics_failed", lang, error=describe_exception(exc)),
                    "BUSSMA_TTS",
                )
                return

            try:
                os.startfile(str(bundle.parent))
            except Exception:
                logger.debug("Could not open the diagnostics folder", exc_info=True)

            self._on_notification(
                t("notif_diagnostics_saved", lang, filename=bundle.name), "BUSSMA_TTS"
            )

        threading.Thread(target=_worker, name="Diagnostics", daemon=True).start()

    def _show_about(self) -> None:
        show_about_dialog_async(version=APP_VERSION, lang=self.config.language)

    def _logout(self) -> None:
        if self.auth_session is None:
            return
        with self._logout_lock:
            if self._logout_in_progress:
                return
            self._logout_in_progress = True

        threading.Thread(
            target=self._confirm_logout_worker,
            name="TrackerLogoutConfirm",
            daemon=True,
        ).start()

    def _confirm_logout_worker(self) -> None:
        answer = win32_message_box(
            t("logout_confirm_title", self.config.language),
            t("logout_confirm_message", self.config.language),
            0x04 | 0x20,
        )
        if answer != 6:
            with self._logout_lock:
                self._logout_in_progress = False
            return

        self._logout_worker()

    def _logout_worker(self) -> None:
        session = self.api_client.session if self.api_client is not None else self.auth_session
        if session is None:
            return
        try:
            TrackerAuthClient(session.profile.server_url).logout(session.profile)
        except TrackerAuthError as exc:
            if exc.status_code != 401 and exc.code != "tracker.relogin_required":
                logger.warning("Could not sign out from the TTS server: %s", exc)
                self._on_notification(
                    t("logout_failed", self.config.language),
                    "BUSSMA_TTS",
                )
                with self._logout_lock:
                    self._logout_in_progress = False
                return
            logger.info("The TTS device was already revoked while signing out.")

        try:
            clear_profile()
        except TrackerCredentialStoreError as exc:
            logger.error("Server logout succeeded but the local TTS profile could not be removed: %s", exc)
            win32_message_box(
                t("logout_confirm_title", self.config.language),
                t("logout_local_cleanup_failed", self.config.language),
                0x10,
            )

        if self.signalr_client is not None:
            self.signalr_client.stop()
        self._server_poll_stop_event.set()
        logger.info("TTS device signed out; stopping the tracker.")
        self.tracker.stop()
        if self._icon:
            self._icon.stop()

    def _quit(self) -> None:
        logger.info("Quit requested via tray menu.")
        self._server_poll_stop_event.set()
        self.tracker.stop()
        if self._icon:
            self._icon.stop()

    def _hook_icon_menu_events(self) -> None:
        """Safely intercept right-clicks to refresh the menu before it opens
        and mark it as open so background metric ticks don't destroy its Win32 handle.
        """
        if not self._icon or sys.platform != "win32":
            return
        try:
            from pystray._util import win32
            orig_on_notify = self._icon._on_notify

            def safe_on_notify(wparam, lparam):
                if lparam == win32.WM_RBUTTONUP:
                    # User clicked to open menu: rebuild menu freshly before TrackPopupMenuEx runs
                    try:
                        self._icon.menu = self._build_menu()
                    except Exception as exc:
                        logger.warning("Error building menu on right-click: %s", exc)
                    self._is_menu_open = True
                    try:
                        return orig_on_notify(wparam, lparam)
                    finally:
                        self._is_menu_open = False
                return orig_on_notify(wparam, lparam)

            self._icon._message_handlers[win32.WM_NOTIFY] = safe_on_notify
            self._menu_hook_active = True
        except Exception as exc:
            self._menu_hook_active = False
            logger.warning(
                "Could not hook tray icon menu events (%s); falling back to plain menu rebuilds.",
                exc,
            )

    def run(self) -> None:
        initial_img = self._get_icon_image("Active")
        initial_menu = self._build_menu()
        initial_tooltip = self._format_tooltip()

        self._icon = pystray.Icon(
            name="TimeTracker",
            icon=initial_img,
            title=initial_tooltip,
            menu=initial_menu,
        )

        self._hook_icon_menu_events()

        logger.info("TrayApp starting event loop.")
        self._start_eligibility_watch()
        self._start_remote_sync()
        if self.api_client is not None:
            self._start_server_request(load_hello=True)
        try:
            self._icon.run()
        finally:
            self._server_poll_stop_event.set()
            self._remote_sync_stop_event.set()
            self._eligibility_watch_stop_event.set()
            if self.signalr_client is not None:
                self.signalr_client.stop()
