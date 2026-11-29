"""Core Tracker engine for TimeTracker.

Monitors user activity using Windows GetLastInputInfo, enforces server eligibility,
handles local pause mode, and provides health reminders and local dashboard metrics.
"""

from __future__ import annotations

import ctypes
import functools
import logging
import sys
import threading
import time
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Callable

from time_tracker.core.calculator import (
    AppUsageItem,
    DayMetrics,
    calculate_day_metrics,
    format_duration_hm,
    get_day_boundaries,
    presence_credit_intervals,
)
from time_tracker.core.command_bus import CommandBus
from time_tracker.core.config import APP_VERSION, Config
from time_tracker.core.database import Database
from time_tracker.ui.dialogs import (
    is_dialog_showing,
    show_active_check_dialog_async,
)
from time_tracker.localization.i18n import t
from time_tracker.core.retention import (
    active_check_interval_seconds,
    bucket_records_by_day,
    get_day_app_usage,
    get_day_metrics,
    metrics_from_summary,
    purge_old_data,
)
from time_tracker.system.updater import UpdateInfo, check_for_update

logger = logging.getLogger(__name__)

# Named constants (QUAL-06) instead of inline magic numbers.
PAUSE_UNTIL_RESUMED_SECONDS = 86400 * 30  # ~30 days, effectively "until resumed"
SLEEP_WAKE_THRESHOLD_SECONDS = 300.0
WORKSTATION_LOCK_IDLE_FLOOR_SECONDS = 1800.0
ACTIVE_CHECK_TIMEOUT_SECONDS = 60
GRACE_PERIOD_DEFAULT_SECONDS = 180.0


def _command(method):
    """Execute a tracker method on the single command-bus owner thread.

    Re-entrant calls (a handler calling another handler) run inline because the
    bus recognises its owner; calls made while the bus is not running also run
    inline, which is how the unit tests drive the tracker directly.
    """

    @functools.wraps(method)
    def wrapper(self, *args, **kwargs):
        return self._bus.invoke(method, self, *args, **kwargs)

    return wrapper


# Windows API structures
class LASTINPUTINFO(ctypes.Structure):
    _fields_ = [
        ("cbSize", ctypes.c_uint),
        ("dwTime", ctypes.c_uint),
    ]


# Win32 prototypes are declared explicitly (P1-7). Without argtypes/restype the
# default c_int return type truncates 64-bit HANDLEs, so QueryFullProcessImageNameW
# fails ("Unknown" app names) and CloseHandle leaks a handle per call.
_IS_WINDOWS = sys.platform == "win32"
_user32: Any = None
_kernel32: Any = None

if _IS_WINDOWS:
    try:
        from ctypes import wintypes

        _user32 = ctypes.WinDLL("user32", use_last_error=True)
        _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

        _user32.GetLastInputInfo.argtypes = [ctypes.POINTER(LASTINPUTINFO)]
        _user32.GetLastInputInfo.restype = wintypes.BOOL

        _user32.GetForegroundWindow.argtypes = []
        _user32.GetForegroundWindow.restype = wintypes.HWND

        _user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
        _user32.GetWindowTextW.restype = ctypes.c_int

        _user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
        _user32.GetWindowThreadProcessId.restype = wintypes.DWORD

        _user32.OpenInputDesktop.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        _user32.OpenInputDesktop.restype = wintypes.HANDLE
        _user32.CloseDesktop.argtypes = [wintypes.HANDLE]
        _user32.CloseDesktop.restype = wintypes.BOOL

        _kernel32.GetTickCount.argtypes = []
        _kernel32.GetTickCount.restype = wintypes.DWORD

        _kernel32.GetTickCount64.argtypes = []
        _kernel32.GetTickCount64.restype = ctypes.c_ulonglong

        _kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        _kernel32.OpenProcess.restype = wintypes.HANDLE

        _kernel32.QueryFullProcessImageNameW.argtypes = [
            wintypes.HANDLE,
            wintypes.DWORD,
            wintypes.LPWSTR,
            ctypes.POINTER(wintypes.DWORD),
        ]
        _kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL

        _kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        _kernel32.CloseHandle.restype = wintypes.BOOL
    except Exception:  # pragma: no cover - non-Windows or restricted runtime
        _user32 = None
        _kernel32 = None

PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
DESKTOP_READOBJECTS = 0x0001


def get_last_input_tick() -> int | None:
    """Return GetLastInputInfo dwTime in milliseconds, or None when unavailable.

    ``None`` means "unknown" (P1-7): callers must skip the tick instead of
    assuming the machine has been idle since boot.
    """
    if _user32 is None:
        return None
    lii = LASTINPUTINFO()
    lii.cbSize = ctypes.sizeof(LASTINPUTINFO)
    if _user32.GetLastInputInfo(ctypes.byref(lii)):
        return int(lii.dwTime)
    return None


def get_system_tick_count() -> int:
    """Return system tick count in milliseconds (32-bit DWORD matching GetLastInputInfo)."""
    if _kernel32 is None:
        return 0
    try:
        if hasattr(_kernel32, "GetTickCount"):
            return int(_kernel32.GetTickCount())
        return int(_kernel32.GetTickCount64() & 0xFFFFFFFF)
    except Exception:
        return 0


def get_active_window_title(hwnd: int | None = None) -> str:
    """Return the title text of the foreground window (or given HWND)."""
    if _user32 is None:
        return ""
    try:
        target_hwnd = hwnd or _user32.GetForegroundWindow()
        if not target_hwnd:
            return ""
        buf = ctypes.create_unicode_buffer(512)
        length = _user32.GetWindowTextW(target_hwnd, buf, 512)
        if length > 0:
            return buf.value
        return ""
    except Exception:
        return ""


