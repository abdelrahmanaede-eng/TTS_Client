"""Core Tracker engine for TimeTracker.

Monitors user activity using Windows GetLastInputInfo, enforces server eligibility,
handles local pause mode, and provides health reminders and local dashboard metrics.
"""

from __future__ import annotations

import ctypes
import functools
import logging
import os
import sys
import threading
import time
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from time_tracker.core.calculator import (
    AppUsageItem,
    DayMetrics,
    format_duration_hm,
)
from time_tracker.core.command_bus import CommandBus
from time_tracker.core.config import APP_VERSION, Config
from time_tracker.core.database import Database
from time_tracker.core.meeting_detect import (
    MeetingDetector,
    MeetingSignal,
    MeetingTransition,
    active_microphone_apps,
    context_label,
    detect_background_meeting_state,
    detect_meeting,
    enumerate_open_windows,
)
from time_tracker.ui.dialogs import (
    is_dialog_showing,
    show_active_check_dialog_async,
)
from time_tracker.localization.i18n import t
from time_tracker.core.retention import (
    get_day_app_usage,
    get_day_metrics,
    purge_old_data,
)
from time_tracker.system.updater import UpdateInfo, check_for_update

logger = logging.getLogger(__name__)

# Named constants (QUAL-06) instead of inline magic numbers.
PAUSE_UNTIL_RESUMED_SECONDS = 86400 * 30  # ~30 days, effectively "until resumed"
SLEEP_WAKE_THRESHOLD_SECONDS = 300.0
#: A backward clock step larger than this is logged (G-12).
CLOCK_BACK_LOG_SECONDS = 2.0
WORKSTATION_LOCK_IDLE_FLOOR_SECONDS = 1800.0
ACTIVE_CHECK_TIMEOUT_SECONDS = 60
#: A meeting detected again within this many seconds of an auto meeting session
#: the previous run closed (restart/update) continues that same session instead
#: of starting a second one. Bounded so a call rejoined much later is its own
#: meeting, and the orphan row is still closed at its heartbeat when the call
#: is gone on the next start.
MEETING_RESTART_RESUME_GRACE_SECONDS = 300

# Clock-in state derived from the authoritative Server attendance record.
CLOCK_STATE_NOT_STARTED = "not_started"
CLOCK_STATE_IN = "in"
CLOCK_STATE_OUT = "out"

#: Settings key holding the calendar day whose attendance the Server already
#: confirmed (ISO date). ``_session_today`` is the gate on the tray total and
#: used to live in memory only, so an update — which quits and relaunches the
#: app — dropped the day's total to 0h 00m until the Server answered again.
#: The marker is only trusted for the same day, and it is written from the
#: Server's own answer, never inferred locally.
SESSION_DAY_SETTING = "session_today_day"

#: Presence-check cadence bounds. ``0`` in the Server payload means "not
#: configured" and falls back to ``DEFAULT_PRESENCE_CEILING_MINUTES``; the
#: Desktop may pick anything from 1 minute up to the Server's value.
MIN_PRESENCE_CHECK_MINUTES = 1
MAX_PRESENCE_CHECK_MINUTES = 60
DEFAULT_PRESENCE_CEILING_MINUTES = 3


def _clamp_minutes(value: Any, *, allow_zero: bool = False) -> int:
    """Clamp a configured interval to the accepted minute range.

    Never raises: a hand-edited ``config.json`` must not stop the tracker from
    running, it only loses the value. ``allow_zero`` keeps ``0`` (a meaningful
    "off / follow the organization") instead of forcing it up to 1.
    """
    try:
        minutes = int(value)
    except (TypeError, ValueError):
        return 0 if allow_zero else MIN_PRESENCE_CHECK_MINUTES
    if minutes <= 0:
        return 0 if allow_zero else MIN_PRESENCE_CHECK_MINUTES
    return min(MAX_PRESENCE_CHECK_MINUTES, minutes)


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

        _user32.SendMessageTimeoutW.argtypes = [
            wintypes.HWND,
            wintypes.UINT,
            wintypes.WPARAM,
            wintypes.LPARAM,
            wintypes.UINT,
            wintypes.UINT,
            ctypes.POINTER(ctypes.c_ssize_t),
        ]
        _user32.SendMessageTimeoutW.restype = ctypes.c_ssize_t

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

# Window text is requested with SendMessageTimeoutW instead of GetWindowTextW:
# GetWindowTextW sends WM_GETTEXT and waits for the target window's thread, so a
# hung application — or one of our own UI windows whose thread is waiting for the
# caller — would block the command bus forever and freeze the whole app.
WM_GETTEXT = 0x000D
SMTO_BLOCK = 0x0001
SMTO_ABORTIFHUNG = 0x0002
WINDOW_TITLE_MAX_CHARS = 512
WINDOW_TITLE_TIMEOUT_MS = 100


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


def is_own_process_window(hwnd: int | None) -> bool:
    """True when ``hwnd`` belongs to this very process.

    Sending a message to one of our own windows would wait for a UI thread that
    may be waiting for the caller — a guaranteed self-deadlock. Our own windows
    are never the "what is the user working in" answer anyway.
    """
    if _user32 is None or not hwnd:
        return False
    try:
        pid = ctypes.c_ulong(0)
        _user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        return bool(pid.value) and pid.value == os.getpid()
    except Exception:
        return False