# Cache active foreground process to avoid high-frequency OpenProcess/CloseHandle polling
_last_foreground_hwnd: int | None = None
_last_foreground_app: str = "Unknown"
_app_name_cache_lock = threading.Lock()


def reset_active_app_cache() -> None:
    """Reset the cached foreground window HWND and application name."""
    global _last_foreground_hwnd, _last_foreground_app
    with _app_name_cache_lock:
        _last_foreground_hwnd = None
        _last_foreground_app = "Unknown"


def get_active_application_name() -> str:
    """Return the executable name of the current foreground window.

    Caches the result by foreground window handle (HWND) to prevent frequent
    expensive OpenProcess/CloseHandle calls during polling on low-end systems.
    """
    global _last_foreground_hwnd, _last_foreground_app
    if _user32 is None or _kernel32 is None:
        return "Unknown"
    try:
        hwnd = _user32.GetForegroundWindow()
        if not hwnd:
            with _app_name_cache_lock:
                _last_foreground_hwnd = None
                _last_foreground_app = "Idle / System"
            return "Idle / System"

        with _app_name_cache_lock:
            if hwnd == _last_foreground_hwnd and _last_foreground_app != "Unknown":
                return _last_foreground_app

        pid = ctypes.c_ulong(0)
        _user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if not pid.value:
            with _app_name_cache_lock:
                _last_foreground_hwnd = hwnd
                _last_foreground_app = "Idle / System"
            return "Idle / System"

        h_process = _kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid.value)
        if not h_process:
            with _app_name_cache_lock:
                _last_foreground_hwnd = hwnd
                _last_foreground_app = "Unknown"
            return "Unknown"

        try:
            buf = ctypes.create_unicode_buffer(1024)
            size = ctypes.c_ulong(1024)
            app_name = "Unknown"
            if _kernel32.QueryFullProcessImageNameW(h_process, 0, buf, ctypes.byref(size)):
                app_name = Path(buf.value).name
            with _app_name_cache_lock:
                _last_foreground_hwnd = hwnd
                _last_foreground_app = app_name
            return app_name
        finally:
            _kernel32.CloseHandle(h_process)
    except Exception:
        return "Unknown"


def is_workstation_locked() -> bool:
    """Return True if the Windows workstation/desktop session is locked (Win+L / Screen Saver)."""
    if _user32 is None:
        return False
    h_desk = None
    try:
        h_desk = _user32.OpenInputDesktop(0, False, DESKTOP_READOBJECTS)
        return not h_desk
    except Exception:
        return False
    finally:
        if h_desk:
            try:
                _user32.CloseDesktop(h_desk)
            except Exception:
                pass


class ActivityTracker:
    def __init__(
        self,
        db: Database,
        config: Config,
        show_active_dialog_fn: Callable[..., Any] | None = None,
        get_last_input_tick_fn: Callable[[], int] | None = None,
        get_system_tick_count_fn: Callable[[], int] | None = None,
        is_locked_fn: Callable[[], bool] | None = None,
        time_fn: Callable[[], float] | None = None,
        now_dt_fn: Callable[[], datetime] | None = None,
        get_active_app_fn: Callable[[], str] | None = None,
        get_foreground_hwnd_fn: Callable[[], int | None] | None = None,
        get_window_title_fn: Callable[[int | None], str] | None = None,
    ) -> None:
        self.db = db
        self.config = config

        self._running = False
        # Single writer: all state mutations run on the command bus worker.
        self._bus = CommandBus(tick_fn=self._tick_safe, get_interval=self._get_tick_interval)

        # Injected helpers for testing
        self._show_active_dialog_fn = show_active_dialog_fn or show_active_check_dialog_async
        self._get_last_input_tick = get_last_input_tick_fn or get_last_input_tick
        self._get_system_tick_count = get_system_tick_count_fn or get_system_tick_count
        self._is_workstation_locked = is_locked_fn or is_workstation_locked
        self._time_fn = time_fn or time.time
        self._now_dt_fn = now_dt_fn or datetime.now
        self._get_active_app_fn = get_active_app_fn or get_active_application_name
        self._get_foreground_hwnd_fn = get_foreground_hwnd_fn
        self._get_window_title_fn = get_window_title_fn or get_active_window_title

        # Window polling caching (Proposal 1)
        self._last_hwnd: int | None = None
        self._last_app_name: str = "Unknown"
        self._last_window_title: str = ""


        # Input tracking state
        self._last_dw_time: int = 0
        self._last_input_ts: int = int(self._time_fn())
        self._prev_tick_wall_clock: float = self._time_fn()
        self._last_heartbeat_ts: float = 0.0
        self._idle_seconds: float = 0.0
        self._continuous_active_seconds: float = 0.0

        # Active Check (Cattr-style) state
        self._active_check_cycle_start_ts: float = self._time_fn()
        self._active_check_popup_showing: bool = False
        self._active_check_popup_started_ts: float = 0.0
        self._active_check_idle_mode: bool = False

        # Day state
        self._current_date: date = date.today()

        # Local pause and reminders
        self._pause_until_ts: int | None = None
        self._last_eod_notified_date: date | None = None
        self._last_stretch_reminder_ts: int = 0

        self._remote_work_session_active: bool = False
        self._remote_attendance_id: str | None = None
        self._remote_project_id: str | None = None
        self._remote_project_name: str | None = None
        # Approved collection gates (contract 3.2 and Appendix C.1).
        # ``_server_eligible`` follows authoritative Server conditions for both
        # automatic and deliberate launches.
        # ``_remote_activity_allowed`` is False when the active session's
        # trackerAllowed is false (no collection/attribution for it).
        self._launch_mode: str = "manual"
        self._server_eligible: bool = False
        self._remote_activity_allowed: bool = True
        self._remote_session_collection_allowed: bool = True
        self._server_tracking_enabled: bool = True
        self._server_app_tracking_allowed: bool = True

        # Metrics cache (P1-3): the day is recomputed at most every 30 s and the
        # week/month ranges at most once a minute, unless a mutation forces it.
        self._metrics_ts: float = 0.0
        self._period_totals_ts: float = 0.0
        self._last_event_ts: int = 0
        self.DAY_METRICS_MAX_AGE = 30.0
        self.PERIOD_TOTALS_MAX_AGE = 60.0

        # Metrics cache
        self._current_status: str = "Active"
        self._today_metrics: DayMetrics | None = None
        self._today_app_usage: list[AppUsageItem] = []
        self._week_worked_seconds: int = 0
        self._week_target_seconds: int = int(config.weekly_target_hours * 3600)
        self._month_worked_seconds: int = 0
        self._month_target_seconds: int = 0
        self._has_error: bool = False

        # Callbacks
        self.on_state_change: Callable[[], None] | None = None
        self.on_notification: Callable[[str, str], None] | None = None
        self.on_update_available: Callable[[UpdateInfo], None] | None = None

    # ---------------------------------------------------------
    # Properties & Status
    # ---------------------------------------------------------
    @property
    def current_status(self) -> str:
        return self._current_status

    @property
    def today_metrics(self) -> DayMetrics | None:
        return self._today_metrics

    @property
    def today_app_usage(self) -> list[AppUsageItem]:
        return self._today_app_usage

    @property
    def top_app_formatted(self) -> str:
        if self._today_app_usage:
            top = self._today_app_usage[0]
            return f"{top.app_name} ({top.formatted})"
        return "None"

    @property
    def week_summary_formatted(self) -> str:
        worked = format_duration_hm(self._week_worked_seconds)
        target = f"{int(self._week_target_seconds / 3600)}h"
        return f"{worked} / {target}"

    @property
    def month_summary_formatted(self) -> str:
        worked = format_duration_hm(self._month_worked_seconds)
        target = f"{int(self._month_target_seconds / 3600)}h" if self._month_target_seconds > 0 else "160h"
        return f"{worked} / {target}"

    @property
    def has_error(self) -> bool:
        return self._has_error

    def _notify(self, key: str, **kwargs: Any) -> None:
        """Send a localized tray notification in the configured language."""
        if not self.on_notification:
            return
        lang = self.config.language
        try:
            self.on_notification(t(key, lang, **kwargs), t("app_short", lang))
        except Exception as exc:
            logger.error("Notification error: %s", exc)

    def is_paused(self) -> bool:
        """Pure check: is a pause window active right now?"""
        if self._pause_until_ts is None:
            return False
        return int(self._time_fn()) < self._pause_until_ts

    def _expire_pause(self) -> bool:
        """End an expired pause, closing only the pause session (P1-8)."""
        if self._pause_until_ts is None or int(self._time_fn()) < self._pause_until_ts:
            return False
        now_ts = int(self._time_fn())
        self._pause_until_ts = None
        open_break = self.db.get_open_session("break")
        if open_break and int(open_break.get("is_pause") or 0) == 1:
            self.db.end_session("break", now_ts)
        return True

    @property
    def remote_work_session_active(self) -> bool:
        return self._remote_work_session_active

    @property
    def launch_mode(self) -> str:
        return self._launch_mode

    @property
    def remote_session_collection_allowed(self) -> bool:
        return bool(self._remote_session_collection_allowed)

    @property
    def server_eligible(self) -> bool:
        return self._server_eligible

    @property
    def capture_allowed(self) -> bool:
        """Whether activity may be observed right now.

        A prohibited Remote Work session, disabled Server tracking, or missing
        fresh Server eligibility blocks collection in either launch mode.
        """
        if self._remote_work_session_active and not self._remote_session_collection_allowed:
            return False
        if not self._server_tracking_enabled:
            return False
        if not self._server_eligible:
            return False
        return True

    @_command
    def set_launch_mode(self, mode: str) -> None:
        """Record whether this process was started by Windows or by the user."""
        self._launch_mode = "autostart" if str(mode).lower() == "autostart" else "manual"

    @_command
    def set_server_eligible(self, eligible: bool) -> None:
        """Apply the evaluated Server eligibility to activity collection."""
        self._server_eligible = bool(eligible)

    @_command
    def set_remote_work_session_active(self, active: bool) -> None:
        """Apply only server-authoritative Remote Work lifecycle state."""
        self._remote_work_session_active = bool(active)
        if not active:
            self._remote_attendance_id = None
            self._remote_project_id = None
            self._remote_project_name = None
            self._remote_session_collection_allowed = True
        self._remote_activity_allowed = self._server_tracking_enabled and self._remote_session_collection_allowed

    @_command
    def set_server_tracking_enabled(self, enabled: bool) -> None:
        """Gate only evidence associated with the remote Tracker service."""
        self._server_tracking_enabled = bool(enabled)
        self._remote_activity_allowed = self._server_tracking_enabled and self._remote_session_collection_allowed

    @_command
    def set_server_app_tracking_enabled(self, enabled: bool) -> None:
        """Gate Server-requested foreground application-name tracking separately."""
        self._server_app_tracking_allowed = bool(enabled)

    def _effective_app_name(self) -> str:
        if (
            getattr(self.config, "enable_app_tracking", True)
            and self._server_app_tracking_allowed
        ):
            active_app, _win_title = self.get_current_active_window_info()
            return active_app
        return "Disabled"

    @_command
    def set_remote_work_snapshot(
        self,
        *,
        attendance_id: str | None,
        project_id: str | None,
        project_name: str | None,
        active: bool,
        tracker_allowed: bool = True,
    ) -> None:
        """Keep server session/project identity separate from local project IDs.

        ``tracker_allowed`` is the authoritative collection permission for the
        session. A prohibited session blocks local capture for its interval;
        the global Tracker setting only controls remote attribution/upload.
        """
        self._remote_work_session_active = bool(active and attendance_id)
        self._remote_attendance_id = str(attendance_id) if active and attendance_id else None
        self._remote_project_id = str(project_id) if active and project_id is not None else None
        self._remote_project_name = str(project_name) if active and project_name else None
        self._remote_session_collection_allowed = (
            bool(tracker_allowed) if self._remote_work_session_active else True
        )
        self._remote_activity_allowed = self._server_tracking_enabled and self._remote_session_collection_allowed

    def _remote_event_attribution(self) -> dict[str, str | None]:
        """Server attribution to attach to a new local event, if permitted."""
        if not self._remote_activity_allowed:
            return {
                "remote_attendance_id": None,
                "remote_project_id": None,
                "remote_project_name": None,
            }
        return {
            "remote_attendance_id": self._remote_attendance_id,
            "remote_project_id": self._remote_project_id,
            "remote_project_name": self._remote_project_name,
        }

    @_command
    def set_config(self, config: Config) -> None:
        """Apply a newly saved configuration on the owner thread."""
        self.config = config
        self._refresh_metrics(force=True)

    def is_meeting_active(self) -> bool:
        return self.db.get_open_session("meeting") is not None

    def is_break_active(self) -> bool:
        return self.db.get_open_session("break") is not None

    def is_overtime_active(self) -> bool:
        return self.db.get_open_session("overtime") is not None

    # ---------------------------------------------------------
    # Lifecycle
    # ---------------------------------------------------------
    def start(self) -> None:
        if self._running:
            return

        # 1. Clean up any orphan sessions left open from an unexpected shutdown/crash
        try:
            orphan_count = self.db.cleanup_orphan_sessions()
            if orphan_count > 0:
                logger.warning("Cleaned up %d orphan session(s) from previous unexpected shutdown.", orphan_count)
        except Exception as exc:
            logger.error("Failed to cleanup orphan sessions on startup: %s", exc)

        # 2. Enforce retention policy on startup (aggregate first, then purge)
        try:
            result = purge_old_data(self.db, self.config)
            if result["deleted"] or result["aggregated"]:
                logger.info(
                    "Retention cleanup: aggregated %d day(s), purged %d input event(s) before %s.",
                    result["aggregated"],
                    result["deleted"],
                    result["cutoff"],
                )
        except Exception as exc:
            logger.warning("Retention cleanup error on startup: %s", exc)

        # Initialise the tick baseline before the worker owns the state.
        self._init_tick_state()

        self._running = True
        # The bus worker is the single thread that ever mutates tracker state:
        # it drains commands and runs the periodic tick itself.
        self._bus.start(name="TrackerLoopThread")
        logger.info("ActivityTracker started.")

    def stop(self) -> None:
        self._running = False
        # The final state write is queued last, so it runs on the owner thread
        # after every pending command and before the worker exits.
        self._bus.stop(final_fn=self._finalize_stop)

    def _finalize_stop(self) -> None:
        """Close open sessions on the owner thread (P1-10)."""
        close_ts = int(self._time_fn())
        closed_count = self.db.close_all_open_sessions(close_ts, auto_end_ts=self._last_input_ts)
        logger.info("Tracker stopped. Closed %d open sessions.", closed_count)

    def _get_tick_interval(self) -> float:
        """Current polling interval, read live so Settings changes apply at once."""
        try:
            return float(self.config.tick_interval_seconds)
        except (TypeError, ValueError):
            return 5.0

    def _init_tick_state(self) -> None:
        """Seed the state machine's per-run baselines (old _loop() preamble)."""
        self._last_dw_time = self._get_last_input_tick()
        self._prev_tick_wall_clock = self._time_fn()
        now_dt = self._now_dt_fn()
        self._current_date = now_dt.date()

    # ---------------------------------------------------------
    # Actions & Controls
    # ---------------------------------------------------------
    @_command
    def toggle_pause(self, minutes: int = 30) -> bool:
        """Pause or unpause tracking."""
        now_ts = int(self._time_fn())
        if self.is_paused():
            self._pause_until_ts = None
            open_break = self.db.get_open_session("break")
            if open_break and int(open_break.get("is_pause") or 0) == 1:
                self.db.end_session("break", now_ts)
            self._notify("notif_pause_resumed")
            self._refresh_metrics(force=True)
            return False

        # A pause must not be layered over a real break session (P1-8).
        if self.is_break_active():
            self._notify("notif_pause_break_open")
            return False

        if minutes <= 0:
            self._pause_until_ts = now_ts + PAUSE_UNTIL_RESUMED_SECONDS  # Effectively until resumed
        else:
            self._pause_until_ts = now_ts + (minutes * 60)
        self.db.start_session(
            "break", "tray", now_ts,
            note="Personal Pause / إيقاف مؤقت",
            is_pause=True,
        )
        if minutes > 0:
            duration = t("pause_duration_minutes", self.config.language, minutes=minutes)
        else:
            duration = t("pause_duration_manual", self.config.language)
        self._notify("notif_pause_started", duration=duration)
        self._refresh_metrics(force=True)
        return True

    @_command
    def get_current_active_window_info(self) -> tuple[str, str]:
        """Return cached (app_name, window_title) based on foreground window handle (HWND).
        
        If HWND matches the previously queried window, returns cached results instantly,
        avoiding expensive Win32 Process queries and reducing CPU load by up to 80%
        during long work sessions.
        """
        if self._get_foreground_hwnd_fn is not None:
            try:
                hwnd = self._get_foreground_hwnd_fn()
            except Exception:
                hwnd = None
        elif _user32 is not None:
            try:
                hwnd = _user32.GetForegroundWindow()
            except Exception:
                hwnd = None
        else:
            hwnd = None

        if hwnd is not None and hwnd == self._last_hwnd and self._last_app_name != "Unknown":
            return self._last_app_name, self._last_window_title

        app_name = self._get_active_app_fn()
        title = self._get_window_title_fn(hwnd) if hwnd else ""
        self._last_hwnd = hwnd
        self._last_app_name = app_name
        self._last_window_title = title
        return app_name, title

    def reset_window_cache(self) -> None:
        """Reset cached active window handle, app name, and title."""
        self._last_hwnd = None
        self._last_app_name = "Unknown"
        self._last_window_title = ""

    # ---------------------------------------------------------
    # Main Polling Loop
    # ---------------------------------------------------------
    def _tick_safe(self) -> None:
        """Tick wrapper used by the bus worker; preserves the Error status."""
        try:
            self._tick()
            self._has_error = False
        except Exception as exc:
            logger.error("Exception in tracker tick: %s", exc, exc_info=True)
            self._has_error = True

    def _tick(self, now_time_wall: float | None = None, now_dt: datetime | None = None) -> None:
        if now_time_wall is None:
            now_time_wall = self._time_fn()
        now_ts = int(now_time_wall)
        if now_dt is None:
            now_dt = self._now_dt_fn()

        # 1. Sleep/Suspend Check (> 5 min)
        wall_elapsed = now_time_wall - self._prev_tick_wall_clock
        if wall_elapsed > SLEEP_WAKE_THRESHOLD_SECONDS:
            logger.warning("Clock jump / wake from sleep detected (%.1f s).", wall_elapsed)
            open_ot = self.db.get_open_session("overtime")
            if open_ot and open_ot.get("source") == "auto":
                self.db.end_session("overtime", self._last_input_ts)
            self._continuous_active_seconds = 0.0
            # Decisons 21.4: a wake must also restart the presence-check cycle so
            # no popup appears before the user has had a chance to return.
            self._active_check_cycle_start_ts = now_time_wall
            self._active_check_idle_mode = False
            self._active_check_popup_showing = False
            self._active_check_popup_started_ts = 0.0
            # Foreground window may have changed while asleep; invalidate the HWND cache.
            reset_active_app_cache()

        self._prev_tick_wall_clock = now_time_wall

        # 2. Day Change
        today = now_dt.date()
        if today != self._current_date:
            self._current_date = today
            self._active_check_cycle_start_ts = now_time_wall
            self._active_check_idle_mode = False
            self._active_check_popup_showing = False
            self._active_check_popup_started_ts = 0.0
            open_ot = self.db.get_open_session("overtime")
            if open_ot and open_ot.get("source") == "auto":
                self.db.end_session("overtime", self._last_input_ts)
            # Reset app cache at day boundary — a new day likely starts with a
            # different foreground window than the one cached from the previous day.
            reset_active_app_cache()

            # Item 1b: aggregate the finished day in the background so the
            # dashboard never reads an empty day for a day that had data.
            def _aggregate_after_midnight() -> None:
                try:
                    from time_tracker.core.retention import aggregate_missing_days

                    aggregate_missing_days(self.db, self.config, today=today)
                except Exception as exc:
                    logger.error("Post-midnight aggregation failed: %s", exc)

            threading.Thread(
                target=_aggregate_after_midnight,
                name="DayChangeAggregation",
                daemon=True,
            ).start()

        # 3. Input Polling. An unavailable idle timer is "unknown", never "idle
        # since boot" (P1-7), so the input branch is skipped for this tick.
        dw_time = self._get_last_input_tick()
        input_known = dw_time is not None
        if input_known:
            sys_ticks = self._get_system_tick_count()
            # Unsigned 32-bit modulo arithmetic handles wrap-around after ~49.7 days.
            idle_ms = (int(sys_ticks) - int(dw_time)) & 0xFFFFFFFF
            # In race conditions or clock sampling anomalies where dw_time is sampled
            # slightly ahead of sys_ticks, unsigned subtraction wraps to ~0xFFFFFFFF (~49.7 days).
            # Any difference greater than 0x7FFFFFFF (~24.8 days) indicates dw_time > sys_ticks.
            if idle_ms > 0x7FFFFFFF:
                idle_ms = 0
            self._idle_seconds = idle_ms / 1000.0
            is_new_input = (dw_time != self._last_dw_time)
            if is_new_input and not self.capture_allowed:
                # Consume input while the hidden watcher is ineligible so a
                # later activation cannot credit a stale pre-eligibility burst.
                self._last_dw_time = int(dw_time)
                is_new_input = False
        else:
            is_new_input = False

        # Check workstation lock state (Win + L)
        locked = self._is_workstation_locked()
        if locked:
            self._idle_seconds = max(self._idle_seconds, WORKSTATION_LOCK_IDLE_FLOOR_SECONDS)
            self._continuous_active_seconds = 0.0
            open_ot = self.db.get_open_session("overtime")
            if open_ot and open_ot.get("source") == "auto":
                self.db.end_session("overtime", self._last_input_ts)
            is_new_input = False

        # If not paused and workstation not locked, record input only through
        # the Server eligibility gate.
        if input_known and not self.is_paused() and not locked and self.capture_allowed:
            if is_new_input:
                self._last_dw_time = int(dw_time)
                event_ts = self._event_timestamp(now_ts)
                self._last_input_ts = event_ts
                active_app = self._effective_app_name()
                self.db.record_input_event(
                    event_ts,
                    app_name=active_app,
                    source="input",
                    **self._remote_event_attribution(),
                )
                if self._active_check_idle_mode:
                    self._active_check_idle_mode = False
                    self._active_check_cycle_start_ts = now_time_wall


            # Continuous activity accumulation for health reminder
            if self._idle_seconds < self.config.grace_period_seconds:
                self._continuous_active_seconds += self.config.tick_interval_seconds
            else:
                self._continuous_active_seconds = 0.0
        else:
            self._continuous_active_seconds = 0.0

        # 5b. Active Check (Cattr-style)
        self._evaluate_active_check(now_time_wall)

        # 6. Check local end-of-day and health reminders
        self._check_reminders(now_dt, now_ts)

        # 7. Check automated weekly backups
        self._check_weekly_automations(now_dt)

        # 7b. Local (offline) auto-update check, once per day
        self._check_for_update(now_dt)

        # 8. Record Heartbeat (every 60s) for crash recovery
        if (now_time_wall - self._last_heartbeat_ts) >= 60.0:
            self._last_heartbeat_ts = now_time_wall
            try:
                self.db.record_heartbeat(now_ts)
            except Exception as exc:
                logger.debug("Failed to record heartbeat: %s", exc)

        # 9. Refresh Metrics
        self._refresh_metrics()

    def _event_timestamp(self, now_ts: int) -> int:
        """Timestamp of the input itself, not of the tick (B14).

        ``now - idle`` recovers the real input moment; the result is kept
        strictly increasing so two events never collide on the timestamp
        primary key.
        """
        candidate = now_ts - max(0, int(self._idle_seconds))
        if self._last_event_ts and candidate <= self._last_event_ts:
            candidate = self._last_event_ts + 1
        if candidate > now_ts:
            candidate = now_ts
        self._last_event_ts = candidate
        return candidate

    @_command
    def record_active_confirmation(self, ts: int) -> None:
        """Record confirmed active presence as a synthetic event with source='confirm'.

        The confirmation event proves the user was present during the whole idle
        gap that preceded it.  ``calculator.presence_credit_intervals`` turns
        this record into a credited interval covering that gap (capped at the
        presence-check interval), so a confirmation credits the full period and
        not just the trailing grace.
        """
        if not self.capture_allowed:
            return
        active_app = self._effective_app_name()
        self.db.record_input_event(
            ts,
            app_name=active_app,
            source="confirm",
            **self._remote_event_attribution(),
        )
        self._last_input_ts = ts

    @_command
    def _apply_active_check_result(self, confirmed: bool) -> None:
        """Apply the presence-check outcome on the owner thread."""
        self._active_check_popup_showing = False
        self._active_check_popup_started_ts = 0.0
        if confirmed:
            logger.info("ActiveCheck: user confirmed presence — gap credited.")
            confirm_ts = int(self._time_fn())
            self.record_active_confirmation(confirm_ts)
            self._active_check_idle_mode = False
            self._active_check_cycle_start_ts = self._time_fn()
        else:
            logger.info("ActiveCheck: popup timed out with no response — entering idle mode.")
            self._active_check_idle_mode = True
        self._refresh_metrics(force=True)

    def _evaluate_active_check(self, now_time_wall: float) -> None:
        """Evaluate whether to prompt user with Cattr-style 'Are you active?' presence check."""
        if not self.capture_allowed:
            self._active_check_cycle_start_ts = now_time_wall
            return
        if not getattr(self.config, "active_check_enabled", True):
            self._active_check_cycle_start_ts = now_time_wall
            self._active_check_idle_mode = False
            return

        # BUG-02 watchdog: if a dialog neither raised nor called back (e.g. its
        # UI thread died mid-display), the flag would suppress every future
        # check. Resolve it as a timeout once the dialog window is long gone.
        if (
            self._active_check_popup_showing
            and self._active_check_popup_started_ts > 0
            and (now_time_wall - self._active_check_popup_started_ts)
            > ACTIVE_CHECK_TIMEOUT_SECONDS + 30
        ):
            logger.warning("ActiveCheck: stale popup detected; clearing via watchdog.")
            self._apply_active_check_result(False)

        # 1. Do NOT show during active Meeting
        if self.is_meeting_active():
            self._active_check_cycle_start_ts = now_time_wall
            return

        # 2. Do NOT show during Pause
        if self.is_paused():
            self._active_check_cycle_start_ts = now_time_wall
            return

        # 3. Do NOT show if workstation is locked
        if self._is_workstation_locked():
            self._active_check_cycle_start_ts = now_time_wall
            return

        # 4. Do NOT show if another dialog is open
        if is_dialog_showing():
            return

        # 5. Already showing active check popup
        if self._active_check_popup_showing:
            return

        # 6. In idle mode awaiting user return
        if self._active_check_idle_mode:
            return

        interval_min = max(1, min(60, getattr(self.config, "active_check_interval_min", 3)))
        interval_sec = interval_min * 60.0

        elapsed = now_time_wall - self._active_check_cycle_start_ts
        if elapsed < interval_sec:
            return

        # Interval has elapsed! Check idle time via GetLastInputInfo
        if self._idle_seconds < interval_sec:
            # Real input occurred within the interval: no popup, time counts as active as usual.
            logger.info(
                "ActiveCheck: interval (%.0fs) elapsed but user is active (idle=%.0fs) — resetting cycle.",
                interval_sec, self._idle_seconds,
            )
            self._active_check_cycle_start_ts = now_time_wall
            return

        # No input during the interval: show popup!
        logger.info(
            "ActiveCheck: idle=%.0fs >= interval=%.0fs — showing presence check popup.",
            self._idle_seconds, interval_sec,
        )
        self._active_check_popup_showing = True
        self._active_check_popup_started_ts = now_time_wall

        def on_confirmed() -> None:
            self._apply_active_check_result(True)

        def on_timeout() -> None:
            # No response: nothing is credited for the idle gap.
            self._apply_active_check_result(False)

        try:
            self._show_active_dialog_fn(
                on_confirmed=on_confirmed,
                on_timeout=on_timeout,
                timeout_seconds=ACTIVE_CHECK_TIMEOUT_SECONDS,
                lang=self.config.language,
            )
        except Exception as exc:
            logger.error("Failed to show active check dialog: %s", exc)
            try:
                on_timeout()
            except Exception as cb_exc:
                logger.error("Error in active check timeout callback: %s", cb_exc)
                self._active_check_popup_showing = False

    def _check_reminders(self, now_dt: datetime, now_ts: int) -> None:
        today = now_dt.date()
        now_time = now_dt.time()
        lang = self.config.language

        # 1. End of Day Notification at work_end (e.g. 17:30)
        if self.capture_allowed and self.config.enable_end_of_day_notification:
            is_work_day = (now_dt.strftime("%a") in self.config.work_days) and (now_dt.strftime("%Y-%m-%d") not in self.config.holidays)
            # Only inside a short window after the shift end (B18): starting the
            # app at 22:00 must not fire "Worked 0h 00m of 8h".
            shift_end = datetime.combine(today, self.config.work_end_time)
            if (
                is_work_day
                and shift_end <= now_dt <= shift_end + timedelta(minutes=30)
                and self._last_eod_notified_date != today
            ):
                self._last_eod_notified_date = today
                if self._today_metrics and self.on_notification:
                    target_h = int(self._today_metrics.target_hours)
                    msg = t(
                        "notif_eod_summary",
                        lang,
                        worked=self._today_metrics.worked_formatted,
                        target=target_h,
                    )
                    title = "BUSSMA_TTS — " + ("ملخص نهاية اليوم" if lang == "ar" else "End of Day Summary")
                    self.on_notification(msg, title)

        # Continuous 2-Hour Work Reminder (Health Stretch)
        if self.config.enable_stretch_reminder:
            stretch_threshold_sec = self.config.stretch_reminder_minutes * 60
            if self._continuous_active_seconds >= stretch_threshold_sec and (now_ts - self._last_stretch_reminder_ts > 1800):
                self._last_stretch_reminder_ts = now_ts
                if self.on_notification:
                    msg = t("notif_stretch", lang)
                    title = "BUSSMA_TTS — " + ("تنبيه الراحة" if lang == "ar" else "Health Alert")
                    self.on_notification(msg, title)

    def _check_for_update(self, now_dt: datetime) -> None:
        """Check the configured update source (GitHub or local/network) at most once per day."""
        source = (getattr(self.config, "update_source_path", "") or "").strip()
        if not source:
            from time_tracker.core.config import DEFAULT_CONFIG
            source = DEFAULT_CONFIG.get("update_source_path", "")
        if not source:
            return

        today_str = now_dt.date().isoformat()

        # 1. If user snoozed/declined the update today, do not nag again today
        try:
            if self.db.get_setting("last_update_declined_date") == today_str:
                return
        except Exception as exc:
            logger.debug("Could not read update decline marker: %s", exc)

        # 2. Check if already checked today
        try:
            if self.db.get_setting("last_update_check_date") == today_str:
                return
        except Exception as exc:
            logger.debug("Could not read update check marker: %s", exc)
            return

        # If local path is unreachable, leave unmarked to retry later
        if not (source.startswith("http://") or source.startswith("https://") or "github" in source):
            try:
                if not Path(source).exists():
                    logger.warning("Update source %s is not reachable; will retry later.", source)
                    return
            except OSError as exc:
                logger.warning("Update source %s could not be read (%s); will retry later.", source, exc)
                return

        def on_reject(reason: str) -> None:
            self._notify("update_rejected", reason=reason)

        try:
            info = check_for_update(source, APP_VERSION, on_reject=on_reject)
        except Exception as exc:
            logger.warning("Update check failed: %s", exc)
            return

        # Record successful check date
        try:
            self.db.set_setting("last_update_check_date", today_str)
        except Exception as exc:
            logger.debug("Could not store update check marker: %s", exc)

        if info and self.on_update_available:
            try:
                self.on_update_available(info)
            except Exception as exc:
                logger.error("Error in on_update_available callback: %s", exc)

    def _check_weekly_automations(self, now_dt: datetime) -> None:
        """Run the retained automated weekly backup and retention jobs."""
        today = now_dt.date()
        # Run on Thursday or Friday afternoon (or last workday of the week)
        day_name = now_dt.strftime("%a")
        if day_name in ("Thu", "Fri") and now_dt.hour >= 17:
            # Weekly Backup
            if self.config.enable_auto_weekly_backup:
                last_bk_key = f"last_backup_week_{today.isocalendar().year}_W{today.isocalendar().week:02d}"
                if not self.db.get_setting(last_bk_key):
                    try:
                        self.db.backup_database(keep=self.config.backup_keep_count)
                        self.db.set_setting(last_bk_key, today.isoformat())
                    except Exception as exc:
                        logger.error("Auto backup failed: %s", exc)

            # Weekly Retention (aggregate into daily_summary, then purge)
            if getattr(self.config, "enable_retention_cleanup", True):
                last_ret_key = f"last_retention_week_{today.isocalendar().year}_W{today.isocalendar().week:02d}"
                if not self.db.get_setting(last_ret_key):
                    try:
                        result = purge_old_data(self.db, self.config, today)
                        if result["deleted"] or result["aggregated"]:
                            logger.info(
                                "Weekly retention: aggregated %d day(s), purged %d event(s).",
                                result["aggregated"], result["deleted"],
                            )
                        self.db.set_setting(last_ret_key, today.isoformat())
                    except Exception as exc:
                        logger.error("Weekly retention cleanup failed: %s", exc)

    def _range_totals(self, start_d: date, end_d: date, today: date) -> tuple[int, int]:
        """Return ``(worked_seconds, work_days)`` for [start_d, end_d].

        Raw events are used where available; days already purged by the retention
        policy are read from ``daily_summary`` so historical totals stay intact.
        """
        start_ts = get_day_boundaries(start_d)[0]
        end_ts = get_day_boundaries(end_d)[1]

        records = self.db.get_input_events_with_details(start_ts, end_ts)
        credits = presence_credit_intervals(records, active_check_interval_seconds(self.config))
        sessions = self.db.get_sessions_between(start_ts, end_ts)
        summaries = {s["date"]: s for s in self.db.get_daily_summaries(start_d, end_d)}

        # PERF-05 / QUAL-03: shared bucket-by-day primitive.
        records_by_day = bucket_records_by_day(records)

        worked = 0
        work_days_count = 0
        cur = start_d
        while cur <= end_d:
            key = cur.isoformat()
            if key in summaries:
                metrics = metrics_from_summary(self.config, cur, summaries[key])
            else:
                d_st, d_et = get_day_boundaries(cur)
                day_records = records_by_day.get(cur, [])
                d_ev = [rec[0] for rec in day_records]
                d_sess = [
                    s for s in sessions
                    if int(s["start_ts"]) < d_et
                    and (s.get("end_ts") is None or int(s["end_ts"]) >= d_st)
                ]
                metrics = calculate_day_metrics(
                    target_date=cur,
                    events=d_ev,
                    sessions=d_sess,
                    work_start=self.config.work_start_time,
                    work_end=self.config.work_end_time,
                    work_days=self.config.work_days,
                    holidays=self.config.holidays,
                    daily_target_hours=self.config.daily_target_hours,
                    grace_seconds=self.config.grace_period_seconds,
                    is_live=(cur == today),
                    confirm_credits=credits,
                )

            worked += metrics.worked_seconds
            if metrics.is_work_day:
                work_days_count += 1
            cur += timedelta(days=1)

        return worked, work_days_count

    @_command
    def _refresh_metrics(self, force: bool = False) -> None:
        """Refresh cached metrics on the bus owner thread (P1-3 caching)."""
        """Refresh cached metrics without recomputing everything on every tick.

        Day totals are refreshed at most every 30 s and week/month ranges at most
        once a minute; explicit mutations (server state, confirmations) and
        UI actions pass ``force=True`` (P1-3).
        """
        self._expire_pause()
        now_wall = float(self._time_fn())
        today = self._now_dt_fn().date()
        changed = False

        if force or self._today_metrics is None or (now_wall - self._metrics_ts) >= self.DAY_METRICS_MAX_AGE:
            # App usage and today's metrics include confirmed-presence credits so
            # the whole idle gap the user confirmed counts as active.
            self._today_app_usage = get_day_app_usage(self.db, self.config, today, is_live=True)
            self._today_metrics = get_day_metrics(
                self.db,
                self.config,
                today,
                is_live=True,
                now_ts=int(now_wall),
            )
            self._metrics_ts = now_wall
            changed = True

        if force or self._period_totals_ts <= 0 or (now_wall - self._period_totals_ts) >= self.PERIOD_TOTALS_MAX_AGE:
            # Weekly aggregation (current week starting Monday)
            start_week = today - timedelta(days=today.weekday())
            self._week_worked_seconds, _ = self._range_totals(start_week, today, today)

            # Monthly aggregation
            start_month = today.replace(day=1)
            month_worked, work_days_count = self._range_totals(start_month, today, today)
            self._month_worked_seconds = month_worked
            self._month_target_seconds = int(work_days_count * self.config.daily_target_hours * 3600)
            self._period_totals_ts = now_wall
            changed = True

        # Status Priority
        if self._has_error:
            status = "Error"
        elif self.is_paused():
            status = "Paused"
        elif self.is_meeting_active():
            status = "In Meeting"
        elif self.is_break_active():
            status = "In Break"
        elif self.is_overtime_active():
            status = "Overtime"
        elif self._active_check_idle_mode:
            status = "Idle"
        elif self._idle_seconds < self.config.grace_period_seconds:
            status = "Active"
        else:
            status = "Idle"
        if status != self._current_status:
            self._current_status = status
            changed = True

        if changed and self.on_state_change:
            try:
                self.on_state_change()
            except Exception as exc:
                logger.error("Error in on_state_change: %s", exc)