def get_active_window_title(hwnd: int | None = None) -> str:
    """Return the title text of the foreground window (or given HWND).

    Never blocks: the text is pulled with ``SendMessageTimeoutW`` under a short
    budget, and windows of this process are skipped outright. A hung window must
    cost at most ``WINDOW_TITLE_TIMEOUT_MS`` — never the whole command bus.
    """
    if _user32 is None:
        return ""
    try:
        target_hwnd = hwnd or _user32.GetForegroundWindow()
        if not target_hwnd:
            return ""
        if is_own_process_window(target_hwnd):
            return ""
        buf = ctypes.create_unicode_buffer(WINDOW_TITLE_MAX_CHARS)
        result = ctypes.c_ssize_t(0)
        _user32.SendMessageTimeoutW(
            target_hwnd,
            WM_GETTEXT,
            WINDOW_TITLE_MAX_CHARS,
            ctypes.cast(buf, ctypes.c_void_p).value or 0,
            SMTO_ABORTIFHUNG | SMTO_BLOCK,
            WINDOW_TITLE_TIMEOUT_MS,
            ctypes.byref(result),
        )
        return buf.value or ""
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
                logger.debug("Ignored exception on a best-effort path", exc_info=True)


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
        enumerate_windows_fn: Callable[[], list[tuple[str, str]]] | None = None,
        active_mic_apps_fn: Callable[[], set[str]] | None = None,
        get_browser_tabs_fn: Callable[[], Mapping[str, Sequence[str]] | None] | None = None,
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
        self._enumerate_windows_fn = enumerate_windows_fn or enumerate_open_windows
        self._active_mic_apps_fn = active_mic_apps_fn or active_microphone_apps
        # Lazy reader of open browser tab names (Windows UI Automation). None
        # means "use the real reader inside detect_background_meeting"; it is
        # only ever called while a browser meeting is active and its title is
        # not visible (audit F3).
        self._get_browser_tabs_fn = get_browser_tabs_fn

        # Smart meeting detection (local only). The state machine is pure; the
        # tracker owns the session it creates and closes.
        self._meeting_detector = MeetingDetector(
            min_seconds=getattr(config, "meeting_min_seconds", 60),
            grace_seconds=getattr(config, "meeting_end_grace_seconds", 120),
        )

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
        #: Last effective cadence written to the log, so a change (Server
        #: settings push or a saved override) is announced exactly once.
        self._logged_presence_minutes: int | None = None

        # Day state (from the tracker's own clock, not the process wall clock).
        self._current_date: date = self._now_dt_fn().date()

        # Clock-in state. Only a fresh Server attendance record sets these; a
        # local launch, a Server shift or an overtime window never implies that
        # the employee started a tracked work session.
        self._clocked_in: bool = False
        self._session_today: bool = False
        # An update restarts the app; a day the Server already confirmed keeps
        # its total instead of showing 0h 00m until the next Server reply.
        self._restore_session_today()
        # Server-owned worked total for the current day. It is the floor of the
        # tray total, so a machine that lost its local SQLite history (repair,
        # reinstall, profile reset) still shows the day the Server already
        # recorded instead of 0.
        self._server_today_worked_seconds: int | None = None
        self._server_today_worked_date: date | None = None
        #: The Server's busiest app for today, as ``(label, seconds)``. Kept
        #: beside the Server total so the two lines of the tray summary always
        #: describe the same day: a total that knows about the morning next to
        #: a "Top App" that only knows what this PC captured reads as a bug.
        self._server_today_top_app: tuple[str, int] | None = None
        self._server_today_top_app_date: date | None = None

        # Local pause and reminders
        self._pause_until_ts: int | None = None
        self._workstation_locked: bool = False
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
        self._server_tracking_enabled: bool = True
        self._server_app_tracking_allowed: bool = True
        self._server_idle_threshold_seconds: int | None = None
        # Server-owned presence-check cadence (``presenceCheckMinutes``). ``None``
        # means no Server snapshot yet, so the local config value is used; ``0``
        # is a deliberate Server instruction to stop prompting.
        self._server_presence_check_minutes: int | None = None

        # Metrics cache (P1-3): the captured day is recomputed at most every
        # 30 s, unless a mutation (clock-in/out, confirmation) forces it.
        self._metrics_ts: float = 0.0
        self._last_event_ts: int = 0
        self.DAY_METRICS_MAX_AGE = 30.0

        # Metrics cache
        self._current_status: str = "Active"
        self._today_metrics: DayMetrics | None = None
        self._today_app_usage: list[AppUsageItem] = []
        self._has_error: bool = False

        # Callbacks
        self.on_state_change: Callable[[], None] | None = None
        self.on_notification: Callable[[str, str], None] | None = None
        self.on_update_available: Callable[[UpdateInfo], None] | None = None
        self.on_meeting_started: Callable[[MeetingSignal, int], None] | None = None
        self.on_meeting_ended: Callable[[MeetingSignal | None, int], None] | None = None
        self.keep_meeting_watch_when_clocked_out: bool = False

    # ---------------------------------------------------------
    # Properties & Status
    # ---------------------------------------------------------
    @property
    def current_status(self) -> str:
        return self._current_status

    @property
    def current_date(self) -> date:
        """The tracker's current local day (its own clock, not the process clock)."""
        return self._current_date

    @property
    def today_metrics(self) -> DayMetrics | None:
        return self._today_metrics

    @property
    def today_app_usage(self) -> list[AppUsageItem]:
        return self._today_app_usage

    @property
    def top_app_formatted(self) -> str:
        """The day's busiest app, from the same source as the day's total.

        ``Today: 1h 51m`` next to ``Top App: Code.exe (0h 04m)`` is not two
        numbers about one day — the total came from the Server (which knows the
        morning session) and the app from this PC's database (which only knows
        what it captured).

        The Server's app is preferred whenever it is known for today, even while
        the live local total is ahead of the Server's figure. Tying the two
        together made the line flip between two apps every refresh: the local
        total overtakes the Server's during active work, then the Server's
        recomputation overtakes it again. A label that covers the whole day is
        worth more than one that matches the last few minutes.
        """
        server_top = self._server_today_top_app
        if server_top is not None and self._server_today_top_app_date == self._now_dt_fn().date():
            label, seconds = server_top
            return f"{label} ({format_duration_hm(seconds)})"
        if self._today_app_usage:
            top = self._today_app_usage[0]
            return f"{top.label} ({top.formatted})"
        return "None"

    def _server_total_leads(self) -> bool:
        """True when the tray total being shown is the Server's, not the local one."""
        metrics = self._today_metrics
        local_seconds = metrics.worked_seconds if metrics else 0
        server_seconds = self._server_today_worked_seconds
        return server_seconds is not None and server_seconds > local_seconds

    @property
    def current_app_label(self) -> str:
        """Live ``chrome.exe · YouTube`` label of the foreground window.

        Runs as a command on the bus owner thread, so only call it from there
        (or from a worker thread). The UI must use :attr:`cached_app_label`
        instead: a menu rebuild may never wait on the bus.
        """
        app_name, context = self._foreground_snapshot()
        return f"{app_name} · {context}" if context else app_name

    @property
    def cached_app_label(self) -> str:
        """``chrome.exe · YouTube`` from the last tick — never touches the bus.

        The tray rebuilds its menu on the Tk UI thread (and on the tray thread
        that owns the popup), so it must never block on the single-writer bus:
        one slow Win32 call on the owner thread would freeze the whole UI. The
        tick already snapshots the foreground window whenever input arrives, so
        this is at most one tick old and honours the same privacy switches as
        recording.
        """
        if (
            not getattr(self.config, "enable_app_tracking", True)
            or not self._server_app_tracking_allowed
        ):
            return "Disabled"
        return self._label_for(
            self._last_app_name or "Unknown", self._last_window_title
        )

    @property
    def clocked_in(self) -> bool:
        """True only while a fresh Server attendance session is active."""
        return self._clocked_in

    @property
    def session_today(self) -> bool:
        """True once the Server confirmed an attendance session today."""
        return self._session_today

    @property
    def clock_state(self) -> str:
        """Clock-in state: not started, clocked in, or clocked out."""
        if not self._session_today:
            return CLOCK_STATE_NOT_STARTED
        return CLOCK_STATE_IN if self._clocked_in else CLOCK_STATE_OUT

    @property
    def today_total_seconds(self) -> int:
        """Today's tray total, gated by the authoritative clock-in state.

        Without a Server-confirmed attendance session there is no work session
        to accumulate, so the total stays 0 even when Server shift eligibility
        allowed activity capture. After clock-out the captured day keeps its
        finalized total.

        The Server's own worked total for the day is used as a floor: the local
        database only knows what this installation captured, so a fresh install
        (or a repaired profile) would otherwise show 0 for a day the Server
        already has. The local value still wins when it is ahead, because the
        live total runs ahead of the Server's periodic recomputation.
        """
        if not self._session_today:
            return 0
        metrics = self._today_metrics
        local_seconds = metrics.worked_seconds if metrics else 0
        if self._server_total_leads():
            return int(self._server_today_worked_seconds or 0)
        return local_seconds

    @property
    def server_today_worked_seconds(self) -> int | None:
        """Server-reported worked seconds for today, or ``None`` when unknown."""
        return self._server_today_worked_seconds

    @property
    def today_worked_formatted(self) -> str:
        return format_duration_hm(self.today_total_seconds)

    @property
    def has_error(self) -> bool:
        return self._has_error

    @property
    def idle_seconds(self) -> float:
        """Seconds since the last keyboard/mouse input, as last polled.

        Read-only for the away clock-out guard: the tracker owns the Win32
        sampling, and the tray must not sample it a second time.
        """
        return float(self._idle_seconds)

    @property
    def workstation_locked(self) -> bool:
        """True while the workstation is locked (Win+L, UAC, switch user)."""
        return bool(self._workstation_locked)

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

    def _clear_pause(self) -> None:
        """Drop any pause state, closing only its pause session (P1-8).

        Also closes a pause-flagged break recovered from the database after a
        restart, where the in-memory pause timer has not been restored. Real
        breaks are never touched.
        """
        now_ts = int(self._time_fn())
        self._pause_until_ts = None
        open_break = self.db.get_open_session("break")
        if open_break and int(open_break.get("is_pause") or 0) == 1:
            self.db.end_session("break", now_ts)

    def _expire_pause(self) -> bool:
        """End an expired pause, closing only the pause session (P1-8)."""
        if self._pause_until_ts is None or int(self._time_fn()) < self._pause_until_ts:
            return False
        self._clear_pause()
        return True

    @property
    def can_pause_tracking(self) -> bool:
        """Pause is available only inside a clocked-in, recording session."""
        return bool(
            self._clocked_in
            and self.capture_allowed
            and not self.is_paused()
            and not self.is_break_active()
            and not self._workstation_locked
        )

    @property
    def can_resume_tracking(self) -> bool:
        """Resume is valid only while the attendance session is still active."""
        return bool(self._clocked_in and self.is_paused())

    @property
    def remote_work_session_active(self) -> bool:
        return self._remote_work_session_active

    @property
    def launch_mode(self) -> str:
        return self._launch_mode

    @property
    def remote_session_collection_allowed(self) -> bool:
        """Legacy name kept for callers/tests; always ``True`` under decision 1a."""
        return True

    @property
    def server_eligible(self) -> bool:
        return self._server_eligible

    @property
    def capture_allowed(self) -> bool:
        """Whether activity may be observed right now.

        The Desktop is a remote-only tracker: it records only while an open
        *mobile remote* session exists. That session is the only thing the
        tracker hub sends (``Hello.session`` / ``SessionChanged``), so
        ``_server_eligible`` — computed by the tray from the hub snapshot —
        already carries the rule.

        ``clocked_in`` is deliberately **not** part of this gate. It mirrors
        ``GET api/Attendance/state`` for the UI, and that endpoint answers
        ``CLOCKED_IN`` for on-site and mission sessions too, and can be
        unreachable while a remote session stays open for days. The session is
        the authority for recording; ``clocked_in`` only drives the tray,
        pause and the presence check.

        Collection also requires the Server tracking policy. The old
        ``trackerAllowed`` collection gate is permanently open under decision
        1a (2026-12-12): every remote session the Server opens is recorded, so
        there is no per-session flag left to check here.
        """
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

    def _reset_presence_cycle(self, now: float | None = None) -> None:
        """Restart the presence-check timer for a new tracking session."""
        self._active_check_cycle_start_ts = self._time_fn() if now is None else now
        self._active_check_idle_mode = False
        self._active_check_popup_showing = False
        self._active_check_popup_started_ts = 0.0

    @_command
    def set_clocked_in(self, clocked_in: bool) -> None:
        """Apply the authoritative Server clock-in state.

        This is the only input that authorizes the active-presence popup. A
        fresh Server shift or overtime window authorizes capture but never a
        tracked work session, so it must not ask "are you still active?".
        """
        clocked_in = bool(clocked_in)
        changed = clocked_in != self._clocked_in
        self._clocked_in = clocked_in
        if clocked_in and not self._session_today:
            self._session_today = True
            self._persist_session_today(True)
            changed = True
        if not clocked_in:
            # Clock-out invalidates any pause/resume state with the session.
            self._clear_pause()
        if changed:
            # A session boundary must never inherit elapsed presence time from
            # outside the session (clock-in) or fire a late popup (clock-out).
            self._reset_presence_cycle()
            self._refresh_metrics(force=True)

    @_command
    def set_session_today(self, session_today: bool) -> None:
        """Track whether the Server confirmed attendance for the current day.

        Kept separately from ``clocked_in`` so the finalized tray total stays
        visible after clock-out while a never-clocked-in day shows 0.
        """
        session_today = bool(session_today)
        if session_today == self._session_today:
            return
        self._session_today = session_today
        self._persist_session_today(session_today)
        if not session_today:
            self._clocked_in = False
            self._clear_pause()
            self._reset_presence_cycle()
        self._refresh_metrics(force=True)

    def _persist_session_today(self, confirmed: bool) -> None:
        """Store (or clear) the day whose attendance the Server confirmed.

        Best effort: a read-only or busy database must never stop the tracker,
        the marker only decides whether the total survives the next restart.
        """
        try:
            self.db.set_setting(
                SESSION_DAY_SETTING,
                self._current_date.isoformat() if confirmed else "",
            )
        except Exception as exc:
            logger.debug("Could not store the confirmed session day: %s", exc)

    def _restore_session_today(self) -> None:
        """Re-arm today's confirmed attendance after a restart.

        Only a marker written for *today* is trusted, so a new day, a cleared
        marker or a clock-out (which clears it) still shows 0 for a day the
        employee never clocked in to.
        """
        try:
            stored = self.db.get_setting(SESSION_DAY_SETTING) or ""
        except Exception as exc:
            logger.debug("Could not read the confirmed session day: %s", exc)
            return
        if stored and stored == self._current_date.isoformat():
            self._session_today = True
            logger.info("Restored today's confirmed attendance (%s) after a restart.", stored)

    @_command
    def set_server_today_worked_seconds(self, seconds: int | None, day: date | None = None) -> None:
        """Apply the Server's worked total for ``day`` (``None`` clears it).

        The tray total is a display of the day's work, and the Server owns the
        day. A local database only holds what this installation captured, so
        after a reinstall the Server's total is the only source that still knows
        about the morning session. ``day`` defaults to the tracker's own current
        date; a value for any other day is ignored rather than carried over.
        """
        today = self._now_dt_fn().date()
        target = day or today
        value: int | None = None
        if seconds is not None and target == today:
            try:
                value = max(0, int(seconds))
            except (TypeError, ValueError):
                value = None
        stored_date = today if value is not None else None
        if value == self._server_today_worked_seconds and stored_date == self._server_today_worked_date:
            return
        self._server_today_worked_seconds = value
        self._server_today_worked_date = stored_date
        if self.on_state_change:
            try:
                self.on_state_change()
            except Exception as exc:
                logger.error("Error in on_state_change: %s", exc)

    @_command
    def set_server_today_top_app(
        self, top_app: tuple[str, int] | None, day: date | None = None
    ) -> None:
        """Apply the Server's busiest app for ``day`` (``None`` clears it).

        ``top_app`` is ``(label, seconds)``, where ``label`` already carries the
        tab context (``chrome.exe · YouTube``). Kept in step with
        :meth:`set_server_today_worked_seconds`: a day total that knows about the
        morning must not sit next to an app list that does not.
        """
        today = self._now_dt_fn().date()
        target = day or today
        value: tuple[str, int] | None = None
        if top_app is not None and target == today:
            try:
                label = str(top_app[0]).strip()
                seconds = max(0, int(top_app[1]))
            except (TypeError, ValueError, IndexError):
                label, seconds = "", 0
            if label:
                value = (label, seconds)
        stored_date = today if value is not None else None
        if value == self._server_today_top_app and stored_date == self._server_today_top_app_date:
            return
        self._server_today_top_app = value
        self._server_today_top_app_date = stored_date
        if self.on_state_change:
            try:
                self.on_state_change()
            except Exception as exc:
                logger.error("Error in on_state_change: %s", exc)

    @_command
    def set_remote_work_session_active(self, active: bool) -> None:
        """Apply only server-authoritative Remote Work lifecycle state."""
        self._remote_work_session_active = bool(active)
        if not active:
            self._remote_attendance_id = None
            self._remote_project_id = None
            self._remote_project_name = None
        self._remote_activity_allowed = self._server_tracking_enabled

    @_command
    def set_server_tracking_enabled(self, enabled: bool) -> None:
        """Gate only evidence associated with the remote Tracker service."""
        self._server_tracking_enabled = bool(enabled)
        self._remote_activity_allowed = self._server_tracking_enabled

    @_command
    def set_server_app_tracking_enabled(self, enabled: bool) -> None:
        """Gate Server-requested foreground application-name tracking separately."""
        self._server_app_tracking_allowed = bool(enabled)

    @_command
    def set_server_idle_threshold_seconds(self, seconds: int | None) -> None:
        """Apply the Server-configured idle threshold when positive; None falls back to local config."""
        if seconds is not None and int(seconds) > 0:
            self._server_idle_threshold_seconds = int(seconds)
        else:
            self._server_idle_threshold_seconds = None

    @property
    def idle_threshold_seconds(self) -> int:
        """Effective idle threshold in seconds (Server setting takes precedence over local config)."""
        if self._server_idle_threshold_seconds is not None and self._server_idle_threshold_seconds > 0:
            return self._server_idle_threshold_seconds
        return int(self.config.grace_period_seconds)

    @_command
    def set_server_presence_check_minutes(self, minutes: int | None) -> None:
        """Apply the Server-configured presence-check ceiling.

        ``None`` means no Server snapshot yet (the offline fallback applies).
        ``0`` is the Server's "not configured" answer, not "off": it falls back
        to ``DEFAULT_PRESENCE_CEILING_MINUTES`` so the employee still gets the
        prompt. Turning the prompt off is the local ``active_check_enabled``
        switch, never a Server zero.
        """
        if minutes is None:
            self._server_presence_check_minutes = None
            return
        try:
            value = int(minutes)
        except (TypeError, ValueError):
            self._server_presence_check_minutes = None
            return
        self._server_presence_check_minutes = max(0, min(MAX_PRESENCE_CHECK_MINUTES, value))

    @property
    def presence_check_ceiling_minutes(self) -> int:
        """Largest interval the Desktop may use: the Server's value, or 3.

        The ceiling is what the Server credits per confirmation, so it is also
        the most the prompt may wait — and the most the employee may choose.
        A Server ``0`` (not configured) or a missing snapshot uses the default,
        never "unlimited": an interval of hours would let one confirmation
        credit a whole day.
        """
        server = self._server_presence_check_minutes
        if server is None or server <= 0:
            return DEFAULT_PRESENCE_CEILING_MINUTES
        return max(MIN_PRESENCE_CHECK_MINUTES, min(MAX_PRESENCE_CHECK_MINUTES, server))

    @property
    def presence_check_minutes(self) -> int:
        """Effective presence-check interval in minutes (always 1..ceiling).

        The interval is the employee's choice clamped to
        ``presence_check_ceiling_minutes``:

        * ``presenceCheckMinutes`` from the Server is the ceiling (and the
          credit cap per confirmation), so the Desktop can never ask *later*
          than it — the time between the last confirmation and the Server cap
          would be silently discarded.
        * ``presence_check_override_min`` is the Desktop's choice: anything
          from 1 minute up to the ceiling. ``0`` means "follow the Server".
        * ``active_check_interval_min`` is the offline fallback used before the
          first Server snapshot arrives.
        """
        ceiling = self.presence_check_ceiling_minutes
        if self._server_presence_check_minutes is None:
            # No snapshot yet: the local fallback, still bounded by 1..60.
            return _clamp_minutes(getattr(self.config, "active_check_interval_min", 3)) or ceiling
        override = _clamp_minutes(
            getattr(self.config, "presence_check_override_min", 0), allow_zero=True
        )
        if override <= 0:
            return ceiling
        return max(MIN_PRESENCE_CHECK_MINUTES, min(ceiling, override))

    def _log_presence_cadence(self) -> None:
        """Log the effective cadence once per change (Server value + choice).

        The prompt interval is the product of two sources, so a single line
        that names both is what makes "why did it wait three minutes?" answerable
        from the log instead of guesswork.
        """
        effective = self.presence_check_minutes
        if effective == self._logged_presence_minutes:
            return
        self._logged_presence_minutes = effective
        override = getattr(self.config, "presence_check_override_min", 0)
        server = self._server_presence_check_minutes
        logger.info(
            "Presence check: every %s min (organization=%s, ceiling=%s, desktop choice=%s, offline fallback=%s).",
            effective,
            server if server is not None else "n/a",
            self.presence_check_ceiling_minutes,
            override if override else "follow",
            getattr(self.config, "active_check_interval_min", 3),
        )

    @property
    def server_presence_check_minutes(self) -> int | None:
        """Raw Server value, or ``None`` when no snapshot has arrived yet."""
        return self._server_presence_check_minutes

    def _foreground_snapshot(self) -> tuple[str, str]:
        """Return ``(app_name, context_label)`` for the foreground window.

        Both privacy switches are honoured here, so every caller (recording,
        meeting detection, the tray label) agrees on what may be read:

        * ``enable_app_tracking`` off, or the Server withholding app tracking →
          ``("Disabled", "")`` and nothing else is queried;
        * ``enable_window_context`` off → the executable name only.
        """
        if (
            not getattr(self.config, "enable_app_tracking", True)
            or not self._server_app_tracking_allowed
        ):
            return "Disabled", ""
        app_name, window_title = self.get_current_active_window_info()
        if not getattr(self.config, "enable_window_context", True):
            return app_name, ""
        try:
            return app_name, context_label(app_name, window_title)
        except Exception as exc:  # pragma: no cover - defensive, pure function
            logger.debug("Could not derive a foreground context: %s", exc)
            return app_name, ""

    def _label_for(self, app_name: str, window_title: str) -> str:
        """``"chrome.exe · YouTube"`` for one snapshot, or the exe name alone."""
        if not getattr(self.config, "enable_window_context", True):
            return app_name
        try:
            context = context_label(app_name, window_title)
        except Exception as exc:  # pragma: no cover - defensive, pure function
            logger.debug("Could not derive a foreground context: %s", exc)
            return app_name
        return f"{app_name} · {context}" if context else app_name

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

        ``tracker_allowed`` is still carried so the tray can report it, but it no
        longer decides anything here (decision 1a, 2026-12-12): every remote
        session the Server opens is recorded, whatever ``Project.TrackerAllowed``
        says. The global Tracker setting keeps controlling remote
        attribution/upload.
        """
        self._remote_work_session_active = bool(active and attendance_id)
        self._remote_attendance_id = str(attendance_id) if active and attendance_id else None
        self._remote_project_id = str(project_id) if active and project_id is not None else None
        self._remote_project_name = str(project_name) if active and project_name else None
        # Decision 1a: the per-session flag is no longer a collection gate.
        self._remote_activity_allowed = self._server_tracking_enabled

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
        # The detection window is configuration, so a saved change applies at
        # once instead of waiting for the next launch.
        self._meeting_detector.min_seconds = max(
            1, int(getattr(config, "meeting_min_seconds", 60))
        )
        self._meeting_detector.grace_seconds = max(
            0, int(getattr(config, "meeting_end_grace_seconds", 120))
        )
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
        # A meeting that was still on screen is closed at its last seen tick,
        # not at the last keyboard/mouse event (listening in a call can be
        # silent for a long time). The rest keep the old auto cut-off.
        try:
            self._close_auto_meeting(close_ts, announce=False)
        except Exception as exc:
            logger.debug("Could not close the auto meeting on stop: %s", exc)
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
        """Pause or unpause tracking inside the active attendance session.

        Pausing requires an active clock-in and a genuinely recording session;
        resuming requires the same attendance to still be active. Clock-out
        clears the state before this can be reached.
        """
        now_ts = int(self._time_fn())
        if self.is_paused():
            if not self.can_resume_tracking:
                return False
            self._clear_pause()
            self._notify("notif_pause_resumed")
            self._refresh_metrics(force=True)
            return False

        # A pause must not be layered over a real break session (P1-8).
        if self.is_break_active():
            self._notify("notif_pause_break_open")
            return False

        if not self.can_pause_tracking:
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
        """Return ``(app_name, window_title)`` for the foreground window.

        The **executable name** is cached per foreground window handle (HWND):
        resolving it costs ``OpenProcess`` + ``QueryFullProcessImageNameW`` and
        it cannot change while the same window is in front.

        The **title** is read on every call. A browser tab switch, a renamed
        document or a new email subject changes the title while the HWND stays
        the same, so a title cached by HWND reported the first page for as long
        as that window stayed in front (audit F2). The read is already
        non-blocking (``SendMessageTimeoutW`` with a 100 ms budget), so
        refreshing it costs at most that budget per tick.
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
            app_name = self._last_app_name
        else:
            app_name = self._get_active_app_fn()
            self._last_hwnd = hwnd
            self._last_app_name = app_name

        # The title getter accepts ``None`` and resolves the foreground window
        # itself, so it is always called: skipping it whenever the handle could
        # not be read would silently drop the browser-tab / meeting context.
        title = self._get_window_title_fn(hwnd)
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
            self._reset_presence_cycle(now_time_wall)
            # Foreground window may have changed while asleep; invalidate the HWND cache.
            reset_active_app_cache()

        if wall_elapsed < -CLOCK_BACK_LOG_SECONDS:
            # G-12: events keep their order (see _event_timestamp); say why the
            # next ones are stamped ahead of the PC clock.
            logger.warning("PC clock moved back %.1f s; events continue after the last one.", -wall_elapsed)

        self._prev_tick_wall_clock = now_time_wall

        # 2. Day Change
        today = now_dt.date()
        if today != self._current_date:
            self._current_date = today
            # A remote session is allowed to stay open past midnight for days
            # (Server PR #185: no SessionChanged at the shift end or at 23:59),
            # so the clock-in flags must survive the date change while it is
            # open. Only a day that starts with no open session starts clean;
            # otherwise the next tick would stop recording for up to one
            # eligibility poll.
            session_open = self._remote_work_session_active
            if not session_open:
                # Attendance from the previous day must not leak into today's
                # total, pause state or presence check before the Server
                # reports again.
                self._clocked_in = False
                self._session_today = False
                self._persist_session_today(False)
            elif self._session_today:
                # An open remote session carries the confirmed attendance into
                # the new day, so the stored marker has to move with it or the
                # next restart would not restore the gate.
                self._persist_session_today(True)
            # The Server total belongs to the finished day; yesterday's figure
            # must never seed the new day's tray total — and the app that came
            # with it must not outlive it either.
            self._server_today_worked_seconds = None
            self._server_today_worked_date = None
            self._server_today_top_app = None
            self._server_today_top_app_date = None
            self._clear_pause()
            self._reset_presence_cycle(now_time_wall)
            open_ot = self.db.get_open_session("overtime")
            if open_ot and open_ot.get("source") == "auto":
                self.db.end_session("overtime", self._last_input_ts)
            # Reset app cache at day boundary — a new day likely starts with a
            # different foreground window than the one cached from the previous day.
            reset_active_app_cache()
            if session_open:
                # The cached metrics still describe yesterday; the tray total
                # must show the new day (0 until the first event) immediately.
                self._refresh_metrics(force=True)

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
        self._workstation_locked = bool(locked)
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
                active_app, active_context = self._foreground_snapshot()
                self.db.record_input_event(
                    event_ts,
                    app_name=active_app,
                    context=active_context,
                    source="input",
                    **self._remote_event_attribution(),
                )
                if self._active_check_idle_mode:
                    self._active_check_idle_mode = False
                    self._active_check_cycle_start_ts = now_time_wall


            # Continuous activity accumulation for health reminder
            if self._idle_seconds < self.idle_threshold_seconds:
                self._continuous_active_seconds += self.config.tick_interval_seconds
            else:
                self._continuous_active_seconds = 0.0
        else:
            self._continuous_active_seconds = 0.0

        # 5a. Smart meeting detection (local only — never uploaded)
        self._evaluate_meeting_detection(now_ts)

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

        G-12 (2026-12-10): it is **not** capped at ``now``. After the PC clock is
        moved back, the new clock times fall on seconds that already hold an
        event, and the upsert would overwrite that earlier event. Events instead
        continue right after the last stored one, on the timeline the Server
        has already received, until the clock catches up.
        """
        candidate = now_ts - max(0, int(self._idle_seconds))
        if self._last_event_ts and candidate <= self._last_event_ts:
            candidate = self._last_event_ts + 1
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
        if not self.capture_allowed or not self._clocked_in:
            return
        active_app, active_context = self._foreground_snapshot()
        self.db.record_input_event(
            ts,
            app_name=active_app,
            context=active_context,
            source="confirm",
            **self._remote_event_attribution(),
        )
        self._last_input_ts = ts

    @_command
    def _apply_active_check_result(self, confirmed: bool) -> None:
        """Apply the presence-check outcome on the owner thread."""
        self._active_check_popup_showing = False
        self._active_check_popup_started_ts = 0.0
        if not self._clocked_in:
            # A late callback from a popup shown before clock-out must not
            # credit idle time or enter idle mode outside a tracked session.
            return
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

    # ---------------------------------------------------------
    # Smart meeting detection (local only)
    # ---------------------------------------------------------
    def _meeting_capture_allowed(self) -> bool:
        """Whether a meeting may be observed and recorded right now.

        Mirrors the recorder's gate: no Server session, no pause, no locked
        workstation and no open break means no meeting evidence either. Reading
        a window title outside an authorised session would be exactly the
        surveillance this client promises not to do.
        """
        if not getattr(self.config, "meeting_auto_detect", True):
            return False
        if not getattr(self.config, "enable_app_tracking", True):
            return False
        if not self._server_app_tracking_allowed:
            return False
        if not self.capture_allowed:
            if (
                self.keep_meeting_watch_when_clocked_out
                and self._meeting_detector.active_signal is not None
                and not self.is_paused()
                and not self.is_break_active()
                and not self._workstation_locked
            ):
                return True
            return False
        if self.is_paused() or self.is_break_active():
            return False
        return not self._workstation_locked

    def _evaluate_meeting_detection(self, now_ts: int) -> None:
        """Feed the detector and persist the resulting start/end transitions."""
        if not self._meeting_capture_allowed():
            # Capture permission is not the same question as "is the call still
            # running". It disappears for a pause, a locked workstation, and for
            # a Server clock-out — and the Server can clock a session out and
            # hand it straight back (a seven-second bounce on 2026-12-13, seen
            # in the log as `Server closed remote session 174
            # (reason=employeeClockOut)` followed by the same 174 active again).
            #
            # The stored meeting is still closed here, so no unauthorised minute
            # is credited, but it is closed *silently*: announcing "the meeting
            # ended" and asking which project to return to while the employee is
            # sitting in the call is what the owner called stupid that day.
            self._close_auto_meeting(now_ts, announce=False)
            self._meeting_detector.reset()
            return

        app_name, window_title = self.get_current_active_window_info()
        signal: MeetingSignal | None = None
        confirmed_absent = False
        try:
            open_windows = self._enumerate_windows_fn()
        except Exception:
            open_windows = []

        fg_app = "" if app_name in ("", "Unknown", "Idle / System", "Disabled") else app_name
        try:
            # The microphone is probed lazily inside the detector, only when a
            # meeting-shaped window/tab or an active meeting needs it: the
            # WASAPI enumeration no longer runs on every tick (audit F6). The
            # browser-tab reader is likewise only consulted for an active
            # browser meeting whose title is not on screen (audit F3).
            signal, confirmed_absent = detect_background_meeting_state(
                fg_app,
                window_title,
                active_signal=self._meeting_detector.active_signal,
                windows=open_windows,
                mic_apps=self._active_mic_apps_fn,
                browser_tabs=self._get_browser_tabs_fn,
            )
        except Exception as exc:  # pragma: no cover - pure function
            logger.debug("Meeting detection failed: %s", exc)
            signal = None
            confirmed_absent = False

        for transition in self._meeting_detector.update(
            now_ts, signal, confirmed_absent=confirmed_absent
        ):
            if transition.action == "start":
                self._start_auto_meeting(transition)
            elif transition.action == "end":
                self._end_auto_meeting(transition.ts, signal=transition.signal)

    def _start_auto_meeting(self, transition: MeetingTransition) -> None:
        """Record the detected meeting as a local ``meeting`` session."""
        signal = transition.signal
        if signal is None:
            return
        # A quick restart (update, reinstall, crash recovery) closes the open
        # meeting at its last heartbeat and the detector starts again from
        # scratch; resuming the same row keeps one call as one session with
        # its original start, instead of several short meetings with gaps.
        try:
            resumed = self.db.reopen_recent_meeting_session(
                provider=signal.provider,
                now_ts=int(transition.ts),
                max_gap_seconds=MEETING_RESTART_RESUME_GRACE_SECONDS,
            )
        except Exception as exc:
            logger.debug("Could not check for a resumable meeting session: %s", exc)
            resumed = None
        if resumed:
            logger.info(
                "Meeting resumed after restart: %s (session #%s since %s, closed at %s by the restart).",
                signal.describe(),
                resumed.get("id"),
                resumed.get("start_ts"),
                resumed.get("resumed_from_end_ts"),
            )
            self._refresh_metrics(force=True)
            return
        note = t(
            "meeting_note_auto",
            self.config.language,
            provider=signal.provider,
            app=signal.app_name,
        )
        try:
            self.db.start_session(
                "meeting", "auto", int(transition.ts), note=note, reason="auto_detected"
            )
        except Exception as exc:
            logger.error("Could not record the detected meeting: %s", exc)
            return
        logger.info(
            "Meeting detected: %s (since %s, microphone=%s).",
            signal.describe(),
            transition.ts,
            "open" if signal.mic_confirmed else "closed/unknown",
        )
        self._notify("notif_meeting_auto_started", meeting=signal.describe())
        self._refresh_metrics(force=True)
        if self.on_meeting_started:
            try:
                self.on_meeting_started(signal, int(transition.ts))
            except Exception as exc:
                logger.debug("on_meeting_started callback failed: %s", exc)

    def _close_auto_meeting(self, now_ts: int, *, announce: bool = True) -> None:
        """Close an auto-detected meeting, leaving a manual one untouched.

        ``announce=False`` closes the row without telling anyone: the caller
        knows the meeting may still be running and only lost the permission to
        watch it (pause, lock, a Server clock-out that bounces straight back).
        """
        try:
            open_meeting = self.db.get_open_session("meeting")
        except Exception as exc:
            logger.debug("Could not read the open meeting session: %s", exc)
            return
        if not open_meeting or open_meeting.get("source") != "auto":
            return
        # Close at the last moment the meeting was actually on screen, not at
        # the tick that noticed it: a lock or a pause must not credit meeting
        # time for the gap.
        end_ts = self._meeting_detector.last_seen_ts or int(now_ts)
        self._end_auto_meeting(end_ts, announce=announce)

    def _end_auto_meeting(
        self,
        end_ts: int,
        signal: MeetingSignal | None = None,
        *,
        announce: bool = True,
    ) -> None:
        """Close the open auto meeting at ``end_ts`` and announce the duration."""
        try:
            closed = self.db.end_session("meeting", int(end_ts))
        except Exception as exc:
            logger.error("Could not close the detected meeting: %s", exc)
            return
        for row in closed:
            if row.get("source") != "auto":
                continue
            duration = format_duration_hm(int(row.get("duration") or 0))
            if announce:
                logger.info("Detected meeting ended after %s.", duration)
                self._notify("notif_meeting_auto_ended", duration=duration)
            else:
                logger.info(
                    "Detected meeting closed after %s without announcing it: "
                    "capture permission was lost, the call was not reported as ended.",
                    duration,
                )
        if closed:
            self._refresh_metrics(force=True)
            if announce and self.on_meeting_ended:
                try:
                    self.on_meeting_ended(signal, int(end_ts))
                except Exception as exc:
                    logger.debug("on_meeting_ended callback failed: %s", exc)

    def _evaluate_active_check(self, now_time_wall: float) -> None:
        """Evaluate whether to prompt user with Cattr-style 'Are you active?' presence check."""
        self._log_presence_cadence()
        if not self.capture_allowed or not self._clocked_in:
            # Capture eligibility (a Server shift or overtime window) is not a
            # clock-in. Without an authoritative attendance session there is no
            # tracked work session to ask the user about.
            self._reset_presence_cycle(now_time_wall)
            return
        if not getattr(self.config, "active_check_enabled", True):
            self._active_check_cycle_start_ts = now_time_wall
            self._active_check_idle_mode = False
            return

        # The cadence comes from ``presence_check_minutes``: the Server's
        # ``presenceCheckMinutes`` is the ceiling (it is also the credit cap per
        # confirmation) and the employee's choice may only be shorter, so the
        # prompt can arrive sooner but never later than what the Server credits.
        # The prompt is turned off by ``active_check_enabled``, never by the
        # interval itself.
        interval_min = self.presence_check_minutes
        if interval_min <= 0:  # defensive: the property never returns 0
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

        interval_sec = interval_min * 60.0

        elapsed = now_time_wall - self._active_check_cycle_start_ts
        if elapsed < interval_sec:
            return

        # Interval has elapsed! Check idle time via GetLastInputInfo
        if self._idle_seconds < interval_sec:
            # Real input occurred within the interval: no popup, time counts as active as usual.
            logger.debug(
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
        lang = self.config.language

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
            info = check_for_update(
                source,
                APP_VERSION,
                on_reject=on_reject,
                required_publisher=getattr(self.config, "required_update_publisher", ""),
            )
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
        """Run the retained automated weekly backup and retention jobs.

        The job belongs to a week (ISO year/week) and runs once per week when
        its key is missing. The scheduled slot is Thursday 17:00 through Sunday,
        but if the app was not running in that slot the job catches up on
        Monday-Wednesday against the previous week instead of skipping the
        whole week.
        """
        today = now_dt.date()
        weekday = today.weekday()  # Monday=0 .. Sunday=6
        in_slot = weekday > 3 or (weekday == 3 and now_dt.hour >= 17)
        # In the slot: the current week. Before it (Mon-Wed): catch up on the
        # week that just ended. After Sunday is Monday again, so every week is
        # covered exactly once.
        target_day = today if in_slot else today - timedelta(days=7)
        iso = target_day.isocalendar()
        week_tag = f"{iso.year}_W{iso.week:02d}"

        # Weekly Backup
        if self.config.enable_auto_weekly_backup:
            last_bk_key = f"last_backup_week_{week_tag}"
            if not self.db.get_setting(last_bk_key):
                try:
                    self.db.backup_database(keep=self.config.backup_keep_count)
                    self.db.set_setting(last_bk_key, today.isoformat())
                except Exception as exc:
                    logger.error("Auto backup failed: %s", exc)

        # Weekly Retention (aggregate into daily_summary, then purge)
        if getattr(self.config, "enable_retention_cleanup", True):
            last_ret_key = f"last_retention_week_{week_tag}"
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

    @_command
    def _refresh_metrics(self, force: bool = False) -> None:
        """Refresh cached metrics without recomputing everything on every tick.

        Day totals are refreshed at most every 30 s; explicit mutations (server
        state, clock-in/out, confirmations) and UI actions pass ``force=True``
        (P1-3). Weekly/monthly summaries are Server-owned and are not calculated
        here.
        """
        self._expire_pause()
        now_wall = float(self._time_fn())
        today = self._now_dt_fn().date()
        changed = False

        if force or self._today_metrics is None or (now_wall - self._metrics_ts) >= self.DAY_METRICS_MAX_AGE:
            # App usage and today's metrics include confirmed-presence credits so
            # the whole idle gap the user confirmed counts as active. The credit
            # cap is the Server-owned presence-check ceiling when a snapshot is
            # known, because that is exactly what the Server caps it at; a Server
            # ``0`` means "not configured" and uses the same 3-minute default.
            server_presence_sec = (
                self.presence_check_ceiling_minutes * 60
                if self._server_presence_check_minutes is not None
                else None
            )
            self._today_app_usage = get_day_app_usage(
                self.db,
                self.config,
                today,
                is_live=True,
                now_ts=int(now_wall),
                presence_check_seconds=server_presence_sec,
            )
            self._today_metrics = get_day_metrics(
                self.db,
                self.config,
                today,
                is_live=True,
                now_ts=int(now_wall),
                presence_check_seconds=server_presence_sec,
            )
            self._metrics_ts = now_wall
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
        elif self._idle_seconds < self.idle_threshold_seconds:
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
