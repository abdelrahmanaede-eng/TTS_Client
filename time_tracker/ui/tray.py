"""TTS Server-controlled tracker tray, essential settings, and support actions."""

from __future__ import annotations

import ctypes
import json
import logging
import os
import sys
import tempfile
import threading
import time
import uuid
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

from PIL import Image, ImageDraw
import pystray
from pystray import Menu, MenuItem

from time_tracker.system.autostart import set_autostart
from time_tracker.core.config import (
    APP_VERSION,
    Config,
    get_missing_clockin_dismissed_path,
    get_missing_clockin_signal_path,
    get_opt_out_state_path,
)
from time_tracker.core.database import Database
from time_tracker.core.away_clockout import (
    AUTO_CLOCKOUT_GRACE_SECONDS,
    AUTO_CLOCKOUT_MAX_ATTEMPTS,
    AUTO_CLOCKOUT_REASON,
    AUTO_CLOCKOUT_RETRY_SECONDS,
    AWAY_WATCH_INTERVAL_SECONDS,
    AwayClockOutGuard,
    AwaySnapshot,
)
from time_tracker.core.missing_clockin_state import (
    MCState,
    MissingClockinStateMachine,
)
from time_tracker.core.overtime_policy import (
    OVERTIME_WINDOW_MINUTES,
    evaluate_overtime_request,
    in_hours_projects,
    outside_window_projects,
    plan_for_project,
    utc_now,
    working_window,
)
from time_tracker.core.remote_capture import RemoteSegmentCollector, epoch_from_utc
from time_tracker.core.remote_eligibility import (
    OFFLINE_CAPTURE_CUTOFF_SECONDS,
    evaluate_capture_policy,
    is_scheduled_day_off,
    plan_remote_verdict,
    resolve_shift_window,
)
from time_tracker.core.meeting_detect import MeetingSignal
from time_tracker.core.remote_upload import RemoteUploader
from time_tracker.ui.dialogs import (
    bidi_text,
    dispatch_to_ui,
    get_ui_root,
    show_about_dialog_async,
    show_download_progress_dialog,
    show_info_dialog_async,
    show_opt_out_confirm_dialog_async,
    show_pause_dialog_async,
    show_remote_meeting_end_dialog_async,
    show_remote_meeting_start_dialog_async,
    show_remote_overtime_dialog_async,
    show_settings_dialog_async,
    show_status_summary_dialog_async,
    show_tracker_login_dialog_async,
    show_update_dialog_async,
    win32_message_box,
)
from time_tracker.localization.i18n import t
from time_tracker.localization.clock import fmt_clock
from time_tracker.system.logging_setup import (
    create_diagnostics_bundle,
    describe_exception,
    get_log_dir,
    log_throttled,
    open_log_folder,
    set_level,
)
from time_tracker.core.tracker import ActivityTracker
from time_tracker.ui.banner import SNOOZE_MINUTES, MissingClockinBanner
from time_tracker.ui.theme import set_active_theme
from time_tracker.system.updater import (
    UpdateInfo,
    check_for_update,
    download_installer,
    launch_installer,
    safe_version_slug,
)
from time_tracker.reporting.visualizer import clear_dashboard_cache, open_dashboard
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
    CLOSED_PROJECT_STATUSES,
    DESKTOP_QUIT_CLOCKOUT_SOURCE,
    TrackerApiClient,
    TrackerApiError,
    TrackerAttendanceState,
    TrackerDayTimeline,
    TrackerHelloData,
    TrackerOvertimeDecision,
    TrackerOvertimeRequest,
    TrackerProjectOption,
    TrackerReauthenticationRequired,
    TrackerServerSettings,
    TrackerSessionClosed,
    TrackerWorkSession,
)
from time_tracker.system.tts_signalr import TrackerSignalRClient

logger = logging.getLogger(__name__)

SERVER_SESSION_FALLBACK_POLL_SECONDS = 15
#: Outbox drain cadence. The Server has no setting for it yet (the tracker
#: settings payload carries tracking/app/idle/presence only), so it stays a
#: constant; 60 s keeps the upload budget comfortable while the delay an
#: employee can notice stays short.
REMOTE_SYNC_INTERVAL_SECONDS = 60
ELIGIBILITY_POLL_SECONDS = 60

#: ``Hello.shiftReason`` codes (server contract §9.1) mapped to their localized
#: messages. An unknown code is shown verbatim rather than dropped, so a newer
#: Server can explain a new reason before this build knows its wording.
SHIFT_REASON_KEYS = {
    "no_active_project": "shift_reason_no_active_project",
    "no_schedule": "shift_reason_no_schedule",
    "unavailable": "shift_reason_unavailable",
}

#: ``db`` setting holding the overtime decisions already announced, so a restart
#: does not repeat the ones Hello replays (the Server keeps them for a while).
NOTIFIED_OVERTIME_DECISIONS_SETTING = "notified_overtime_decisions"
NOTIFIED_OVERTIME_DECISIONS_LIMIT = 100
#: One-shot flag for the access-token refresh that makes the Server link this
#: device to the token (``tracker_device_id`` claim). The Server's no-contact
#: auto clock-out only applies to tokens that carry the claim, and a token
#: issued before that rule has none — while the client only refreshes on a 401,
#: which may never arrive for a long-lived token.
DEVICE_CLAIM_REFRESHED_SETTING = "device_claim_refreshed_v1"
HELLO_REFRESH_SECONDS = 600
SERVER_AUTHORITY_MAX_AGE_SECONDS = 150
#: What Quit tells the Server when it closes the open session itself. The
#: Server's own sweep would close it ten minutes later anyway (FR-08; it was
#: five minutes until 2026-12-09), so the Desktop says the true thing instead:
#: the employee stopped the application. The reason is free text and every
#: Desktop close is stored as ``manual``, so ``clockOutSource`` carries the part
#: the report needs (F3).
QUIT_CLOCKOUT_REASON = "Auto clock-out: TTS Desktop closed"
#: Same close, on the meeting the employee started from the phone. The Server
#: ends a running meeting when a tracker device clocks out its ``attendanceId``
#: (``clockOutSource: meeting``), which is a different row from the remote
#: session on the project. Naming the project's id instead leaves the meeting
#: open on the phone — so Quit asks the Server which meeting is running first.
QUIT_CLOCKOUT_MEETING_REASON = "Auto clock-out: TTS Desktop closed during a meeting"
#: How long Quit may wait for that clock-out before exiting anyway. A quit is
#: the employee's decision; it may never hang on the network.
QUIT_CLOCKOUT_TIMEOUT_SECONDS = 6
#: How often the tray re-reads the Server's worked total for today. The number
#: only has to cover the gap the local database cannot see (a reinstall, a
#: repaired profile, a day captured on another machine), so it is deliberately
#: slow: the local live total keeps running in between.
TODAY_TOTAL_SYNC_SECONDS = 300
#: Floor between two Server total reads, so a burst of clock-in/clock-out
#: events cannot turn into a burst of dashboard calls.
TODAY_TOTAL_SYNC_MIN_GAP_SECONDS = 30
#: How many changed finalized days one Hello may reload. The list is a small
#: window of recent work dates, so this only bounds a first run after a long
#: absence; the rest refresh on a later Hello.
MAX_HELLO_DAY_REFRESHES = 3

#: The tray icon answers exactly one question — *is my time being recorded right
#: now?* (owner, 2026-12-13: *"as long as TTS is not recording, the red corner
#: is the one showing, so I know whether it is recording or not"*). Red is the
#: only "no": a manual pause, the end of the shift, no open Remote session,
#: tracking switched off, a project that refuses the tracker, an offline device.
#: Green and yellow both mean yes (yellow = recording, but the employee is idle).
NOT_RECORDING_STATE = "Paused"

ICON_COLOR_MAP = {
    "Active": ("icon_active.png", "#28a745"),
    "Idle": ("icon_idle.png", "#ffc107"),
    # Red, not the old orange: one colour, one meaning.
    "Paused": ("icon_paused.png", "#dc3545"),
    "Error": ("icon_error.png", "#343a40"),
}


#: ``closeReason`` values the Server may send when it closes a session by itself
#: (FR-08 / FR-17.5). Compared leniently so ``autoClockOut``, ``auto_clock_out``
#: and ``auto-clock-out`` are all understood.
_AUTO_CLOCKOUT_REASONS = frozenset({"autoclockout", "missedclockout"})


def _clean_project_name(value: Any) -> str | None:
    """Only a real, non-empty string may be shown as a project name.

    A non-string object (a mock in a preview, or any Server oddity that slips
    past parsing) must never reach a Tk label through ``str()`` — that renders
    ``<MagicMock ...>`` or another repr in front of the employee. In that case
    the caller falls back to the project cache, or omits the line entirely.
    """
    if not isinstance(value, str):
        return None
    cleaned = value.strip()
    return cleaned or None


def _is_auto_clockout(close_reason: str | None) -> bool:
    """True when the Server closed the session without the employee asking."""
    if not close_reason:
        return False
    normalized = "".join(ch for ch in str(close_reason).lower() if ch.isalnum())
    return normalized in _AUTO_CLOCKOUT_REASONS


#: ``closeSource`` values that mean "the work day ended", not "the connection
#: dropped". The Server sends ``closeReason=autoClockOut`` for both, so the
#: source is the only thing that tells a 17:00 shift end apart from an outage —
#: and the employee needs different words for each: one is normal, the other is
#: a fault. A shift end reported as "the connection was lost" (2026-12-10,
#: ``reason=autoClockOut, source=shift_end``) is a lie the employee cannot check.
_SHIFT_END_SOURCES = frozenset({"shiftend", "shiftended", "endofshift", "shiftendauto"})


def _is_shift_end_source(close_source: str | None) -> bool:
    """True when the Server closed the session because the work day ended."""
    if not close_source:
        return False
    return "".join(ch for ch in str(close_source).lower() if ch.isalnum()) in _SHIFT_END_SOURCES


def clockout_message(
    close_reason: str | None,
    close_source: str | None,
    lang: str,
) -> tuple[str, str]:
    """Pick the wording for a session the Server closed: ``(message, title)``.

    ``closeReason`` says *what* happened and ``closeSource`` says *who* did it.
    The shift-end source wins over the generic automatic close, because
    ``autoClockOut`` covers both an outage and the end of the work day.
    """
    normalized = "".join(ch for ch in str(close_reason or "").lower() if ch.isalnum())
    if normalized == "projectswitch":
        return (
            t("notif_session_closed_project_switch", lang),
            t("notif_session_closed_title", lang),
        )
    if normalized == "adminoverride":
        return (
            t("notif_session_closed_admin", lang),
            t("notif_session_closed_title", lang),
        )
    if normalized == "missedclockout":
        # The Server's day-final close, not a lost connection.
        return (
            t("notif_session_closed_missed", lang),
            t("notif_session_closed_title", lang),
        )
    if _is_shift_end_source(close_source):
        return (
            t("notif_shift_end", lang),
            t("notif_shift_end_title", lang),
        )
    if _is_auto_clockout(close_reason):
        return (
            t("notif_auto_clockout", lang),
            t("notif_auto_clockout_title", lang),
        )
    return (
        t("notif_remote_clockout", lang),
        t("notif_remote_clockout_title", lang),
    )


def _worked_seconds_from_payload(source: Any) -> int | None:
    """Return a worked-time value from one dashboard mapping, in seconds."""
    if not isinstance(source, dict):
        return None
    for key in ("worked_seconds", "workedSeconds"):
        raw = source.get(key)
        if isinstance(raw, (int, float)) and not isinstance(raw, bool) and raw >= 0:
            return int(round(float(raw)))
    # ``dashboard/client`` reports the day in hours, which is the figure the
    # Visual Dashboard prints as "Worked Time".
    raw_hours = source.get("worked_hours")
    if isinstance(raw_hours, (int, float)) and not isinstance(raw_hours, bool) and raw_hours >= 0:
        return int(round(float(raw_hours) * 3600))
    return None


def _server_worked_seconds_for_day(dashboard: Any, day: date) -> int | None:
    """Read the Server's worked total (seconds) for ``day`` from a dashboard DTO.

    The day entry is authoritative. The root payload repeats the *selected* day
    only, so it is used just when it does not describe a different date.
    """
    if dashboard is None:
        return None
    day_key = day.isoformat()
    # Accept both the parsed DTO and the raw payload mapping.
    payload: Any = dashboard if isinstance(dashboard, dict) else getattr(dashboard, "payload", None)
    days = getattr(dashboard, "days", None)
    if not isinstance(days, dict) and isinstance(payload, dict):
        raw_days = payload.get("days")
        days = raw_days if isinstance(raw_days, dict) else None

    row = days.get(day_key) if isinstance(days, dict) else None
    seconds = _worked_seconds_from_payload(row)
    if seconds is not None:
        return seconds

    if isinstance(payload, dict):
        selected = payload.get("selected_date")
        if selected is None or selected == day_key:
            return _worked_seconds_from_payload(payload)
    return None


def _server_top_app_for_day(dashboard: Any, day: date) -> tuple[str, int] | None:
    """Read the Server's busiest app for ``day``: ``("chrome.exe · YouTube", 2520)``.

    The tray summary shows the day total and the day's top app on two adjacent
    lines. When the total is the Server's, the app has to be the Server's too —
    otherwise the pair reads ``Today: 1h 51m`` / ``Top App: Code.exe (0h 04m)``,
    which looks like a bug rather than two different scopes.

    ``Idle / System`` is skipped: it is the absence of an app, not the busiest
    one. The tab context is appended when the Server sends it, so the line reads
    ``chrome.exe · Bussma`` like the dashboard does.
    """
    if dashboard is None:
        return None
    payload: Any = dashboard if isinstance(dashboard, dict) else getattr(dashboard, "payload", None)
    if not isinstance(payload, dict):
        return None
    day_key = day.isoformat()
    days = getattr(dashboard, "days", None)
    if not isinstance(days, dict):
        raw_days = payload.get("days")
        days = raw_days if isinstance(raw_days, dict) else None

    usage: Any = None
    row = days.get(day_key) if isinstance(days, dict) else None
    if isinstance(row, dict):
        usage = row.get("app_usage")
    if not isinstance(usage, list):
        selected = payload.get("selected_date")
        if selected is None or selected == day_key:
            usage = payload.get("app_usage")
    if not isinstance(usage, list):
        return None

    best: tuple[str, int] | None = None
    for item in usage:
        if not isinstance(item, dict):
            continue
        name = str(item.get("app_name") or "").strip()
        seconds = item.get("active_seconds")
        if not name or isinstance(seconds, bool) or not isinstance(seconds, (int, float)):
            continue
        if "idle" in name.casefold():
            continue
        context = str(item.get("context") or "").strip()
        label = f"{name} · {context}" if context else name
        if best is None or int(seconds) > best[1]:
            best = (label, int(seconds))
    return best


def get_asset_path(filename: str) -> Path:
    return get_app_root() / "assets" / filename

def create_fallback_icon(hex_color: str) -> Image.Image:
    img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    draw.ellipse([4, 4, 60, 60], fill=hex_color)
    return img


def _is_on_site_work_type(value: str | None) -> bool:
    """Normalize Server spellings (on_site / onSite) of an on-site work type."""
    normalized = str(value or "").replace("_", "").replace("-", "").strip().lower()
    return normalized == "onsite"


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
        # Paint the native windows with the same palette the dashboard uses.
        set_active_theme(getattr(config, "dashboard_theme", "light"))
        self.tracker = tracker
        self.auth_session = auth_session
        self.api_client = api_client
        # INT-015: everything this run queues belongs to the signed-in account.
        self._apply_outbox_scope(auth_session)
        self.launch_mode = "autostart" if str(launch_mode).lower() == "autostart" else "manual"
        self._last_eligibility_reason: str | None = None
        self._last_eligibility_logged: bool | None = None
        self._remote_sync_stop_event = threading.Event()
        self._remote_sync_thread: threading.Thread | None = None
        self._eligibility_watch_stop_event = threading.Event()
        self._eligibility_watch_thread: threading.Thread | None = None
        # Server-backed "Today total": the local database is not the whole day
        # after a reinstall, so the Server's figure is re-read periodically.
        self._today_total_sync_stop_event = threading.Event()
        self._today_total_sync_thread: threading.Thread | None = None
        self._today_total_sync_in_progress = False
        self._today_total_sync_last_monotonic = 0.0
        self._today_total_sync_day: date | None = None
        self._auto_update_stop_event = threading.Event()
        self._auto_update_thread: threading.Thread | None = None
        self._update_in_progress_lock = threading.Lock()
        self._update_in_progress = False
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
        self.tracker.set_server_presence_check_minutes(None)
        self._server_state_lock = threading.RLock()
        self._server_snapshot: TrackerHelloData | None = None
        self._server_load_state = "loading" if api_client else "not_connected"
        self._hello_received_monotonic: float | None = None
        self._settings_received_monotonic: float | None = None
        self._attendance_state: TrackerAttendanceState | None = None
        self._attendance_state_status = "loading" if api_client else "not_connected"
        self._attendance_state_received_monotonic: float | None = None
        #: The employee's real name (``GET /api/employees/{userId}``). The login
        #: reply has the handle and the email only, so the tray showed
        #: ``e2e.remote`` instead of the name (E2E finding F2, 2026-12-11). Read
        #: once per sign-in; ``None`` until it arrives, and it never blocks the
        #: menu — the handle stays as the fallback.
        self._employee_display_name: str | None = None
        #: The employee id that name belongs to, so a sign-in as somebody else
        #: never shows the previous name.
        self._employee_name_user_id: str | None = None
        self._clockout_notifications_seen: set[str] = set()
        self._notified_remote_active_ids: set[str] = set()
        #: Remote sessions announced as *remote overtime* (a session opened on
        #: a day the Server says has no shift). The Server books such time as
        #: overtime, never as an ordinary clock-in, so the toast and the banner
        #: must not speak the normal "working Remote / clock in again" wording.
        self._notified_remote_overtime_ids: set[str] = set()
        self._remote_overtime_banner_attendance_id: str | None = None
        #: Remote sessions already reported as "the project's desktop tracker is
        #: off", so the employee hears it once per session instead of every poll.
        self._notified_tracker_off_ids: set[str] = set()
        #: Per-project attendance plans (``GET projects/attendance-plans/me``).
        #: ``Hello.shift`` is one shift for the whole employee, so on an account
        #: with an on-site project it answers with that project's hours. The
        #: remote-only Desktop takes its work day from here instead.
        self._remote_plans: tuple[Any, ...] = ()
        #: Last work-day window written to the log, so a change is reported once
        #: instead of on every eligibility tick. Without this the only symptom
        #: of a wrong window was a banner that never appeared (2026-12-07).
        self._logged_shift_window: tuple[Any, ...] | None = None
        self._missing_clockin_notified: bool = False  # kept for compatibility
        # FR-04.3 & FR-05.1 — Missing Clock-in state machine and banner
        self._mc_state_machine = MissingClockinStateMachine(
            opt_out_path=get_opt_out_state_path(),
            signal_path=get_missing_clockin_signal_path(),
            on_state_changed=self._on_mc_state_changed,
            dismiss_path=get_missing_clockin_dismissed_path(),
        )
        self._mc_banner: MissingClockinBanner | None = None
        self._mc_banner_lock = threading.Lock()
        self._mc_toast_shown_for_shift: str | None = None
        # FR-08 (desktop side): close an attendance the employee walked away
        # from. The guard is pure; the watch thread feeds it and this class
        # performs the clock-out.
        self._away_clockout_guard = AwayClockOutGuard()
        self._away_watch_stop_event = threading.Event()
        self._away_watch_thread: threading.Thread | None = None
        self._auto_clockout_in_progress: bool = False
        self._auto_clockout_last_attempt: float = 0.0
        #: Attendances already reported as "the automatic clock-out failed",
        #: so a Server outage does not notify every retry.
        self._auto_clockout_failure_notified: set[str] = set()
        #: Failed clock-out attempts per attendance, to bound transient retries.
        self._auto_clockout_attempts: dict[str, int] = {}
        self._outside_shift_notified: bool = False
        #: The shift window whose end we already announced (its ``end`` in ISO
        #: form), so a 60 s poll does not repeat "your work time is over" all
        #: evening — and a new window is announced again tomorrow.
        self._shift_end_announced_for: str | None = None
        #: When that announcement was made, to keep the generic "outside your
        #: shift" toast from repeating the same news seconds later.
        self._shift_end_announced_monotonic: float | None = None
        self._was_connected_to_server: bool = False
        self._connection_lost_notified: bool = False
        #: One-shot notice that recording stopped because the Server has been
        #: unreachable for `OFFLINE_CAPTURE_CUTOFF_SECONDS`.
        self._offline_capture_notified: bool = False
        self._notified_overtime_ids: set[str] = set()
        self._notified_overtime_decisions: set[tuple[str, str]] = (
            self._load_notified_overtime_decisions()
        )
        self._remote_sync_failed: bool = False
        self._official_day_timelines: dict[str, TrackerDayTimeline] = {}
        #: Last ``(isFinal, resultVersion)`` seen per work date in ``Hello.days``,
        #: so only a day the Server actually changed is fetched again.
        self._seen_final_day_versions: dict[str, tuple[bool, str]] = {}
        self._server_request_in_progress = False
        self._signalr_status = "disconnected"
        self._menu_refresh_pending = False
        self._server_poll_stop_event = threading.Event()
        self._server_poll_thread: threading.Thread | None = None
        self._reauth_lock = threading.Lock()
        self._reauth_in_progress = False
        self._quit_in_progress = False
        #: Set once the tracker loop was stopped for a quit and its open
        #: sessions were closed locally; ``_finish_quit`` must not stop it twice.
        self._tracker_stopped = False
        #: Quit reads the running meeting once from the Server, even when both
        #: quit paths (plain and quit-during-overtime) run. The ids it closed
        #: are kept so a stale hub snapshot cannot close the same row twice.
        self._quit_meeting_checked = False
        self._quit_closed_attendance_ids: set[str] = set()
        # One overtime flow at a time. A double click on the menu used to open
        # two pickers, and a double click on the dialog's Start button filed two
        # requests: neither endpoint carries an idempotency key (FR-09).
        self._overtime_flow_lock = threading.Lock()
        self._overtime_dialog_opening = False
        self._overtime_submit_in_progress = False
        self.signalr_client = (
            TrackerSignalRClient(
                api_client,
                on_hello=self._on_signalr_hello,
                on_session_changed=self._on_signalr_session_changed,
                on_settings_changed=self._on_signalr_settings_changed,
                on_relogin_required=self._on_signalr_relogin_required,
                on_status_changed=self._on_signalr_status_changed,
                on_day_final=self._on_signalr_day_final,
                on_overtime_request_changed=self._on_signalr_overtime_request_changed,
                on_session_closed=self._on_signalr_session_closed,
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
            tracker_allowed=True,
        )
        self._had_active_remote_session = active_remote is not None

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
        self.tracker.on_meeting_started = self._on_meeting_started
        self.tracker.on_meeting_ended = self._on_meeting_ended
        self._remote_meeting_state: dict[str, Any] | None = None
        self._remote_meeting_lock = threading.Lock()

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

    def _is_recording_now(self) -> bool:
        """Is activity being collected at this instant?

        The recorder's own gate (``capture_allowed``) plus the manual pause —
        the two things that actually stop the tick from writing an input event.
        Deliberately *not* the tracker's status string: "Active" and "Idle"
        describe the employee, not the permission, so a paused session, a shift
        that ended or a closed Remote session all still read "Active" while
        nothing is being counted.
        """
        tracker = self.tracker
        try:
            if not tracker.capture_allowed:
                return False
            return not tracker.is_paused()
        except Exception:
            logger.debug("Ignored exception on a best-effort path", exc_info=True)
            return False

    def _display_icon_state(self) -> str:
        """The state whose icon the tray shows: red whenever nothing records.

        "Error" keeps its grey badge, but only while the permission says the
        employee *should* be recording — a crashed tick under a live session.
        When recording is off, red wins: that is the question the icon answers.
        """
        status = self.tracker.current_status
        if not self._is_recording_now():
            return NOT_RECORDING_STATE
        if status == "Error":
            return "Error"
        return status

    def _refresh_tray_icon(self) -> None:
        """Re-apply icon and tooltip from the current recording state.

        Cheap and idempotent: the image is only swapped when the state changes,
        so a poll that changes nothing costs one string comparison. Called both
        when the tracker's status changes and when the Server's permission does
        — the second one moves no status string, and used to leave the icon
        saying "recording" after the shift had ended.
        """
        icon = getattr(self, "_icon", None)
        if icon is None:
            return
        try:
            icon.title = self._format_tooltip()
        except Exception:
            logger.debug("Ignored exception on a best-effort path", exc_info=True)
        state = self._display_icon_state()
        if state == getattr(self, "_current_icon_state", None):
            return
        self._current_icon_state = state
        try:
            icon.icon = self._get_icon_image(state)
        except Exception:
            logger.debug("Ignored exception on a best-effort path", exc_info=True)

    def _format_tooltip(self) -> str:
        status = self.tracker.current_status
        lang = self.config.language
        worked = self.tracker.today_worked_formatted

        # When no session is active the employee's machine status ("Active" /
        # "Idle") is irrelevant and misleading — nothing is being counted. Use
        # a single "Not Recording" label so the tooltip answers the one question
        # the icon already answers: is my time being tracked right now?
        if not self._is_recording_now():
            status_key = "status_not_recording"
        else:
            status_key = f"status_{status.lower().replace(' ', '_')}"
        localized_status = t(status_key, lang)

        text = t(
            "tooltip_format",
            lang,
            status=localized_status,
            worked=worked,
        )
        reason = self._capture_block_reason()
        if reason:
            # Windows truncates a tray tooltip around 127 characters, so the
            # reason is one short line and nothing else is added to it.
            text = f"{text}\n{self._reason_text(reason)}"
        return text

    def _capture_block_reason(self) -> str | None:
        """The Server's single reason recording is off, if it is."""
        policy = getattr(self, "_capture_policy", None)
        if policy is None:
            return None
        return policy.block_reason

    def _reason_text(self, reason: str) -> str:
        """Localized one-line explanation for a ``CapturePolicy`` reason code."""
        lang = self.config.language
        return t(f"reason_{reason}", lang)

    def _last_sync_text(self) -> str:
        """``1:05 PM`` of the last upload that sent something, in local time."""
        uploader = getattr(self, "_remote_uploader", None)
        stamp = getattr(uploader, "last_success_utc", None)
        lang = self.config.language
        if stamp is None:
            return t("erp_last_sync_never", lang)
        try:
            return fmt_clock(stamp.astimezone(), lang)
        except (AttributeError, OSError, ValueError):
            return t("erp_last_sync_never", lang)

    def _server_retry_enabled(self) -> bool:
        with self._server_state_lock:
            return self.api_client is not None and not self._server_request_in_progress

    def _collect_erp_status(
        self,
        lang: str,
        fmt: Callable[[str], str] | None = None,
    ) -> dict[str, Any]:
        """Collect localized BUSSMA ERP status fields shared by the tray menu and summary dialog."""
        tr = fmt if fmt is not None else (lambda key, **kw: t(key, lang, **kw))

        with self._server_state_lock:
            state = self._server_load_state
            snapshot = self._server_snapshot
            display_name = self._employee_display_name
            sync_failed = self._remote_sync_failed

        session = self.api_client.session if self.api_client is not None else self.auth_session
        email = (session.email if session else None) or (session.profile.email if session else "")
        username = session.username if session else None
        # The real name first: the handle and the email are what the Server
        # sends with the login, and they were all the tray had (F2). They stay as
        # the fallback so an unreachable employee route never empties the row.
        employee = display_name or username or email or t("erp_value_unavailable", lang)
        if display_name is None and username and email and username.casefold() != email.casefold():
            employee = f"{username} ({email})"

        connection_ok = False
        if state == "loading":
            status_text = tr("erp_status_loading")
        elif state == "reauth_required" or self._signalr_status == "reauth_required":
            status_text = tr("erp_status_relogin")
        elif state == "offline":
            status_text = tr("erp_status_offline")
        elif self._signalr_status == "connecting":
            status_text = tr("erp_status_connecting")
        elif self._signalr_status == "connected":
            status_text = tr("erp_status_connected")
            connection_ok = True
        elif state == "ready" and self.signalr_client is None:
            status_text = tr("erp_status_connected")
            connection_ok = True
        elif state == "ready":
            status_text = tr("erp_status_disconnected")
        else:
            status_text = tr("erp_status_error")

        active_session = snapshot.session if snapshot else None
        if active_session and active_session.is_open:
            session_text = tr("erp_status_active_session")
            project = active_session.project_name or tr("menu_project_none")
            allowed = tr("erp_allowed_yes") if active_session.tracker_allowed else tr("erp_allowed_no")
        elif state == "ready" and self._signalr_status == "connected":
            session_text = tr("erp_status_no_session")
            project = tr("menu_project_none")
            allowed = tr("erp_value_unavailable")
        elif snapshot and active_session is None:
            session_text = tr("erp_status_no_session")
            project = tr("menu_project_none")
            allowed = tr("erp_value_unavailable")
        else:
            session_text = status_text
            project = tr("erp_value_unavailable")
            allowed = tr("erp_value_unavailable")

        block_reason = self._capture_block_reason()
        recording_ok = block_reason is None and state == "ready"
        if recording_ok:
            recording_text = tr("erp_recording_ok")
        elif block_reason is not None:
            recording_text = self._reason_text(block_reason)
        else:
            recording_text = tr("erp_value_unavailable")

        # Contract §9.1: Hello.shiftReason says why `shift` is null (no active
        # project, no schedule, or a read failure). It used to be parsed and
        # then ignored, so the employee saw an empty status with no explanation.
        # A day off or a flexible plan is a present shift and has no reason.
        shift_reason_text: str | None = None
        if snapshot is not None and getattr(snapshot, "shift", None) is None:
            raw_reason = str(getattr(snapshot, "shift_reason", None) or "").strip()
            if raw_reason:
                reason_key = SHIFT_REASON_KEYS.get(raw_reason.casefold())
                reason_text = tr(reason_key) if reason_key else raw_reason
                shift_reason_text = tr("erp_shift_reason", reason=reason_text)

        return {
            "employee": employee,
            "connection_status": status_text,
            "connection_ok": connection_ok,
            "session_status": session_text,
            "project": project,
            "tracking_allowed": allowed,
            "recording": recording_text,
            "recording_ok": recording_ok,
            "last_sync": self._last_sync_text(),
            "sync_failed": sync_failed,
            "shift_reason_text": shift_reason_text,
        }

    def _build_server_submenu(self, mt: Callable[..., str]) -> Menu:
        erp = self._collect_erp_status(self.config.language, fmt=mt)
        items: list[MenuItem] = [
            MenuItem(mt("erp_employee", employee=erp["employee"]), None, enabled=False),
            MenuItem(mt("erp_connection_status", status=erp["connection_status"]), None, enabled=False),
            MenuItem(mt("erp_session", session=erp["session_status"]), None, enabled=False),
            MenuItem(mt("erp_project", project=erp["project"]), None, enabled=False),
            MenuItem(mt("erp_tracking_access", allowed=erp["tracking_allowed"]), None, enabled=False),
            MenuItem(mt("erp_recording", state=erp["recording"]), None, enabled=False),
            MenuItem(mt("erp_last_sync", time=erp["last_sync"]), None, enabled=False),
        ]
        if erp["shift_reason_text"]:
            items.insert(4, MenuItem(erp["shift_reason_text"], None, enabled=False))
        items.extend([
            Menu.SEPARATOR,
            MenuItem(
                mt("erp_retry"),
                lambda icon, item: self._retry_server_session(),
                enabled=lambda item: self._server_retry_enabled(),
            ),
        ])
        if erp["sync_failed"]:
            items.append(
                MenuItem(
                    mt("erp_retry_sync"),
                    lambda icon, item: self._retry_remote_sync(),
                    enabled=lambda item: self._remote_uploader is not None,
                )
            )
        return Menu(*items)

    def _show_status_summary(self) -> None:
        """Open the centered status summary dialog (triggered by tray left-click)."""
        lang = self.config.language
        erp = self._collect_erp_status(lang)
        raw_status = self.tracker.current_status
        status_key = f"status_{raw_status.lower().replace(' ', '_')}"
        localized_status = t(status_key, lang)

        summary: dict[str, Any] = {
            **erp,
            "tracker_state_raw": raw_status,
            "tracker_status": localized_status,
            "today_worked": self.tracker.today_worked_formatted,
            "current_app": self.tracker.cached_app_label,
            "top_app": self.tracker.top_app_formatted,
        }
        on_retry = self._retry_server_session if self._server_retry_enabled() else None
        show_status_summary_dialog_async(
            summary=summary,
            lang=lang,
            on_open_dashboard=self._open_dashboard,
            on_retry=on_retry,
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
        # Live foreground surface: "chrome.exe · YouTube" answers "which tab?"
        # without opening the dashboard. Read from the tracker's cached snapshot
        # rather than the live one: this menu is rebuilt on the Tk UI thread, and
        # waiting on the tracker command bus from there froze the whole app when
        # the foreground window was our own banner.
        label_current = mt("menu_current_app", app=self.tracker.cached_app_label)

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
            MenuItem(label_current, None, enabled=False),
        )

        # Overtime is hidden/disabled in Remote mode (not used for remote work).
        if self._active_overtime() is not None:
            overtime_item = MenuItem(
                mt("action_stop_overtime", lang, project=self._overtime_project_name()),
                lambda icon, item: self._stop_remote_overtime(),
                visible=lambda item: not self.tracker.remote_work_session_active,
            )
        else:
            overtime_item = MenuItem(
                mt("action_start_overtime", lang),
                lambda icon, item: self._start_remote_overtime(),
                enabled=lambda item: self.api_client is not None and self.auth_session is not None,
                visible=lambda item: not self.tracker.remote_work_session_active,
            )

        # A running shift without a Clock-in is the only state where the prompt
        # applies. The entry is the way back after "hide" (✕) or after
        # "I don't want to record work", so the employee is never left without
        # a control to re-enter the flow.
        clockin_items: list[MenuItem] = []
        if self._mc_state_machine.state in (
            MCState.MISSING_CLOCKIN_PROMPTED,
            MCState.MISSING_CLOCKIN_RETRY_PENDING,
            MCState.MISSING_CLOCKIN_DISMISSED,
            MCState.MISSING_CLOCKIN_OPTED_OUT,
        ):
            clockin_items = [
                MenuItem(
                    mt("action_clockin_check", lang),
                    lambda icon, item: threading.Thread(
                        target=self._handle_mc_reopen, daemon=True
                    ).start(),
                ),
                Menu.SEPARATOR,
            ]

        menu_items = [
            MenuItem(
                mt("status_summary_title", lang),
                lambda icon, item: self._show_status_summary(),
                default=True,
                visible=False,
            ),
            MenuItem(mt("erp_status_menu", lang), self._build_server_submenu(mt)),
            Menu.SEPARATOR,
            *clockin_items,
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
            overtime_item,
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

        self._refresh_tray_icon()

        # If a popup context menu is currently displayed, do NOT rebuild or destroy
        # the native Win32 menu handle! Destroying hmenu while TrackPopupMenuEx is
        # tracking mouse events causes the hover state on menu items to freeze/lock.
        if self._is_menu_open or is_popup_menu_open():
            return

        try:
            self._icon.menu = self._build_menu()
        except Exception:
            logger.debug("Ignored exception on a best-effort path", exc_info=True)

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

    def _apply_server_settings(self, settings: TrackerServerSettings | None) -> None:
        """Apply server-owned tracking, app-tracking, and idle threshold policies."""
        self.tracker.set_server_tracking_enabled(bool(settings and settings.tracking_enabled))
        self.tracker.set_server_app_tracking_enabled(bool(settings and settings.app_tracking))
        # The Server announces whether it understands the optional Segment
        # ``context`` / ``isMeeting`` fields. Until it does, Segments are neither
        # split by tab nor labelled with one — an older Server must never receive
        # a payload it cannot explain.
        include_context = bool(getattr(settings, "activity_context_enabled", False))
        if include_context != self._remote_collector.include_context or getattr(self, "_context_flag_logged", None) is None:
            # Logged once on the first settings push and on every change, so the
            # reason a browser tab title is missing from the dashboard is visible
            # in the log without spamming it.
            logger.info(
                "Activity context (browser tab label): %s — Server %s "
                "activityContextEnabled.",
                "enabled" if include_context else "disabled",
                "advertises" if include_context else "does not advertise",
            )
        self._context_flag_logged = include_context
        self._remote_collector.include_context = include_context
        # The Server owns the presence ceiling; 0 means "not configured" and
        # falls back to the 3-minute default (the local switch turns it off).
        self.tracker.set_server_presence_check_minutes(
            getattr(settings, "presence_check_minutes", None) if settings is not None else None
        )
        idle_seconds = getattr(settings, "idle_threshold_seconds", None) if settings is not None else None
        if idle_seconds is not None and int(idle_seconds) > 0:
            self.tracker.set_server_idle_threshold_seconds(int(idle_seconds))
            self._remote_collector.grace_seconds = max(1, int(idle_seconds))
        else:
            self.tracker.set_server_idle_threshold_seconds(None)

    def _on_signalr_hello(self, snapshot: TrackerHelloData) -> None:
        with self._server_state_lock:
            self._server_snapshot = snapshot
            self._server_load_state = "ready"
            self._hello_received_monotonic = time.monotonic()
            self._settings_received_monotonic = time.monotonic()
            self._was_connected_to_server = True
            self._connection_lost_notified = False
        had_active_session = bool(getattr(self, "_had_active_remote_session", False))
        self._apply_server_settings(snapshot.settings)
        # Persist the Server's close time *before* _sync_remote_work_snapshot
        # closes any stale open row with "now": COALESCE keeps an existing
        # check_out_utc, so the guessed "now" would otherwise win over the
        # authoritative Server value when SessionClosed was missed.
        self._record_hello_closed_session_checkout(snapshot)
        self._sync_remote_work_snapshot(snapshot.session, "hello")
        self._report_closed_session_from_hello(snapshot.session, had_active_session)
        self._report_last_closed_session_from_hello(snapshot, had_active_session)
        self._announce_overtime_decisions(snapshot.recent_overtime_decisions)
        self._apply_hello_days(snapshot.days)
        self._on_server_state_change()
        # The hub just (re)opened: push whatever accumulated while it was down
        # now, instead of waiting for the next 60 s cycle. The upload budget gate
        # still applies, so a flapping connection cannot hammer the Server.
        self._release_upload_holds()
        self._request_remote_flush()

    def _release_upload_holds(self) -> None:
        """Let a batch parked by a 401/403 go out on the next cycle (INT-033).

        A successful Hello proves the connection and the credentials are good
        again, so the wait that refusal asked for has nothing left to wait for.
        """
        if self._remote_uploader is None:
            return
        try:
            released = self._remote_uploader.clear_holds()
        except Exception as exc:  # pragma: no cover - defensive
            logger.warning("Could not release held uploads after a Hello: %s", exc)
            return
        if released:
            logger.info("Released %d held upload row(s) after a successful Hello.", released)

    def _report_closed_session_from_hello(
        self,
        session: TrackerWorkSession | None,
        had_active_session: bool,
    ) -> None:
        """Say why a session ended when the news only arrives with a Hello.

        After a restart, or a stretch offline, the first thing the Desktop hears
        may be a *closed* session that carries ``closeReason``. Dropping that
        reason leaves the employee with a stopped timer and no explanation, so
        it is announced once per attendance, exactly like a pushed clock-out.
        """
        if session is None or getattr(session, "is_open", False):
            return
        close_reason = getattr(session, "close_reason", None)
        attendance_id = str(getattr(session, "attendance_id", None) or "")
        if not close_reason or not attendance_id:
            return
        if not had_active_session:
            # Nothing was being recorded for this session on this machine, so a
            # "recording has stopped" message would be untrue.
            return
        with self._server_state_lock:
            if attendance_id in self._clockout_notifications_seen:
                return
            self._clockout_notifications_seen.add(attendance_id)
        message, title = self._clockout_notification(close_reason)
        logger.info(
            "Hello reported a closed remote session %s (reason=%s).",
            attendance_id,
            close_reason,
        )
        self._on_notification(message, title)

    def _record_hello_closed_session_checkout(self, snapshot: TrackerHelloData) -> None:
        """Persist ``Hello.lastClosedSession.clock_out_utc`` for a missed close.

        The hub's ``SessionClosed`` event is the normal path, but it is never
        replayed to a Desktop that was not running. Hello carries the same
        close for 24 hours, so recording it here gives the row its real end
        before the stale open snapshot is cleared with "now".
        """
        closed = getattr(snapshot, "last_closed_session", None)
        if closed is None:
            return
        current = snapshot.session
        if current is not None and getattr(current, "is_open", False):
            return
        attendance_id = str(getattr(closed, "attendance_id", "") or "").strip()
        clock_out_utc = getattr(closed, "clock_out_utc", None)
        if not attendance_id or not clock_out_utc:
            return
        try:
            if self.db.set_remote_work_session_checkout(attendance_id, clock_out_utc):
                logger.info(
                    "Recorded the Server clock-out for session %s at %s from Hello.",
                    attendance_id,
                    clock_out_utc,
                )
        except Exception as exc:
            logger.warning(
                "Could not record the clock-out for session %s from Hello: %s",
                attendance_id,
                exc,
            )

    def _report_last_closed_session_from_hello(
        self,
        snapshot: TrackerHelloData,
        had_active_session: bool,
    ) -> None:
        """Use ``Hello.lastClosedSession`` when the session itself is already gone.

        The Server keeps the last closed session for 24 hours. Announcing it on
        every start would nag the employee for a day, so it only speaks when
        this machine was recording that session and nobody announced it yet.
        """
        closed = getattr(snapshot, "last_closed_session", None)
        if closed is None:
            return
        current = snapshot.session
        if current is not None and getattr(current, "is_open", False):
            return
        attendance_id = str(getattr(closed, "attendance_id", "") or "").strip()
        if not attendance_id:
            return
        with self._server_state_lock:
            if attendance_id in self._clockout_notifications_seen:
                return
            self._clockout_notifications_seen.add(attendance_id)
        if not had_active_session:
            return
        message, title = self._clockout_notification(
            getattr(closed, "close_reason", None),
            getattr(closed, "close_source", None),
        )
        logger.info(
            "Hello reported the last closed remote session %s (reason=%s).",
            attendance_id,
            getattr(closed, "close_reason", None) or "unknown",
        )
        self._on_notification(message, title)

    def _announce_overtime_decisions(
        self,
        decisions: tuple[TrackerOvertimeDecision, ...],
    ) -> None:
        """Announce decisions made while the Desktop was closed (Hello replay).

        ``_on_signalr_overtime_request_changed`` already dedupes (and now
        persists) the keys, so a decision is announced exactly once across
        restarts and hub reconnects.
        """
        for decision in decisions or ():
            self._on_signalr_overtime_request_changed(decision)

    def _apply_hello_days(self, days: Any) -> None:
        """Refresh the official timeline of a finished day that changed.

        ``Hello.days`` is the Server's list of recent work dates with
        ``isFinal`` / ``resultVersion``. After an offline stretch those values
        move (a late upload is processed, a day becomes final), and a day whose
        version changed is reloaded so the Desktop shows the Server's figures
        instead of its own stale copy. Only finished days are fetched, only the
        ones that changed, and never more than a handful per Hello.
        """
        if not days or self.api_client is None:
            return
        pending: list[dict[str, Any]] = []
        with self._server_state_lock:
            seen = getattr(self, "_seen_final_day_versions", None)
            if seen is None:
                seen = {}
                self._seen_final_day_versions = seen
            for entry in days:
                if not getattr(entry, "is_final", False):
                    continue
                work_date = str(getattr(entry, "work_date", "") or "")
                if not work_date:
                    continue
                fingerprint = (True, str(getattr(entry, "result_version", None)))
                if seen.get(work_date) == fingerprint:
                    continue
                seen[work_date] = fingerprint
                pending.append(
                    {
                        "workDate": work_date,
                        "finalAtUtc": getattr(entry, "final_at_utc", None),
                        "resultVersion": getattr(entry, "result_version", None),
                    }
                )
        if not pending:
            return
        # Newest days first: they are the ones a manager is most likely to open.
        pending.sort(key=lambda item: str(item["workDate"]), reverse=True)
        for payload in pending[:MAX_HELLO_DAY_REFRESHES]:
            threading.Thread(
                target=self._refresh_hello_day,
                args=(payload,),
                name="TrackerHelloDayRefresh",
                daemon=True,
            ).start()
        if len(pending) > MAX_HELLO_DAY_REFRESHES:
            logger.info(
                "Deferred %d changed finalized day(s); they refresh on a later Hello.",
                len(pending) - MAX_HELLO_DAY_REFRESHES,
            )

    def _refresh_hello_day(self, payload: dict[str, Any]) -> None:
        """Reload one changed finalized day, and retry it on a later Hello if it fails.

        The version is remembered as seen *before* the request, so two Hellos in
        a row cannot start two identical fetches. A failed fetch forgets it
        again, otherwise a single network blip would hide that day until the
        Server happened to change its version.
        """
        if self._refresh_finalized_day(payload):
            return
        work_date = str(payload.get("workDate") or "")
        if not work_date:
            return
        with self._server_state_lock:
            seen = getattr(self, "_seen_final_day_versions", None)
            if seen is not None:
                seen.pop(work_date, None)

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
        opened_session = session is not None and session.is_open and session.attendance_id
        if opened_session:
            # The hub is the fast path: it says a session opened, and the tray
            # must not wait for the once-a-minute /state poll to say "working
            # remote". One immediate refresh turns the push into authoritative
            # attendance (banner, clock-in flag, presence authorization).
            threading.Thread(
                target=self._refresh_capture_authority,
                name="TrackerSessionOpenedRefresh",
                daemon=True,
            ).start()
        close_reason = None
        if session is not None and session.close_reason:
            close_reason = session.close_reason
        elif closed_session is not None and closed_session.close_reason:
            close_reason = closed_session.close_reason
        if clockout_attendance_id is not None and was_capturing:
            threading.Thread(
                target=self._confirm_remote_clockout,
                args=(clockout_attendance_id, was_capturing, close_reason),
                name="TrackerClockoutConfirmation",
                daemon=True,
            ).start()

    def _confirm_remote_clockout(
        self,
        attendance_id: str,
        was_capturing: bool,
        close_reason: str | None = None,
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

        message, title = self._clockout_notification(close_reason)
        self._on_notification(message, title)

    def _clockout_notification(
        self,
        close_reason: str | None,
        close_source: str | None = None,
    ) -> tuple[str, str]:
        """FR-17.5: an automatic close gets its own wording, not the mobile one.

        ``closeReason`` also says *who* ended the session (2026-12-02 contract),
        so a project switch and an admin override are no longer reported as a
        mobile clock-out the employee never made. ``closeSource`` refines it
        once more: ``autoClockOut`` from ``shift_end`` is the work day ending,
        not a dropped connection.
        """
        source = close_source
        if source is None and self._closed_at_shift_end(close_reason):
            # The window the Desktop follows is the second witness.
            source = "shift_end"
        if _is_shift_end_source(source):
            # Remembered so the generic "outside your shift" toast does not
            # repeat the same news a moment later.
            self._shift_end_announced_monotonic = time.monotonic()
        return clockout_message(close_reason, source, self.config.language)

    def _closed_at_shift_end(self, close_reason: str | None) -> bool:
        """True when an automatic close landed on the end of the work window.

        ``SessionClosed`` and the attendance reconciliation are two threads
        racing for the same announcement; only one of them carries
        ``closeSource``. The window the Desktop is already following is the
        second witness, so the employee does not get the outage wording for a
        normal 17:00 end depending on which thread spoke first.
        """
        if not _is_auto_clockout(close_reason):
            return False
        bounds = getattr(self, "_shift_window_bounds", None)
        if not bounds or bounds[1] is None:
            return False
        try:
            return abs((datetime.now(timezone.utc) - bounds[1]).total_seconds()) <= 600
        except TypeError:  # naive Server timestamp: not comparable, stay silent
            return False

    def _on_signalr_session_closed(self, closed: TrackerSessionClosed) -> None:
        """Say why recording stopped, the moment the Server says it (P2-1).

        ``SessionChanged`` (null) is what stops the tracker; this event carries
        the reason. It arrives right after ``SessionChanged``, so the two paths
        share ``_clockout_notifications_seen`` and only the first one speaks.
        """
        attendance_id = str(closed.attendance_id or "").strip()
        if not attendance_id:
            return
        with self._server_state_lock:
            already_announced = attendance_id in self._clockout_notifications_seen
            if not already_announced:
                self._clockout_notifications_seen.add(attendance_id)
        logger.info(
            "Server closed remote session %s (reason=%s, source=%s).",
            attendance_id,
            closed.close_reason or "unknown",
            closed.close_source or "unknown",
        )
        # The Server knows exactly when the session ended. Without it the row
        # keeps a NULL clock-out, and the window builder skips a closed session
        # with no end — so the session vanished from the day's worked total.
        try:
            if self.db.set_remote_work_session_checkout(attendance_id, closed.clock_out_utc):
                logger.info(
                    "Recorded the Server clock-out for session %s at %s.",
                    attendance_id,
                    closed.clock_out_utc,
                )
        except Exception as exc:
            logger.warning("Could not record the clock-out for session %s: %s", attendance_id, exc)
        if already_announced:
            return
        message, title = self._clockout_notification(closed.close_reason, closed.close_source)
        self._on_notification(message, title)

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
                tracker_allowed=True,
            )
            att_id = str(session.attendance_id)
            day_off = self._scheduled_day_off()
            with self._server_state_lock:
                already_notified = att_id in self._notified_remote_active_ids
                if not already_notified:
                    self._notified_remote_active_ids.add(att_id)
                    if day_off:
                        self._notified_remote_overtime_ids.add(att_id)
            if not already_notified:
                project_label = self._hub_session_project_name(session)
                if day_off:
                    # No shift today: the Server books this session as
                    # remote overtime. Saying "working Remote" and later
                    # asking for a clock-in would both be wrong (D3/FR-12).
                    message, title = self._remote_overtime_notification(project_label)
                    self._on_notification(message, title)
                    dispatch_to_ui(
                        lambda: self._show_remote_overtime_banner(
                            self.config.language,
                            project_label,
                            att_id,
                            getattr(session, "check_in_utc", None),
                        )
                    )
                else:
                    self._on_notification(
                        t("notif_remote_active", self.config.language, project=project_label),
                        t("notif_remote_active_title", self.config.language),
                    )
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

    def _on_signalr_overtime_request_changed(self, decision: TrackerOvertimeDecision) -> None:
        """FR-17.7: announce the Server's approval or rejection, once per decision.

        The Server owns the decision; the Desktop only reports it. ``Pending``
        and any other status stay silent, so re-sending the same request does
        not turn into a notification.
        """
        status = (decision.status or "").strip().casefold()
        if status == "approved":
            key = (decision.request_id, "approved")
            message_key, title_key = "notif_overtime_approved", "notif_overtime_approved_title"
        elif status == "rejected":
            key = (decision.request_id, "rejected")
            message_key, title_key = "notif_overtime_rejected", "notif_overtime_rejected_title"
        else:
            return
        with self._server_state_lock:
            if key in self._notified_overtime_decisions:
                return
            self._notified_overtime_decisions.add(key)
        self._persist_notified_overtime_decisions()
        language = self.config.language
        self._on_notification(
            t(message_key, language, request_id=decision.request_id),
            t(title_key, language),
        )

    def _load_notified_overtime_decisions(self) -> set[tuple[str, str]]:
        """Read the decisions already announced on this machine.

        Without it, ``Hello.recentOvertimeDecisions`` would re-announce an old
        approval or rejection on every start, because the in-memory set dies
        with the process.
        """
        try:
            raw = self.db.get_setting(NOTIFIED_OVERTIME_DECISIONS_SETTING)
            payload = json.loads(raw) if raw else []
        except Exception:
            logger.debug("Could not read the announced overtime decisions.", exc_info=True)
            return set()
        decisions: set[tuple[str, str]] = set()
        if isinstance(payload, list):
            for item in payload:
                if isinstance(item, list) and len(item) == 2:
                    decisions.add((str(item[0]), str(item[1])))
        return decisions

    def _persist_notified_overtime_decisions(self) -> None:
        with self._server_state_lock:
            keys = list(self._notified_overtime_decisions)[-NOTIFIED_OVERTIME_DECISIONS_LIMIT:]
        try:
            self.db.set_setting(NOTIFIED_OVERTIME_DECISIONS_SETTING, json.dumps(keys))
        except Exception:
            logger.debug("Could not persist the announced overtime decisions.", exc_info=True)

    def _refresh_finalized_day(self, payload: dict[str, Any]) -> bool:
        api_client = self.api_client
        work_date_value = payload.get("workDate")
        if api_client is None or not isinstance(work_date_value, str):
            return False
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
                return False
            with self._server_state_lock:
                self._official_day_timelines[work_date_value] = timeline
            logger.info(
                "Loaded official Tracker timeline for %s (finalAtUtc=%s, resultVersion=%s).",
                work_date_value,
                timeline.final_at_utc,
                timeline.result_version,
            )
            return True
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
        return False

    def get_official_day_timeline(self, work_date: date) -> TrackerDayTimeline | None:
        """Return the most recently fetched authoritative timeline for a date."""
        with self._server_state_lock:
            return self._official_day_timelines.get(work_date.isoformat())

    # ------------------------------------------------------------------
    # Missing Clock-in banner / Remote Active banner (FR-04.3 & FR-05.1)
    # ------------------------------------------------------------------
    def _get_current_shift_id(self, snapshot: TrackerHelloData | None) -> str | None:
        """Derive a stable per-shift key from the authoritative Hello snapshot.

        The key labels the work day in the reminder, the opt-out record and the
        signal, so it must be the *local* work date. A shift that starts at
        midnight Cairo time starts at 22:00 UTC the day before, so taking the
        date straight off ``startUtc`` would label the day one day early — the
        Server's own ``shift.date`` (the local work date) wins, and the UTC
        value is only converted as a fallback.
        """
        if snapshot is None or snapshot.shift is None:
            return None
        shift = snapshot.shift
        shift_id = getattr(shift, "shift_id", None)
        if shift_id:
            return str(shift_id)
        work_date = getattr(shift, "date", None)
        if work_date:
            try:
                parsed_date = date.fromisoformat(str(work_date))
            except (TypeError, ValueError):
                parsed_date = None
            if parsed_date is not None:
                return parsed_date.isoformat()
        if shift.start_utc:
            try:
                parsed = datetime.fromisoformat(shift.start_utc.replace("Z", "+00:00"))
                if parsed.tzinfo is not None and parsed.utcoffset() is not None:
                    return parsed.astimezone().date().isoformat()
                return parsed.date().isoformat()
            except (TypeError, ValueError):
                pass
        return date.today().isoformat()

    def _on_mc_state_changed(
        self,
        old_state: MCState,
        new_state: MCState,
        context: dict,
    ) -> None:
        """React to a state transition; all UI work goes through dispatch_to_ui."""
        lang = self.config.language
        shift_id = context.get("shift_id") or ""
        project_name = context.get("project_name")
        attendance_id = context.get("attendance_id")
        logger.info(
            "MC State: %s -> %s (shift=%s, project=%s)",
            old_state.value,
            new_state.value,
            shift_id,
            project_name,
        )

        # The success banner describes a session that just ended. Close it
        # before any other state paints: the warning path reuses an existing
        # banner instead of replacing it, so a stale "You are now working
        # Remote" (with a duration that keeps ticking) would otherwise stay on
        # screen after a clock-out.
        if old_state in (MCState.REMOTE_ACTIVE, MCState.TRACKING) and new_state not in (
            MCState.REMOTE_ACTIVE,
            MCState.TRACKING,
        ):
            dispatch_to_ui(self._close_mc_banner)

        if new_state == MCState.MISSING_CLOCKIN_PROMPTED:
            auto_closed = bool(context.get("auto_closed"))
            auto_close_reason = context.get("auto_close_reason")
            auto_close_project_id = context.get("auto_close_project_id") or context.get("project_id")
            auto_close_project_name = context.get("auto_close_project_name") or project_name
            if self._mc_toast_shown_for_shift != shift_id:
                self._mc_toast_shown_for_shift = shift_id
                # An automatic close already told the employee what happened,
                # and "you opened TTS without clocking in" would describe it
                # wrongly. The banner is still raised below.
                if not auto_closed:
                    self._on_notification(
                        t("notif_missing_clockin", lang),
                        t("notif_missing_clockin_title", lang),
                    )
            dispatch_to_ui(
                lambda: self._show_missing_clockin_banner(
                    lang,
                    auto_close_project_name if auto_closed else project_name,
                    auto_closed=auto_closed,
                    close_reason=auto_close_reason,
                    previous_project_id=auto_close_project_id if auto_closed else None,
                )
            )
            dispatch_to_ui(self._refresh_server_menu)
            if shift_id and not self._mc_state_machine.signal_already_sent(shift_id):
                threading.Thread(
                    target=self._send_missing_clockin_signal,
                    args=(shift_id, context.get("project_id")),
                    name="MissingClockinSignal",
                    daemon=True,
                ).start()
        elif new_state == MCState.MISSING_CLOCKIN_OPTED_OUT:
            dispatch_to_ui(self._close_mc_banner)
            dispatch_to_ui(self._refresh_server_menu)
        elif new_state == MCState.MISSING_CLOCKIN_DISMISSED:
            # The employee closed the banner (break, meeting, lunch). Nothing
            # records without a Clock-in, so there is nothing to stop — the
            # prompt simply stays out of the way until they ask for it again.
            dispatch_to_ui(self._close_mc_banner)
            dispatch_to_ui(self._refresh_server_menu)
        elif new_state == MCState.REMOTE_ACTIVE:
            logger.info(
                "MC: REMOTE_ACTIVE started. Project=%s, AttendanceId=%s",
                project_name or "-",
                attendance_id,
            )
            dispatch_to_ui(
                lambda: self._show_remote_active_banner(lang, project_name, attendance_id)
            )
            # The Remote Active toast is already owned by
            # _sync_remote_work_snapshot(); emitting it here too would fire on
            # unrelated session-change events and duplicate the notification.
        elif new_state == MCState.NON_REMOTE_ACTIVE:
            # An attendance this Desktop does not record: an on-site or mission
            # clock-in (a remote session always records since decision 1a, so
            # ``Project.TrackerAllowed`` can no longer land here). The Server
            # counts the time, this Desktop does not. Nothing to announce and
            # nothing to ask — no green "working Remote" banner (whose clock
            # would tick over minutes that are never recorded) and no clock-in
            # prompt either. Closing is explicit because this state is also
            # reached from the Retry flow, where the warning banner is already on
            # screen and the guard above does not cover it.
            logger.info(
                "MC: NON_REMOTE_ACTIVE — attendance %s is not recorded here "
                "(tracker_allowed=%s): no banner.",
                attendance_id or "-",
                context.get("tracker_allowed"),
            )
            dispatch_to_ui(self._close_mc_banner)
            dispatch_to_ui(self._refresh_server_menu)
        elif new_state in (MCState.SHIFT_ENDED, MCState.IDLE, MCState.CLOCKED_OUT):
            dispatch_to_ui(self._close_mc_banner)
            dispatch_to_ui(self._refresh_server_menu)
            self._mc_toast_shown_for_shift = None

    def _show_missing_clockin_banner(
        self,
        lang: str,
        project_name: str | None,
        *,
        auto_closed: bool = False,
        close_reason: str | None = None,
        previous_project_id: str | None = None,
    ) -> None:
        """Create (or keep) the warning banner. Runs on the UI thread."""
        with self._mc_banner_lock:
            if self._mc_banner is not None:
                return
            try:
                root = get_ui_root()
                if root is None:
                    return
                use_auto_clockin = bool(
                    auto_closed and str(close_reason or "away").strip().casefold() != "quit"
                )
                self._mc_banner = MissingClockinBanner(
                    root,
                    lang=lang,
                    project_name=project_name,
                    auto_closed=auto_closed,
                    close_reason=close_reason,
                    previous_project_id=previous_project_id if use_auto_clockin else None,
                    load_clock_in_options=(
                        self._load_auto_clockin_options if use_auto_clockin else None
                    ),
                    on_clock_in=(
                        self._handle_auto_clockin_submit if use_auto_clockin else None
                    ),
                    away_minutes=max(1, AUTO_CLOCKOUT_GRACE_SECONDS // 60),
                    on_retry=self._handle_mc_retry,
                    on_opt_out=self._handle_mc_opt_out,
                    on_dismiss=self._handle_mc_dismiss,
                    on_hide=self._handle_mc_hide,
                )
            except Exception as exc:
                logger.exception("Could not show Missing Clock-in Banner: %s", exc)

    def _show_remote_active_banner(
        self,
        lang: str,
        project_name: str | None,
        attendance_id: str | None,
        *,
        overtime: bool = False,
    ) -> None:
        """Switch the banner to success mode (or create it). UI thread only."""
        with self._mc_banner_lock:
            info = self._mc_state_machine.remote_active_info
            started_at = info.started_at_utc if info else None
            # The banner counts the day, not this attendance: after a lunch
            # clock-out the hours already worked must still be there.
            tracker = getattr(self, "tracker", None)
            day_total = getattr(tracker, "today_total_seconds", None)
            day_total_provider = (
                (lambda: tracker.today_total_seconds)
                if tracker is not None and day_total is not None
                else None
            )
            try:
                if self._mc_banner is not None:
                    # A banner created in warning mode had no Hide callback.
                    self._mc_banner.set_on_hide(self._handle_mc_hide)
                    self._mc_banner.switch_to_remote_active(
                        project_name,
                        started_at,
                        lang,
                        day_total_provider=day_total_provider,
                        overtime=overtime,
                    )
                    return
                root = get_ui_root()
                if root is None:
                    return
                banner = MissingClockinBanner(
                    root,
                    lang=lang,
                    project_name=project_name,
                    on_hide=self._handle_mc_hide,
                )
                banner.switch_to_remote_active(
                    project_name,
                    started_at,
                    lang,
                    day_total_provider=day_total_provider,
                    overtime=overtime,
                )
                self._mc_banner = banner
            except Exception as exc:
                logger.exception("Could not show Remote Active Banner: %s", exc)

    def _show_remote_overtime_banner(
        self,
        lang: str,
        project_name: str | None,
        attendance_id: str,
        started_at_utc: str | None = None,
    ) -> None:
        """Show the live overtime banner on a day with no scheduled shift.

        The missing-clock-in state machine stays IDLE/SHIFT_ENDED on such a day
        (no window to be "inside" of), so its REMOTE_ACTIVE path never paints a
        banner. Without this call the employee would see a toast that vanishes
        and no persistent proof that the time is being counted as overtime.
        """
        self._remote_overtime_banner_attendance_id = attendance_id
        self._show_remote_active_banner(
            lang, project_name, attendance_id, overtime=True
        )
        # Keep the banner's own start time from the session when the state
        # machine did not record it (no REMOTE_ACTIVE transition on a day off).
        if started_at_utc:
            with self._mc_banner_lock:
                info = self._mc_state_machine.remote_active_info
                if info is None or info.attendance_id != attendance_id:
                    self._mc_state_machine.set_remote_active(
                        attendance_id, project_name, started_at_utc
                    )

    def _show_remote_overtime_closed_banner(
        self, lang: str, project_name: str | None
    ) -> None:
        """Leave the overtime result on screen until the employee returns.

        A toast is gone before they come back from a ten-minute absence; a
        persistent, read-only banner is how the "on return" surface is met
        without asking for an ordinary clock-in that does not apply.
        """
        with self._mc_banner_lock:
            try:
                root = get_ui_root()
                if root is None:
                    return
                banner = self._mc_banner
                if banner is None:
                    banner = MissingClockinBanner(
                        root,
                        lang=lang,
                        project_name=project_name,
                        on_hide=self._handle_mc_hide,
                    )
                    self._mc_banner = banner
                banner.switch_to_remote_overtime_closed(project_name, lang)
            except Exception as exc:
                logger.exception("Could not show Remote Overtime result banner: %s", exc)

    def _close_mc_banner(self) -> None:
        """Close the banner. Runs on the UI thread."""
        with self._mc_banner_lock:
            if self._mc_banner is not None:
                try:
                    self._mc_banner.close()
                except Exception:
                    logger.debug("Ignored exception on a best-effort path", exc_info=True)
                self._mc_banner = None

    def _handle_mc_retry(self) -> None:
        """Verify the Server attendance state after the employee clocks in."""
        api_client = self.api_client
        if api_client is None:
            return
        self._mc_state_machine.set_retry_pending()
        logger.info("MC: User clicked Retry. Fetching attendance state...")
        try:
            state = api_client.get_attendance_state()
        except TrackerReauthenticationRequired:
            logger.warning("MC: Retry requires re-authentication.")
            dispatch_to_ui(self._close_mc_banner)
            self._handle_relogin_required()
            return
        except TrackerApiError as exc:
            logger.warning("MC: Retry failed with a server/transport error: %s", exc.message)
            with self._server_state_lock:
                snapshot = self._server_snapshot
            self._mc_state_machine.mark_retry_failed()
            self._mc_state_machine.evaluate(
                shift_active=True,
                attendance_active=False,
                tracker_allowed=True,
                shift_id=self._get_current_shift_id(snapshot),
            )
            dispatch_to_ui(
                lambda: self._mc_banner.show_retry_failed("network")
                if self._mc_banner is not None
                else None
            )
            return

        if not state.attendance_active:
            logger.info("MC: Retry failed — still no active attendance.")
            with self._server_state_lock:
                snapshot = self._server_snapshot
            self._mc_state_machine.mark_retry_failed()
            self._mc_state_machine.evaluate(
                shift_active=True,
                attendance_active=False,
                tracker_allowed=True,
                shift_id=self._get_current_shift_id(snapshot),
            )
            dispatch_to_ui(
                lambda: self._mc_banner.show_retry_failed("no_clockin")
                if self._mc_banner is not None
                else None
            )
            return

        logger.info("MC: Retry succeeded. attendance_id=%s", state.attendance_id)
        self._refresh_capture_authority()

    def _handle_mc_opt_out(self) -> None:
        """Ask for confirmation before hiding the banner for this shift."""
        lang = self.config.language

        def on_confirmed() -> None:
            shift_id = self._mc_current_shift_id() or "unknown"
            self._mc_state_machine.set_opted_out(shift_id)
            logger.info("MC: Opt-out confirmed for shift_id=%s", shift_id)

        def on_cancelled() -> None:
            logger.info("MC: Opt-out cancelled.")

        show_opt_out_confirm_dialog_async(
            lang, on_confirmed=on_confirmed, on_cancelled=on_cancelled
        )

    def _handle_mc_dismiss(self) -> None:
        """Snooze the banner for 30 minutes without declining to record.

        The banner is topmost and borderless, so without this the only ways out
        were "opt out of recording" (wrong for a break) or killing the app.
        Dismissing only hides the prompt — and only for half an hour, so a ✕
        during a long meeting cannot hide the reminder for the whole shift.
        The tray menu keeps the flow reachable in the meantime, and a clock-in
        on the phone reopens the session banner.
        """
        with self._mc_banner_lock:
            self._mc_banner = None
        # "unknown" is the key the state machine treats as "this shift, whatever
        # its id turns out to be" — the snapshot may not be loaded yet.
        shift_id = self._mc_current_shift_id() or "unknown"
        self._mc_state_machine.set_dismissed(shift_id, snooze_minutes=SNOOZE_MINUTES)
        logger.info(
            "MC: Banner snoozed for %s minutes (shift_id=%s).", SNOOZE_MINUTES, shift_id
        )

    def _mc_current_shift_id(self) -> str | None:
        """Shift key used to scope an opt-out/dismissal to one shift."""
        with self._server_state_lock:
            snapshot = self._server_snapshot
        return self._get_current_shift_id(snapshot)

    def _handle_mc_reopen(self) -> None:
        """Bring the Missing Clock-in flow back after a dismiss or opt-out."""
        shift_id = self._mc_current_shift_id()
        self._mc_state_machine.reopen(shift_id)
        logger.info("MC: Flow reopened from the tray menu (shift_id=%s).", shift_id)

        lang = self.config.language
        with self._server_state_lock:
            snapshot = self._server_snapshot
        session = snapshot.session if snapshot is not None else None
        project_name = getattr(session, "project_name", None) if session is not None else None

        def _show_then_verify() -> None:
            self._show_missing_clockin_banner(lang, project_name)
            if self._mc_banner is not None:
                self._mc_banner.show_retry_pending()
            # Re-verify against the Server right away: if the employee already
            # clocked in on the phone, this turns the prompt into the Remote
            # Active banner instead of asking them to clock in again.
            threading.Thread(target=self._handle_mc_retry, daemon=True).start()

        dispatch_to_ui(_show_then_verify)

    def _handle_mc_hide(self) -> None:
        with self._mc_banner_lock:
            self._mc_banner = None
        logger.info("MC: Remote Active Banner hidden by user.")

    def _send_missing_clockin_signal(
        self, shift_id: str, project_id: str | None
    ) -> None:
        """POST the one-shot Missing Clock-in signal (FR-05.1, deployed).

        409 (already sent for this shift) is a success outcome; any other
        failure is logged and left to the banner's retry flow.
        """
        api_client = self.api_client
        if api_client is None:
            return
        session = self.api_client.session if api_client is not None else self.auth_session
        device_id = str(session.profile.device_id) if session is not None else None
        success = api_client.send_missing_clockin_signal(
            shift_id=shift_id,
            project_id=project_id,
            device_id=device_id,
            client_version=APP_VERSION,
        )
        if success:
            self._mc_state_machine.mark_signal_sent(shift_id)
            logger.info("MC: Mobile signal marked as sent for shift_id=%s", shift_id)

    # ------------------------------------------------------------------
    # Server capture eligibility (contract 3.2)
    # ------------------------------------------------------------------
    def _sync_missing_clockin_state(
        self,
        *,
        result: Any,
        hello_is_authoritative: bool,
        attendance_is_authoritative: bool,
        snapshot: TrackerHelloData | None,
        attendance_state: Any,
        remote_session_active: bool = False,
    ) -> None:
        """Feed fresh Server values into the missing clock-in state machine.

        An open session on the hub *is* a clock-in: the Server only ever sends
        the mobile remote session there, and it cannot be open without one. So
        the banner switches the moment ``SessionChanged`` arrives instead of
        waiting for the next ``/state`` poll to catch up.

        The two inputs answer different questions and must not be merged:
        ``/state`` (``result.attendance_active``) says *an* attendance is open —
        on-site, mission or remote, it answers ``CLOCKED_IN`` for all of them —
        while ``remote_session_active`` says that attendance is a **remote**
        one. Merging them is what painted "You are now working Remote" over an
        on-site clock-in, with no project name to show because an on-site
        session never reaches the hub.
        """
        if not hello_is_authoritative or not attendance_is_authoritative:
            return
        session = snapshot.session if snapshot is not None else None
        hub_session_open = bool(
            session is not None
            and getattr(session, "is_open", False)
            and getattr(session, "attendance_id", None)
        )
        state_attendance_id = str(getattr(attendance_state, "attendance_id", None) or "")
        # The hub session is the live truth for a remote clock-in. ``/state``
        # lags one poll behind, and preferring its id painted the *previous*
        # attendance on the banner (and in the logs) right after a new
        # clock-in — the 2026-12-14 log showed 187 on the session that was
        # actually 188. Fall back to ``/state`` only when the hub has no open
        # session (on-site, mission, or a closed remote session).
        attendance_id = (
            str(session.attendance_id) if hub_session_open else state_attendance_id
        )
        # Only the hub may claim a remote session; /state can only say that
        # something is open. The policy has already applied the remote-only
        # project verdict to this flag (DECISIONS §50b).
        attendance_active = bool(result.attendance_active)
        project_name = self._hub_session_project_name(session) if hub_session_open else None
        project_id = (
            str(session.project_id)
            if hub_session_open and getattr(session, "project_id", None)
            else None
        )
        # A clock-out leaves the shift window open with no attendance, which is
        # indistinguishable from "never clocked in" unless /state is read for
        # the closing time. Without this the employee who just clocked out is
        # asked to clock in again, and the Remote Active banner has no reason
        # to close.
        clock_out_at = getattr(attendance_state, "clock_out_at_utc", None) if attendance_state else None
        clocked_out = bool(
            not attendance_active
            and clock_out_at
            and self._local_date_of_utc(str(clock_out_at)) == datetime.now().date()
        )
        self._mc_state_machine.evaluate(
            shift_active=bool(result.shift_active),
            attendance_active=attendance_active,
            remote_session_active=bool(remote_session_active),
            tracker_allowed=bool(session.tracker_allowed) if session is not None else True,
            shift_id=self._get_current_shift_id(snapshot),
            attendance_id=attendance_id or None,
            project_name=project_name,
            project_id=project_id,
            # The session's own check-in, so the banner's Duration is the time
            # actually worked rather than the time since the banner was painted.
            started_at_utc=(
                getattr(session, "check_in_utc", None) if hub_session_open else None
            ),
            clocked_out=clocked_out,
            # Why the attendance closed decides whether the prompt may come
            # back: an automatic close leaves the shift running.
            close_reason=getattr(attendance_state, "close_reason", None) if attendance_state else None,
            closed_attendance_id=(
                str(getattr(attendance_state, "attendance_id", "") or "") or None
                if attendance_state is not None
                else None
            ),
        )

    def _hub_session_project_name(self, session: Any) -> str | None:
        """The open session's project name, with the project cache as fallback.

        ``projectName`` is nullable in the Server contract, and ``SessionChanged``
        does arrive without it: on 2026-12-07 the same hub announced attendance
        137 as "ai model" and then re-sent it with a null name, which the banner
        rendered as "Project: None". ``projectId`` is always present, and the
        projects cache already maps it to a name.
        """
        name = _clean_project_name(getattr(session, "project_name", None))
        if name:
            return name
        project_id = getattr(session, "project_id", None)
        if not isinstance(project_id, (str, int)) or isinstance(project_id, bool):
            return None
        project_id = str(project_id).strip()
        if not project_id:
            return None
        try:
            row = self.db.get_project_by_remote_id(project_id)
        except Exception:
            logger.debug(
                "Could not resolve project %s from the cache.", project_id, exc_info=True
            )
            return None
        cached = _clean_project_name((row or {}).get("name"))
        return cached or None

    def _scheduled_day_off(self) -> bool:
        """True when the Server has confirmed today has no scheduled shift.

        A remote session on such a day is booked as remote overtime, not as an
        ordinary clock-in (D3 / FR-12). Both the open-session and the clock-out
        wording depend on this, so the answer is read from the same authoritative
        values the eligibility poll uses — never from local weekday guesses.
        """
        with self._server_state_lock:
            snapshot = getattr(self, "_server_snapshot", None)
            plans = getattr(self, "_remote_plans", ()) or ()
        if snapshot is None:
            return False
        return is_scheduled_day_off(snapshot.shift, plans, datetime.now(timezone.utc))

    def _remote_overtime_notification(
        self,
        project_name: str | None,
        *,
        closed: bool = False,
    ) -> tuple[str, str]:
        """Wording for a no-shift remote session (open or just closed)."""
        lang = self.config.language
        project_label = str(project_name or "").strip() or t("menu_project_none", lang)
        if closed:
            return (
                t("notif_remote_overtime_clockout", lang, project=project_label),
                t("notif_remote_overtime_clockout_title", lang),
            )
        return (
            t("notif_remote_overtime_active", lang, project=project_label),
            t("notif_remote_overtime_active_title", lang),
        )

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
            log_throttled(
                logger,
                logging.WARNING,
                "eligibility_refresh",
                "Could not refresh attendance/overtime eligibility "
                "(status=%s, code=%s): %s",
                exc.status_code,
                exc.code,
                exc.message,
            )
            # A transient outage (network error / 429 / 5xx) must not revoke
            # capture authority instantly: keep the last authoritative state
            # until it ages out or a definitive error arrives.
            with self._server_state_lock:
                if not exc.is_temporary or self._attendance_state is None:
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

    def _reconcile_closed_remote_session(
        self,
        attendance_state: Any,
        snapshot: TrackerHelloData | None,
    ) -> bool:
        """End a remote session the Server has already closed.

        ``GET /api/Attendance/state`` is the authoritative answer for "is this
        attendance still open", and it reports the closing time when it is not.
        The hub is the fast path, but a ``SessionChanged`` for a clock-out is not
        guaranteed, so a stale open session there must not keep the Desktop
        recording — the employee would see "working remote" and a running timer
        while the Server counts nothing.

        Only a clock-out that provably belongs to the open session closes it:
        a matching ``attendanceId``, or (when the Server omits the id) a
        clock-out that happened after the session started. An unreachable or
        stale ``/state`` never reaches this method, so a remote session that
        legitimately spans days is untouched.
        """
        if attendance_state is None or bool(getattr(attendance_state, "attendance_active", False)):
            return False
        clock_out_at = getattr(attendance_state, "clock_out_at_utc", None)
        if not clock_out_at:
            return False
        hub_session = getattr(snapshot, "session", None) if snapshot is not None else None
        if not (
            hub_session is not None
            and getattr(hub_session, "is_open", False)
            and getattr(hub_session, "attendance_id", None)
        ):
            return False

        closed_id = getattr(attendance_state, "attendance_id", None)
        if closed_id:
            if str(closed_id) != str(hub_session.attendance_id):
                return False
        else:
            clock_out = self._parse_utc_or_none(clock_out_at)
            check_in = self._parse_utc_or_none(getattr(hub_session, "check_in_utc", None))
            if clock_out is None or check_in is None or clock_out < check_in:
                return False

        logger.info(
            "Server attendance %s is closed (clockOutAtUtc=%s, reason=%s); "
            "ending the remote session the hub still reported as open.",
            closed_id or hub_session.attendance_id,
            clock_out_at,
            getattr(attendance_state, "close_reason", None),
        )
        with self._server_state_lock:
            if self._server_snapshot is None:
                return False
            self._server_snapshot = replace(self._server_snapshot, session=None)
        # Clearing the snapshot is what stops capture; this also flushes the
        # Segments of the finished session and clears the stored snapshot.
        self._sync_remote_work_snapshot(None, "state_reconcile")
        return True

    @staticmethod
    def _parse_utc_or_none(value: Any) -> datetime | None:
        """Parse a Server UTC timestamp, returning ``None`` when unusable."""
        if not isinstance(value, str) or not value.strip():
            return None
        text = value.strip()
        if text.endswith(("Z", "z")):
            text = text[:-1] + "+00:00"
        try:
            parsed = datetime.fromisoformat(text)
        except ValueError:
            return None
        if parsed.tzinfo is None or parsed.utcoffset() is None:
            return None
        return parsed.astimezone(timezone.utc)

    def _refresh_employee_name(self, api_client: Any) -> None:
        """Cache the employee's real name for the tray; never fails the Hello load.

        The login reply carries the handle and the email, not the name, so the
        tray showed ``e2e.remote`` (E2E finding F2, 2026-12-11). One read per
        sign-in is enough — the name does not change while the app runs — and a
        Server that does not answer it (or an older build without the route)
        leaves the handle in place, which is exactly what the tray showed before.

        The name is kept with the employee id it belongs to: a sign-in as
        somebody else on the same device reads it again instead of showing the
        previous employee's name.
        """
        user_id = getattr(getattr(api_client, "session", None), "user_id", None)
        with self._server_state_lock:
            if self._employee_display_name and self._employee_name_user_id == user_id:
                return
        try:
            name = api_client.get_employee_display_name()
        except Exception as exc:
            log_throttled(
                logger,
                logging.INFO,
                "tts_employee_name",
                "Could not load the employee name: %s",
                exc,
            )
            return
        if not name:
            return
        with self._server_state_lock:
            self._employee_display_name = name
            self._employee_name_user_id = user_id
        logger.info("Employee name loaded: %s", name)
        self._on_server_state_change()

    def _refresh_remote_plans(self, api_client: Any) -> None:
        """Cache the per-project attendance plans; never fails the Hello load.

        The plans only refine *when* the remote work day is. If the endpoint is
        missing or fails, the Desktop keeps the Server's single shift, which is
        what it used before this existed.
        """
        try:
            plans = tuple(api_client.get_my_attendance_plans())
        except Exception as exc:
            log_throttled(
                logger,
                logging.INFO,
                "tts_attendance_plans",
                "Could not load the attendance plans: %s",
                exc,
            )
            return
        with self._server_state_lock:
            self._remote_plans = plans

    def _log_shift_window(
        self,
        start: datetime | None,
        end: datetime | None,
        *,
        remote_plans: Any = (),
        snapshot: Any = None,
    ) -> None:
        """Report the resolved work-day window once per change.

        The missing clock-in banner is gated on this window, so when it is wrong
        the only visible symptom is a banner that never appears — with nothing
        in the log to say why. On 2026-12-07 a 21:30-17:00 night shift was read
        as "no shift" for a whole afternoon and the log said nothing. The line
        carries the three inputs that decide it: the plans count, the plan's
        source, and the date on ``Hello.shift`` (which the Server has been known
        to answer stale, or null).
        """
        shift_date = str(getattr(getattr(snapshot, "shift", None), "date", None) or "") or "null"
        #: The window the Desktop is following right now, kept for the clock-out
        #: wording: a close that lands on the window's end is a shift end even
        #: when the Server's ``closeSource`` did not reach this code path.
        self._shift_window_bounds = (start, end)
        key = (
            start.isoformat() if start else None,
            end.isoformat() if end else None,
            len(tuple(remote_plans or ())),
            shift_date,
        )
        if key == getattr(self, "_logged_shift_window", None):
            return
        self._logged_shift_window = key
        source = "plan" if remote_plans else "hello.shift"
        if start is None or end is None:
            logger.info(
                "Shift window: none (plans=%d, source=%s, hello_shift_date=%s) — "
                "no missing clock-in banner until a window is known.",
                key[2],
                source,
                shift_date,
            )
            return
        logger.info(
            "Shift window: %s -> %s local (plans=%d, source=%s, hello_shift_date=%s)",
            start.astimezone().strftime("%Y-%m-%d %H:%M"),
            end.astimezone().strftime("%Y-%m-%d %H:%M"),
            key[2],
            source,
            shift_date,
        )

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
            remote_plans = getattr(self, "_remote_plans", ())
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
            # A temporary failure ("offline") or an in-flight refresh
            # ("loading") says nothing about the employee's settings, so the
            # last good answer keeps applying until it ages out. Requiring
            # "ready" turned one timeout, 429 or 5xx into ten minutes of
            # unrecorded work — until the next Hello, 600 s away (INT-017).
            # Only a revoked device stops them immediately.
            and load_state != "reauth_required"
            and settings_received is not None
            and now_monotonic - settings_received <= HELLO_REFRESH_SECONDS * 1.5
        )
        if hello_is_authoritative and snapshot:
            # The work day is the employee's own plan for the project, not the
            # Server's single employee-wide shift: on an account that also holds
            # an on-site project, ``Hello.shift`` answers with *that* project's
            # hours (09:30-17:30 while the plan runs 14:00-17:00), and the
            # Desktop would ask for a clock-in before the work day began.
            start, end = resolve_shift_window(
                snapshot.shift,
                remote_plans,
                datetime.now(timezone.utc),
            )
        else:
            start, end = (None, None)
        self._log_shift_window(start, end, remote_plans=remote_plans, snapshot=snapshot)
        # A clock-out on the phone is authoritative on /state. The hub normally
        # announces it too, but the Server does not always publish
        # SessionChanged at a clock-out, and a missed push used to leave the
        # Desktop saying "working remote" (and recording) until the next Hello.
        # Reconcile first, so this evaluation already sees the closed session.
        if attendance_is_authoritative:
            self._reconcile_closed_remote_session(attendance_state, snapshot)
            with self._server_state_lock:
                snapshot = self._server_snapshot
        # The hub only ever carries the mobile remote session, so a non-null
        # open session here is the remote-only rule. It does not depend on
        # /state: that endpoint answers CLOCKED_IN for on-site and mission
        # sessions too, and it may be unreachable while the session stays open.
        hub_session = getattr(snapshot, "session", None) if snapshot is not None else None
        remote_session_active = bool(
            hub_session is not None
            and getattr(hub_session, "is_open", False)
            and getattr(hub_session, "attendance_id", None)
        )
        # The employee's plan for today is *not* a recording condition (INT-006,
        # 2026-12-09). An employee planned on site who clocks in remotely on the
        # same project is accepted by the Server, which sends
        # ``trackerAllowed: true`` for that session — and the Server's flag is
        # the whole permission. Filtering on the plan here refused exactly the
        # session the Server had just authorized, so the Desktop stayed silent
        # while the employee believed their time was being counted.
        # "Offline" is the Desktop's own observation: no successful /state or
        # Hello within the cutoff, and no live hub. A connected hub counts as
        # reachable because it is the same Server over the same token.
        last_contact = max(attendance_received or 0.0, hello_received or 0.0)
        server_reachable = bool(
            getattr(self, "_signalr_status", "disconnected") == "connected"
            or (
                last_contact > 0
                and now_monotonic - last_contact <= OFFLINE_CAPTURE_CUTOFF_SECONDS
            )
        )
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
            remote_session_active=remote_session_active,
            server_reachable=server_reachable,
            tracker_allowed=getattr(
                self.tracker,
                "remote_session_collection_allowed",
                True,
            ),
        )
        result = policy.eligibility
        # Kept for the tray menu and the tooltip: one clear reason recording is
        # off ("no open Remote session", "tracking is off", ...) instead of a
        # status the employee has to interpret.
        self._capture_policy = policy
        # Only log on an actual eligibility change. Comparing against
        # tracker.server_eligible (which is capture_allowed, i.e. also gated by
        # pause / tracking settings) used to re-log the same line every poll.
        if (
            result.eligible != getattr(self, "_last_eligibility_logged", None)
            or result.reason != getattr(self, "_last_eligibility_reason", None)
        ):
            logger.info(
                "Server capture eligibility: eligible=%s reason=%s (shift=%s attendance=%s overtime=%s)",
                result.eligible,
                result.reason,
                result.shift_active,
                result.attendance_active,
                result.overtime_active,
            )
            self._last_eligibility_logged = result.eligible
            self._last_eligibility_reason = result.reason
        self.tracker.set_server_eligible(policy.capture_allowed)
        self.tracker.set_server_tracking_enabled(policy.tracking_enabled)
        self.tracker.set_server_app_tracking_enabled(policy.app_tracking_enabled)
        # The permission moving is a recording change even when no status string
        # moves: the shift ending, a clock-out on the phone or the device going
        # offline all leave the status at "Active". Redraw the icon here, or the
        # tray keeps a green badge on a session that stopped being counted.
        self._refresh_tray_icon()
        self._notify_shift_end(
            shift_end=end,
            capture_allowed=policy.capture_allowed,
            remote_session_active=remote_session_active,
            attendance_active=bool(getattr(attendance_state, "attendance_active", False)),
            overtime_active=bool(result.overtime_active),
        )
        self._notify_offline_capture_stop(
            remote_session_active=remote_session_active,
            tracking_enabled=policy.tracking_enabled,
            tracker_allowed=policy.tracker_allowed,
            server_reachable=server_reachable,
        )
        self._apply_attendance_clock(attendance_state, attendance_is_authoritative)
        self._notify_eligibility_transitions(
            hello_is_authoritative=hello_is_authoritative,
            attendance_is_authoritative=attendance_is_authoritative,
            result=result,
            attendance_state=attendance_state,
        )
        self._sync_missing_clockin_state(
            result=result,
            hello_is_authoritative=hello_is_authoritative,
            attendance_is_authoritative=attendance_is_authoritative,
            snapshot=snapshot,
            attendance_state=attendance_state,
            remote_session_active=remote_session_active,
        )
        return policy.capture_allowed

    def _notify_eligibility_transitions(
        self,
        *,
        hello_is_authoritative: bool,
        attendance_is_authoritative: bool,
        result: Any,
        attendance_state: Any,
    ) -> None:
        """Emit one-shot notifications for Outside Shift and Overtime status.

        The Missing Clock-in toast is owned by MissingClockinStateMachine so it
        is emitted exactly once per shift alongside the banner.
        """
        if hello_is_authoritative and attendance_is_authoritative:
            missing_clockin = bool(result.shift_active and not result.attendance_active)
            outside_shift = bool(
                not result.shift_active and not result.attendance_active and not result.overtime_active
            )
            with self._server_state_lock:
                self._missing_clockin_notified = missing_clockin
                should_notify_outside = (
                    outside_shift
                    and not self._outside_shift_notified
                    # "Work time is over" already said this, better.
                    and not self._shift_end_just_announced()
                )
                self._outside_shift_notified = outside_shift
            if should_notify_outside:
                self._on_notification(
                    t("notif_outside_shift", self.config.language),
                    t("notif_outside_shift_title", self.config.language),
                )

        if attendance_is_authoritative and attendance_state is not None:
            if getattr(attendance_state, "can_clock_in_with_overtime", False):
                ot_id = str(getattr(attendance_state, "overtime_request_id", None) or "active")
                with self._server_state_lock:
                    should_notify_ot = ot_id not in self._notified_overtime_ids
                    if should_notify_ot:
                        self._notified_overtime_ids.add(ot_id)
                if should_notify_ot:
                    self._on_notification(
                        t("notif_overtime_active", self.config.language, request_id=ot_id),
                        t("notif_overtime_active_title", self.config.language),
                    )

    def _notify_shift_end(
        self,
        *,
        shift_end: datetime | None,
        capture_allowed: bool,
        remote_session_active: bool,
        attendance_active: bool,
        overtime_active: bool = False,
    ) -> None:
        """Say once that the work day is over — and whether recording stopped.

        The employee asked for this in as many words (2026-12-10): *"when the
        work time ends, tell me the time is over — that it stopped recording"*.
        Until now the end of the shift was silent unless the Server happened to
        close the session, and when it did the wording blamed a lost connection
        (``closeReason=autoClockOut``) even though ``closeSource`` said
        ``shift_end``.

        It speaks only when it has something true to say:

        * inside a known shift window that has actually just ended — a Desktop
          started at 21:00 must not announce a 17:00 shift end as news;
        * while something is still open (capture, a hub session, an attendance),
          so an employee who clocked out at noon hears nothing at 17:00;
        * never during approved overtime, where the work day has not ended.
        """
        if shift_end is None or overtime_active:
            return
        now_utc = datetime.now(timezone.utc)
        if now_utc < shift_end:
            return
        # One poll interval late is fine; ten minutes late is not news.
        if now_utc - shift_end > timedelta(minutes=10):
            return
        if not (capture_allowed or remote_session_active or attendance_active):
            return
        key = shift_end.isoformat()
        if key == getattr(self, "_shift_end_announced_for", None):
            return
        self._shift_end_announced_for = key
        self._shift_end_announced_monotonic = time.monotonic()
        lang = self.config.language
        logger.info(
            "Work time is over (%s local); recording %s.",
            shift_end.astimezone().strftime("%H:%M"),
            "still running" if capture_allowed else "stopped",
        )
        self._on_notification(
            t("notif_shift_end_still_recording" if capture_allowed else "notif_shift_end", lang),
            t("notif_shift_end_title", lang),
        )

    def _shift_end_just_announced(self, within_seconds: float = 300) -> bool:
        """True when "your work time is over" was said moments ago."""
        announced = getattr(self, "_shift_end_announced_monotonic", None)
        return announced is not None and (time.monotonic() - announced) < within_seconds

    def _notify_offline_capture_stop(
        self,
        *,
        remote_session_active: bool,
        tracking_enabled: bool,
        tracker_allowed: bool,
        server_reachable: bool,
    ) -> None:
        """Tell the employee once when the offline cutoff stops recording.

        A device that has been offline for ten minutes stops on its own, but
        the session is still open and the Server cannot be reached to explain
        why the total froze — so the tray says it, once per outage.
        """
        stopped_by_offline = bool(
            remote_session_active
            and tracking_enabled
            and tracker_allowed
            and not server_reachable
        )
        with self._server_state_lock:
            should_notify = stopped_by_offline and not self._offline_capture_notified
            if should_notify:
                self._offline_capture_notified = True
            elif not stopped_by_offline:
                self._offline_capture_notified = False
        if not should_notify:
            return
        self._on_notification(
            t(
                "notif_offline_capture_stopped",
                self.config.language,
                minutes=OFFLINE_CAPTURE_CUTOFF_SECONDS // 60,
            ),
            t("notif_offline_capture_stopped_title", self.config.language),
        )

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
            # An unreachable or stale /state must not end a session the hub
            # still reports as open: a remote session can stay open for days,
            # and the Server counts what the client kept recording.
            if not self.tracker.remote_work_session_active:
                self.tracker.set_clocked_in(False)
            return

        was_clocked_in = self.tracker.clocked_in
        clocked_in = bool(getattr(attendance_state, "attendance_active", False))
        session_today = clocked_in
        if not clocked_in:
            clock_out_at = getattr(attendance_state, "clock_out_at_utc", None)
            att_id = getattr(attendance_state, "attendance_id", None)
            if att_id and clock_out_at:
                session_today = self._local_date_of_utc(clock_out_at) == datetime.now().date()
                if was_clocked_in:
                    att_key = str(att_id)
                    with self._server_state_lock:
                        already_seen = att_key in self._clockout_notifications_seen
                        if not already_seen:
                            self._clockout_notifications_seen.add(att_key)
                    if not already_seen:
                        message, title = self._clockout_notification(
                            getattr(attendance_state, "close_reason", None)
                        )
                        self._on_notification(message, title)
        self.tracker.set_clocked_in(clocked_in)
        self.tracker.set_session_today(session_today)
        if session_today and getattr(self, "_today_total_sync_stop_event", None) is not None:
            # The local database may be missing part of the day (reinstall,
            # repaired profile), so the Server's worked total fills the gap.
            self._maybe_sync_today_total()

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
    # Away clock-out (FR-08, desktop side)
    # ------------------------------------------------------------------
    def _start_away_watch(self) -> None:
        with self._server_state_lock:
            if self._away_watch_thread is not None and self._away_watch_thread.is_alive():
                return
            self._away_watch_stop_event.clear()
            self._away_watch_thread = threading.Thread(
                target=self._away_watch_worker,
                name="AwayClockOutWatch",
                daemon=True,
            )
            self._away_watch_thread.start()

    def _away_watch_worker(self) -> None:
        """Ask the guard every few seconds whether the employee is still here.

        Local only: one attribute read per tick. The network call happens once,
        when the grace period has actually passed.
        """
        while not self._away_watch_stop_event.wait(AWAY_WATCH_INTERVAL_SECONDS):
            try:
                self._evaluate_away_clockout()
            except Exception:
                logger.exception("Away clock-out watch failed; retrying on the next tick.")

    def _any_open_attendance(self) -> bool:
        """Is *any* attendance open on the Server — on site, mission or remote?

        The overtime rules need exactly this: a new overtime request opens a
        second attendance, so it must be refused while any session is open.
        That is the opposite of the clock-out path, which may only ever name the
        hub's own session (INT-001), so the two questions are answered by two
        different helpers on purpose.
        """
        with self._server_state_lock:
            state = self._attendance_state
            status = self._attendance_state_status
            received = self._attendance_state_received_monotonic
            snapshot = self._server_snapshot
        if (
            state is not None
            and status == "ready"
            and received is not None
            and time.monotonic() - received <= SERVER_AUTHORITY_MAX_AGE_SECONDS
        ):
            # A fresh answer is the authority in both directions. It used to be
            # consulted only when it said "open": a fresh "clocked out" then fell
            # through to the Hello snapshot, which goes stale on its own — a phone
            # clock-out arrives without a SessionChanged — and Start Overtime was
            # refused with "You are clocked in on "None"" (bug F8, E2E
            # 2026-12-11).
            return bool(getattr(state, "attendance_active", False))
        session = snapshot.session if snapshot is not None else None
        return bool(session is not None and getattr(session, "is_open", False))

    def _active_attendance(self) -> tuple[str | None, float | None]:
        """The attendance this Desktop may close on its own, and its start time.

        Only the hub's open session qualifies, and only when the project allows
        the tracker and this device is recording it. ``GET api/Attendance/state``
        answers ``CLOCKED_IN`` with an ``attendanceId`` for **any** open session
        — an on-site punch, a mission — so taking the id from there made the
        away guard and Quit close sessions this Desktop never recorded: a person
        working on site with the tracker running on a PC was clocked out after
        five minutes without input, on a locked screen, on sleep, or on update.
        A clock-out must therefore never name an id that did not come from the
        hub's own session.

        The second element is ``checkInUtc`` as a Unix wall timestamp, or
        ``None`` when the Server did not send it. The away guard needs it to
        cap OS idle time that predates the clock-in.
        """
        with self._server_state_lock:
            snapshot = self._server_snapshot
        session = snapshot.session if snapshot is not None else None
        if session is None or not getattr(session, "is_open", False):
            return None, None
        attendance_id = str(getattr(session, "attendance_id", None) or "")
        if not attendance_id:
            return None, None
        if not self.tracker.remote_work_session_active:
            return None, None
        if not self.tracker.remote_session_collection_allowed:
            return None, None
        started_epoch = epoch_from_utc(getattr(session, "check_in_utc", None))
        return attendance_id, (
            float(started_epoch) if started_epoch is not None else None
        )

    def _active_attendance_id(self) -> str | None:
        """The attendance this Desktop may close on its own (INT-001)."""
        return self._active_attendance()[0]

    def _record_auto_clockout_attempt(self, attendance_id: str) -> int:
        """Count a failed auto clock-out attempt for one attendance."""
        with self._server_state_lock:
            attempts = self._auto_clockout_attempts.get(attendance_id, 0) + 1
            self._auto_clockout_attempts[attendance_id] = attempts
        return attempts

    def _evaluate_away_clockout(self) -> None:
        """Close the attendance once the employee has been away long enough."""
        # Cheap gate first: outside a clock-in there is nothing to close, and
        # the watch must not query the database every five seconds all night.
        if not self.tracker.clocked_in:
            self._away_clockout_guard.reset()
            return

        # A call produces no keyboard or mouse input for as long as it lasts,
        # but the employee is at the machine. Clocking them out mid-meeting
        # would be the worst false positive this feature can produce.
        if self.tracker.is_meeting_active():
            self._away_clockout_guard.note_present()
            return

        attendance_id, attendance_started_wall = self._active_attendance()
        snapshot = AwaySnapshot(
            clocked_in=bool(self.tracker.clocked_in),
            attendance_id=attendance_id,
            idle_seconds=self.tracker.idle_seconds,
            workstation_locked=self.tracker.workstation_locked,
            now_wall=time.time(),
            attendance_started_wall=attendance_started_wall,
        )
        if not self._away_clockout_guard.observe(snapshot):
            return

        now_monotonic = time.monotonic()
        with self._server_state_lock:
            if self._auto_clockout_in_progress:
                self._away_clockout_guard.allow_retry()
                return
            if now_monotonic - self._auto_clockout_last_attempt < AUTO_CLOCKOUT_RETRY_SECONDS:
                # A failed attempt was made recently; wait out the backoff.
                self._away_clockout_guard.allow_retry()
                return
            self._auto_clockout_last_attempt = now_monotonic
            self._auto_clockout_in_progress = True

        away_seconds = int(self._away_clockout_guard.away_seconds)
        logger.info(
            "AwayClockOut: closing attendance %s after %ss away.",
            attendance_id,
            away_seconds,
        )
        threading.Thread(
            target=self._auto_clockout_worker,
            args=(str(attendance_id), away_seconds),
            name="AwayClockOut",
            daemon=True,
        ).start()

    def _auto_clockout_worker(self, attendance_id: str, away_seconds: int) -> None:
        """Flush -> clock out -> upload -> refresh. Same order as overtime."""
        lang = self.config.language
        api_client = self.api_client
        # Read the day-off answer while the open session and the plans are
        # still authoritative. After the clock-out the session is gone from
        # the hub, so this is the last reliable moment to know that the time
        # just worked is booked by the Server as remote overtime.
        overtime_close = self._scheduled_day_off()
        with self._server_state_lock:
            _ot_snapshot = self._server_snapshot
        overtime_project = self._hub_session_project_name(
            getattr(_ot_snapshot, "session", None)
        )
        prev_project_id, prev_project_name = self._active_session_project()
        try:
            if api_client is None:
                return
            try:
                numeric_attendance_id = int(attendance_id)
            except (TypeError, ValueError):
                logger.warning(
                    "AwayClockOut: attendance id %r is not numeric; cannot clock out.",
                    attendance_id,
                )
                return

            try:
                self._remote_collector.flush(int(time.time()), attendance_id)
            except Exception as exc:
                # Segments stay in the SQLite outbox; never discard them.
                logger.warning("Could not flush segments before the auto clock-out: %s", exc)

            try:
                # ``departure="break"`` is the product's own mapping for an idle
                # session (Phase 1: Break = Idle). It is also what keeps the
                # Server from rejecting an early clock-out with
                # EarlyReasonRequired — the Desktop cannot ask, the employee is
                # not there.
                result = api_client.clock_out_remote(
                    numeric_attendance_id,
                    reason=AUTO_CLOCKOUT_REASON,
                    departure="break",
                )
                if not result.success:
                    raise TrackerApiError(
                        200,
                        "clock_out_failed",
                        result.message or "The server did not confirm the clock-out.",
                    )
            except TrackerApiError as exc:
                logger.warning(
                    "AwayClockOut: clock-out rejected (%s): %s", exc.code, exc.message
                )
                with self._server_state_lock:
                    already_told = attendance_id in self._auto_clockout_failure_notified
                    if not already_told:
                        self._auto_clockout_failure_notified.add(attendance_id)
                if not already_told:
                    self._on_notification(
                        t("notif_auto_clockout_failed", lang),
                        t("notif_auto_clockout_title", lang),
                    )
                if not exc.is_temporary:
                    # Validation / 4xx: retrying the same body can never
                    # succeed and only spams the Server (2026-12-08 log:
                    # ~40 minutes of "One or more validation errors").
                    logger.warning(
                        "AwayClockOut: attendance %s rejected permanently (%s); not retrying.",
                        attendance_id,
                        exc.code,
                    )
                    return
                attempts = self._record_auto_clockout_attempt(attendance_id)
                if attempts < AUTO_CLOCKOUT_MAX_ATTEMPTS:
                    # Still away, still clocked in: let the backoff try again.
                    self._away_clockout_guard.allow_retry()
                else:
                    logger.warning(
                        "AwayClockOut: giving up on attendance %s after %d failed attempts.",
                        attendance_id,
                        attempts,
                    )
                return
            except Exception:
                logger.exception("AwayClockOut: unexpected failure during the clock-out.")
                attempts = self._record_auto_clockout_attempt(attendance_id)
                if attempts < AUTO_CLOCKOUT_MAX_ATTEMPTS:
                    self._away_clockout_guard.allow_retry()
                else:
                    logger.warning(
                        "AwayClockOut: giving up on attendance %s after %d failed attempts.",
                        attendance_id,
                        attempts,
                    )
                return

            # The Server confirmed it. Record the close as ours *before* the
            # next /state poll, so the prompt knows this was not the employee's
            # decision and the generic "mobile clock-out" toast stays silent.
            self._mc_state_machine.mark_auto_closed(
                attendance_id,
                project_id=prev_project_id,
                project_name=prev_project_name,
            )
            with self._server_state_lock:
                self._clockout_notifications_seen.add(attendance_id)
                self._auto_clockout_failure_notified.discard(attendance_id)
                self._auto_clockout_attempts.pop(attendance_id, None)
            logger.info(
                "AwayClockOut: attendance %s closed after %ss away.", attendance_id, away_seconds
            )
            if overtime_close:
                message, title = self._remote_overtime_notification(
                    overtime_project, closed=True
                )
                self._on_notification(message, title)
                dispatch_to_ui(
                    lambda: self._show_remote_overtime_closed_banner(lang, overtime_project)
                )
            else:
                self._on_notification(
                    t("notif_auto_clockout_away", lang, minutes=max(1, away_seconds // 60)),
                    t("notif_auto_clockout_title", lang),
                )

            try:
                if self._remote_uploader is not None:
                    self._remote_uploader.upload_pending(force=True)
            except Exception as exc:
                logger.warning("Could not upload segments after the auto clock-out: %s", exc)

            self._sync_remote_work_snapshot(None, "auto_clock_out")
            # Refreshing /state feeds the state machine, which raises the
            # "you are not clocked in" prompt for when the employee returns.
            self._refresh_capture_authority()
            self._on_server_state_change()
        finally:
            with self._server_state_lock:
                self._auto_clockout_in_progress = False

    def _filter_remote_tts_options(
        self,
        options: list[Any],
        plans: tuple[Any, ...] | list[Any] = (),
        now_utc: datetime | None = None,
    ) -> list[tuple[int, str]]:
        """Keep the projects that can be worked remotely today.

        A fixed ``remote`` work type is always included. A ``flexible`` plan is
        included when the employee's attendance plan marks today as remote
        (``flexibleWorkType`` or the weekly grid). An on-site or mission
        project is never offered in the banner. ``tracker_allowed`` is
        deliberately not checked (decision 1a, 2026-12-12).
        """
        now = now_utc or utc_now()
        eligible: list[tuple[int, str]] = []
        seen_ids: set[int] = set()
        for option in options:
            pid = int(option.project_id)
            if pid in seen_ids:
                continue
            work_type = str(getattr(option, "work_type", "") or "").strip().casefold()
            if work_type == "remote":
                pass  # always eligible
            elif work_type == "flexible":
                # A flexible plan is remote only when the plan says so today.
                plan = plan_for_project(plans, pid) if plans else None
                verdict = plan_remote_verdict(plan, now) if plan is not None else None
                if verdict is not True:
                    continue
            else:
                continue
            seen_ids.add(pid)
            eligible.append((pid, str(option.name)))
        return eligible

    def _load_auto_clockin_options(
        self,
        callback: Callable[[list[tuple[int, str]], str | None], None],
        apply_tts_filter: bool = True,
    ) -> None:
        """Fetch clock-in projects in the background.

        With ``apply_tts_filter=True`` only the projects whose work type is
        ``remote`` are returned — that is what the banner wants. The meeting
        prompts pass ``False``: the employee must see *every* project he is on
        in the meeting picker, because a meeting can belong to any of them,
        not only the remote ones.
        """
        lang = self.config.language
        api_client = self.api_client
        if api_client is None:
            dispatch_to_ui(lambda: callback([], t("remote_ot_not_signed_in", lang)))
            return

        def worker() -> None:
            try:
                options = api_client.get_clock_in_options()
                if apply_tts_filter:
                    plans = self._remote_plans_snapshot()
                    filtered = self._filter_remote_tts_options(options, plans)
                else:
                    filtered: list[tuple[int, str]] = []
                    seen_ids: set[int] = set()
                    for option in options:
                        try:
                            pid = int(option.project_id)
                        except (TypeError, ValueError):
                            continue
                        if pid in seen_ids:
                            continue
                        seen_ids.add(pid)
                        filtered.append((pid, str(option.name)))
                dispatch_to_ui(lambda: callback(filtered, None))
            except TrackerApiError as exc:
                msg = self._overtime_error_message(exc)
                dispatch_to_ui(lambda: callback([], msg))
            except Exception as exc:
                logger.warning("Could not load auto-clockout clock-in options: %s", exc)
                dispatch_to_ui(lambda: callback([], t("banner_retry_network_error", lang)))

        threading.Thread(
            target=worker,
            name="AutoClockInOptions",
            daemon=True,
        ).start()

    def _handle_auto_clockin_submit(
        self,
        project_id: int,
        report_error: Callable[[str], None],
        on_done: Callable[[], None],
    ) -> None:
        """Clock in remotely on the chosen (or continued) project."""
        lang = self.config.language
        api_client = self.api_client
        if api_client is None:
            dispatch_to_ui(lambda: report_error(t("remote_ot_not_signed_in", lang)))
            return

        def worker() -> None:
            try:
                result = api_client.clock_in_remote(int(project_id))
                if not result.success or not result.attendance_id:
                    raise TrackerApiError(
                        200,
                        "attendance.clock_in_blocked",
                        result.message or t("banner_clockin_failed", lang),
                    )
            except TrackerApiError as exc:
                msg = self._overtime_error_message(exc)
                dispatch_to_ui(lambda: report_error(msg))
                return
            except Exception as exc:
                logger.exception("Unexpected failure during auto-clockout re-clock-in.")
                dispatch_to_ui(
                    lambda: report_error(t("banner_clockin_failed", lang))
                )
                return

            self._mc_state_machine.clear_auto_closed()
            self._refresh_capture_authority()
            self._start_server_request(load_hello=False)
            self._on_server_state_change()
            dispatch_to_ui(on_done)

        threading.Thread(
            target=worker,
            name="AutoClockInSubmit",
            daemon=True,
        ).start()

    # ------------------------------------------------------------------
    # Today total (Server-backed floor)
    # ------------------------------------------------------------------
    def _start_today_total_sync(self) -> None:
        if self.api_client is None:
            return
        with self._server_state_lock:
            if self._today_total_sync_thread is not None and self._today_total_sync_thread.is_alive():
                return
            self._today_total_sync_stop_event.clear()
            self._today_total_sync_thread = threading.Thread(
                target=self._today_total_sync_worker,
                args=(),
                name="TrackerTodayTotalSync",
                daemon=True,
            )
            self._today_total_sync_thread.start()

    def _today_total_sync_worker(self) -> None:
        while not self._today_total_sync_stop_event.wait(TODAY_TOTAL_SYNC_SECONDS):
            self._maybe_sync_today_total()

    def _maybe_sync_today_total(self, force: bool = False) -> None:
        """Refresh the Server's worked total for today when it is worth a call.

        Only an attendance day has a total to show, and the figure only matters
        while the local database may be missing part of the day. The call is
        rate limited so the eligibility poll (every minute) and clock events do
        not turn into a stream of dashboard requests.
        """
        if self.api_client is None:
            return
        if not self.tracker.session_today:
            return
        now_monotonic = time.monotonic()
        today = self.tracker.current_date
        with self._server_state_lock:
            if self._today_total_sync_in_progress:
                return
            last = self._today_total_sync_last_monotonic
            if last and (now_monotonic - last) < TODAY_TOTAL_SYNC_MIN_GAP_SECONDS:
                return
            if (
                not force
                and self._today_total_sync_day == today
                and last
                and (now_monotonic - last) < TODAY_TOTAL_SYNC_SECONDS
            ):
                return
            self._today_total_sync_in_progress = True
        threading.Thread(
            target=self._today_total_sync_once,
            args=(),
            name="TrackerTodayTotalFetch",
            daemon=True,
        ).start()

    def _today_total_sync_once(self) -> None:
        api_client = self.api_client
        today = self.tracker.current_date
        try:
            if api_client is None:
                return
            # Older / stubbed clients may not expose the dashboard endpoint;
            # the tray total then simply stays local.
            fetch = getattr(api_client, "get_client_dashboard", None)
            if fetch is None:
                return
            dashboard = fetch(today)
            seconds = _server_worked_seconds_for_day(dashboard, today)
            if seconds is None:
                logger.debug("Server today total is unavailable for %s.", today.isoformat())
            else:
                self.tracker.set_server_today_worked_seconds(seconds, today)
                logger.debug("Server today total for %s: %ds.", today.isoformat(), seconds)
            # Same payload, same day: the busiest app travels with the total so
            # the two tray lines never describe different scopes.
            self.tracker.set_server_today_top_app(_server_top_app_for_day(dashboard, today), today)
        except TrackerReauthenticationRequired as exc:
            logger.warning("Today total needs sign-in again: %s", exc.code)
        except TrackerApiError as exc:
            log_throttled(
                logger,
                logging.WARNING,
                "today_total_sync",
                "Could not read the Server today total (status=%s, code=%s): %s",
                exc.status_code,
                exc.code,
                exc.message,
            )
        except RuntimeError as exc:
            # The tracker command bus is shutting down (app exit); the total
            # cannot be applied any more and nothing needs reporting.
            logger.debug("Today total was not applied: %s", exc)
        except Exception:
            logger.exception("Unexpected failure reading the Server today total.")
        finally:
            with self._server_state_lock:
                self._today_total_sync_in_progress = False
                self._today_total_sync_last_monotonic = time.monotonic()
                self._today_total_sync_day = today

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

    def _start_device_claim_refresh(self) -> None:
        """Refresh the access token once so it carries the device claim.

        The Server's no-contact auto clock-out only closes sessions whose token
        carries ``tracker_device_id``. A token issued before that rule has none,
        and the client only refreshes after a 401 — which a long-lived token may
        never produce. One forced refresh per install closes that gap; the flag
        is persisted so a restart does not repeat it (the token endpoint is rate
        limited per company).
        """
        api_client = self.api_client
        if api_client is None:
            return
        try:
            if self.db.get_setting(DEVICE_CLAIM_REFRESHED_SETTING) == "1":
                return
        except Exception:
            logger.debug("Could not read the device-claim flag.", exc_info=True)
            return

        def worker() -> None:
            client = self.api_client
            if client is None:
                return
            try:
                client.refresh_access_token(force=True)
            except TrackerReauthenticationRequired:
                logger.warning(
                    "Device-claim refresh needs a new sign-in; the claim stays absent."
                )
                return
            except Exception as exc:
                # Best effort: a failure just leaves the claim absent, which is
                # exactly the state we were already in.
                logger.warning("Could not refresh the access token for the device claim: %s", exc)
                return
            try:
                self.db.set_setting(DEVICE_CLAIM_REFRESHED_SETTING, "1")
            except Exception:
                logger.debug("Could not persist the device-claim flag.", exc_info=True)
            logger.info("Access token refreshed so it carries the device claim.")

        threading.Thread(
            target=worker, name="DeviceClaimRefresh", daemon=True
        ).start()

    def _remote_sync_worker(self) -> None:
        assert self._remote_uploader is not None
        self._remote_uploader.reset_stale()
        while not self._remote_sync_stop_event.wait(REMOTE_SYNC_INTERVAL_SECONDS):
            self._remote_sync_once()

    def _update_remote_sync_status(self, failed: bool) -> None:
        """Update sync failure state, notify once on failure, and refresh the tray menu on change."""
        with self._server_state_lock:
            previous = self._remote_sync_failed
            self._remote_sync_failed = failed
        if failed and not previous:
            self._on_notification(
                t("notif_sync_failed", self.config.language),
                t("notif_sync_failed_title", self.config.language),
            )
        if failed != previous:
            self._refresh_server_menu()

    def _remote_sync_once(self, *, force: bool = False) -> None:
        assert self._remote_uploader is not None
        try:
            with self._server_state_lock:
                snapshot = self._server_snapshot
                load_state = self._server_load_state
            settings = snapshot.settings if snapshot else None
            if not force and (load_state != "ready" or settings is None):
                return
            if load_state == "ready" and settings is not None and settings.tracking_enabled:
                session = self.db.get_active_remote_work_session()
                now_epoch = int(time.time())
                if session is not None:
                    if self.tracker.capture_allowed:
                        self._remote_collector.collect(now_epoch, session)
                else:
                    self._remote_collector.flush(now_epoch)
            # Even with tracking disabled, drain already-held items so the
            # Server can return its final tracking_disabled disposition.
            self._remote_uploader.upload_pending(force=force)
            failed = self._remote_uploader.last_upload_failed or self.db.has_failed_remote_outbox()
            self._update_remote_sync_status(failed)
        except Exception as exc:
            logger.warning("Remote Work synchronization cycle failed: %s", exc)
            self._update_remote_sync_status(True)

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
                failed = self._remote_uploader.last_upload_failed or self.db.has_failed_remote_outbox()
                self._update_remote_sync_status(failed)
        except Exception as exc:
            logger.warning("Could not flush Remote Work Segments: %s", exc)
            self._update_remote_sync_status(True)

    def _on_signalr_settings_changed(self, settings: TrackerServerSettings) -> None:
        with self._server_state_lock:
            if self._server_snapshot is None:
                self._server_snapshot = TrackerHelloData(None, settings, None, (), None)
            else:
                self._server_snapshot = replace(self._server_snapshot, settings=settings)
            self._settings_received_monotonic = time.monotonic()
        self._apply_server_settings(settings)
        self._evaluate_capture_eligibility()

    def _on_signalr_relogin_required(self, reason: str | None) -> None:
        logger.info("The TTS server requested device reauthentication: %s", reason or "no reason provided")
        self._handle_relogin_required(reason)

    def _on_signalr_status_changed(self, status: str) -> None:
        should_notify_lost = False
        with self._server_state_lock:
            previous_status = self._signalr_status
            self._signalr_status = status
            if status == "reauth_required":
                self._server_load_state = "reauth_required"
            elif status == "connected":
                self._was_connected_to_server = True
                self._connection_lost_notified = False
            elif status == "disconnected" and previous_status == "connected" and not self._connection_lost_notified:
                self._connection_lost_notified = True
                should_notify_lost = True
        if should_notify_lost:
            self._on_notification(
                t("notif_connection_lost", self.config.language),
                t("notif_connection_lost_title", self.config.language),
            )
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
                self._was_connected_to_server = True
                self._connection_lost_notified = False
                if loaded_hello:
                    self._hello_received_monotonic = time.monotonic()
                    self._settings_received_monotonic = time.monotonic()
            self._apply_server_settings(snapshot.settings)
            if load_hello:
                self._refresh_remote_plans(api_client)
                self._refresh_employee_name(api_client)
            # The same Hello news the hub path announces: with the hub down (or
            # before it reconnects) this HTTP Hello is the only place a closed
            # session or an overtime decision arrives (INT-037).
            had_active_session = bool(getattr(self, "_had_active_remote_session", False))
            self._sync_remote_work_snapshot(snapshot.session, "hello" if load_hello else "poll")
            if load_hello:
                self._report_last_closed_session_from_hello(snapshot, had_active_session)
                self._announce_overtime_decisions(snapshot.recent_overtime_decisions)
                self._apply_hello_days(snapshot.days)
                # The token may have been renewed since the run started (a
                # degraded start, INT-007), so the account is re-read before any
                # queued row is released or sent (INT-015).
                self._apply_outbox_scope(api_client.session)
                # A Hello over HTTP is as good a proof as the hub's: release any
                # batch a 401/403 parked (INT-033).
                self._release_upload_holds()
            if load_hello and self.signalr_client is not None:
                self.signalr_client.start()
                self._start_server_fallback_polling()
        except TrackerReauthenticationRequired as exc:
            logger.warning("TTS device requires sign-in again: %s", exc.code)
            with self._server_state_lock:
                self._server_load_state = "reauth_required"
        except TrackerApiError as exc:
            log_throttled(
                logger,
                logging.WARNING,
                "tts_server_state_load",
                "Could not load TTS server state (status=%s, code=%s): %s",
                exc.status_code,
                exc.code,
                exc.message,
            )
            should_notify_lost = False
            with self._server_state_lock:
                self._server_load_state = "offline" if exc.is_temporary else "error"
                if exc.is_temporary and self._was_connected_to_server and not self._connection_lost_notified:
                    self._connection_lost_notified = True
                    should_notify_lost = True
            if should_notify_lost:
                self._on_notification(
                    t("notif_connection_lost", self.config.language),
                    t("notif_connection_lost_title", self.config.language),
                )
        except Exception:
            logger.exception("Unexpected failure while loading TTS server state.")
            with self._server_state_lock:
                self._server_load_state = "error"
        finally:
            with self._server_state_lock:
                self._server_request_in_progress = False
            self._on_server_state_change()
            self._evaluate_capture_eligibility()

    def _retry_remote_sync(self) -> None:
        """Manual sync retry triggered from the tray menu."""
        if self._remote_uploader is None:
            return
        threading.Thread(
            target=lambda: self._remote_sync_once(force=True),
            name="RemoteWorkSyncRetry",
            daemon=True,
        ).start()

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
        self._apply_outbox_scope(session)
        with self._reauth_lock:
            self._reauth_in_progress = False
        self._start_server_request(load_hello=True)

    def _on_notification(self, message: str, title: str) -> None:
        if self._icon:
            try:
                self._icon.notify(message, title)
            except Exception as exc:
                logger.warning("Notification error: %s", exc)

    # ------------------------------------------------------------------
    # Desktop Remote Overtime (FR-01.3 + automatic clock-out)
    # ------------------------------------------------------------------
    def _active_overtime(self) -> tuple[str, str] | None:
        """Return ``(attendance_id, overtime_request_id)`` from fresh Server state.

        Overtime is never inferred from local data: both an active attendance
        and a Server-owned overtime request id are required.
        """
        with self._server_state_lock:
            state = self._attendance_state
            status = self._attendance_state_status
            received = self._attendance_state_received_monotonic
            snapshot = self._server_snapshot
        is_fresh = (
            state is not None
            and status == "ready"
            and received is not None
            and time.monotonic() - received <= SERVER_AUTHORITY_MAX_AGE_SECONDS
        )
        if not is_fresh or state is None:
            return None
        if not state.attendance_active or not state.overtime_request_id:
            return None
        session = snapshot.session if snapshot is not None else None
        attendance_id = state.attendance_id or (
            str(session.attendance_id) if session is not None and session.is_open else None
        )
        if not attendance_id:
            return None
        return str(attendance_id), str(state.overtime_request_id)

    def _overtime_project_name(self) -> str:
        with self._server_state_lock:
            snapshot = self._server_snapshot
        session = snapshot.session if snapshot is not None else None
        if session is not None and session.project_name:
            return str(session.project_name)
        try:
            active_remote = self.db.get_active_remote_work_session()
            if active_remote and active_remote.get("project_name"):
                return str(active_remote["project_name"])
        except Exception:
            logger.debug("Could not read the active remote project label", exc_info=True)
        return t("menu_project_none", self.config.language)

    def _active_session_project(self) -> tuple[str | None, str | None]:
        """Return ``(project_id, project_name)`` of the session in progress.

        The fresh Server snapshot wins; the local Remote Work cache is the
        fallback used while the snapshot is still loading, so the project-change
        guard (FR-09.5) never silently allows a switch.
        """
        with self._server_state_lock:
            snapshot = self._server_snapshot
        session = snapshot.session if snapshot is not None else None
        if session is not None and session.is_open:
            return (
                str(session.project_id) if session.project_id is not None else None,
                str(session.project_name) if session.project_name else None,
            )
        try:
            active_remote = self.db.get_active_remote_work_session()
        except Exception:
            logger.debug("Could not read the active remote session", exc_info=True)
            active_remote = None
        if active_remote:
            project_id = active_remote.get("project_id")
            project_name = active_remote.get("project_name")
            return (
                str(project_id) if project_id is not None else None,
                str(project_name) if project_name else None,
            )
        return (None, None)

    def _overtime_error_message(self, exc: TrackerApiError) -> str:
        lang = self.config.language
        code = str(exc.code or "")
        translated = t(code, lang)
        if translated != code:
            return translated
        if code == "network_error" or exc.status_code is None:
            return t("overtime.network_error", lang)
        return t("overtime.generic", lang, code=code or "http_error", message=exc.message)

    def _remote_plans_snapshot(self) -> tuple[Any, ...]:
        """The cached per-project attendance plans (empty until the Server answers)."""
        with self._server_state_lock:
            return tuple(getattr(self, "_remote_plans", ()) or ())

    def _overtime_plans(self, api_client: Any) -> tuple[Any, ...]:
        """Plans for the overtime rules, fetched once while the cache is empty.

        The cache is refreshed with every Hello, so a failure here only means
        "hours unknown" for this dialog — never a blocked overtime request.
        """
        plans = self._remote_plans_snapshot()
        if plans:
            return plans
        try:
            plans = tuple(api_client.get_my_attendance_plans())
        except Exception as exc:
            logger.info("Could not load the attendance plans for the overtime rules: %s", exc)
            return ()
        with self._server_state_lock:
            self._remote_plans = plans
        return plans

    def _overtime_open_session_block(self) -> str | None:
        """Why an open session blocks a new overtime request, or ``None``.

        An overtime request opens a *new* attendance, so any session already
        open — on site, mission, remote or another overtime — has to be closed
        first (rule 1 of ``core/overtime_policy``). The Server would answer
        ``overtime.conflicting_attendance``; saying it before the employee
        picks a project and writes a reason is the whole point.
        """
        lang = self.config.language
        verdict = evaluate_overtime_request(
            now_utc=utc_now(),
            attendance_active=self._any_open_attendance(),
        )
        if verdict.allowed:
            return None
        _project_id, project_name = self._active_session_project()
        return t(
            "overtime.clocked_in_blocked",
            lang,
            project=project_name or t("menu_project_none", lang),
        )

    def _overtime_working_hours_block(self, option: Any, plans: Any) -> str | None:
        """Why ``option`` is inside its own working hours now, or ``None``.

        Overtime is the work done outside a project's schedule: at 15:00 on a
        13:00-17:00 project the employee is meant to clock in and work, not to
        file overtime for an hour the project already pays for.
        """
        plan = plan_for_project(plans, getattr(option, "project_id", None))
        window = working_window(plan, utc_now(), self.config.language)
        if window is None:
            return None
        name = str(getattr(option, "name", "") or "").strip() or str(option.project_id)
        return t(
            "overtime.working_hours_blocked",
            self.config.language,
            projects=f"{name} ({window.label})",
        )

    def _start_remote_overtime(self) -> None:
        """Fetch allowed projects off the UI thread, then open the dialog."""
        if self.tracker.remote_work_session_active:
            return
        lang = self.config.language
        if self.api_client is None or self.auth_session is None:
            show_info_dialog_async(
                t("remote_ot_error_title", lang),
                t("remote_ot_not_signed_in", lang),
                lang=lang,
                is_success=False,
            )
            return
        if self._active_overtime() is not None:
            show_info_dialog_async(
                t("remote_ot_error_title", lang),
                t("remote_ot_project_change_blocked", lang),
                lang=lang,
                is_success=False,
            )
            return
        # Rule 1 — "a session that is already open has to be closed first" — is
        # checked in the worker below, *after* it refreshes the attendance state.
        # It used to be checked here, on the menu click, against a state that
        # could be up to SERVER_AUTHORITY_MAX_AGE_SECONDS old: right after a
        # clock-out Start Overtime was refused with "You are clocked in on
        # "None"" until that cache aged out (bug F8, E2E 2026-12-11). A refresh
        # costs one request, so it cannot run on the tray thread.
        # A second click while the picker is being prepared would open a second
        # picker (and could file a second request). One flow at a time.
        with self._overtime_flow_lock:
            if self._overtime_dialog_opening or self._overtime_submit_in_progress:
                logger.debug("Ignoring a second overtime start while one is in flight.")
                return
            self._overtime_dialog_opening = True
        threading.Thread(
            target=self._prepare_remote_overtime_dialog,
            name="RemoteOvertimeOptions",
            daemon=True,
        ).start()

    def _finish_overtime_dialog_opening(self) -> None:
        with self._overtime_flow_lock:
            self._overtime_dialog_opening = False

    def _prepare_remote_overtime_dialog(self) -> None:
        try:
            self._prepare_remote_overtime_dialog_inner()
        finally:
            # The picker is on screen (or the flow failed); the submit guard now
            # covers the rest of the flow.
            self._finish_overtime_dialog_opening()

    def _prepare_remote_overtime_dialog_inner(self) -> None:
        api_client = self.api_client
        lang = self.config.language
        if api_client is None:
            return
        self._refresh_capture_authority()
        if self._active_overtime() is not None:
            show_info_dialog_async(
                t("remote_ot_error_title", lang),
                t("remote_ot_project_change_blocked", lang),
                lang=lang,
                is_success=False,
            )
            return
        clocked_in_block = self._overtime_open_session_block()
        if clocked_in_block is not None:
            show_info_dialog_async(
                t("overtime.not_available_title", lang),
                clocked_in_block,
                lang=lang,
                is_success=False,
            )
            return
        try:
            # Every project the Server offers is offered here (INT-006,
            # 2026-12-09). The old filter dropped on-site projects because a
            # remote-only Desktop could not record them — but a session the
            # Server authorizes with ``trackerAllowed`` is recorded whatever the
            # plan says, so an on-site project can now carry overtime too and
            # must be selectable. ``in_hours_projects`` below still drops the
            # projects that are inside their working hours right now.
            options = api_client.get_clock_in_options()
        except TrackerApiError as exc:
            logger.warning("Could not load remote clock-in options (%s): %s", exc.code, exc.message)
            show_info_dialog_async(
                t("remote_ot_error_title", lang),
                self._overtime_error_message(exc),
                lang=lang,
                is_success=False,
            )
            return
        except Exception as exc:
            logger.exception("Unexpected failure loading remote clock-in options.")
            show_info_dialog_async(
                t("remote_ot_error_title", lang),
                t("overtime.generic", lang, code="unexpected", message=str(exc)),
                lang=lang,
                is_success=False,
            )
            return

        if not options:
            # The Server offered no project at all. Say so instead of opening a
            # project picker with no project in it. (It used to be blamed on the
            # on-site work type; since 2026-12-09 an on-site project is a
            # legitimate overtime project, so the empty answer means exactly
            # what it says.)
            show_info_dialog_async(
                t("remote_ot_error_title", lang),
                t("overtime.no_project_available", lang),
                lang=lang,
                is_success=False,
            )
            return

        # Rule 2: overtime is the work done outside a project's schedule, so a
        # project that is inside its working hours right now is not an overtime
        # project at all — it is where the employee should clock in and work.
        plans = self._overtime_plans(api_client)
        now = utc_now()
        options, in_hours = in_hours_projects(plans, options, now, self.config.language)
        if in_hours:
            logger.info(
                "Overtime picker: %d project(s) inside their working hours now: %s",
                len(in_hours),
                ", ".join(in_hours),
            )
        # Rule 3: the Server accepts an overtime request only up to two hours
        # before a shift starts or after it ends. A project outside that window
        # used to be offered anyway and then refused on Start with
        # ``overtime.outside_window`` (bug F10, E2E 2026-12-11), so drop it
        # before the employee writes a reason for a request that cannot be filed.
        options, outside_window = outside_window_projects(
            plans, options, now, lang=self.config.language
        )
        if outside_window:
            logger.info(
                "Overtime picker: %d project(s) outside the before/after shift window: %s",
                len(outside_window),
                ", ".join(outside_window),
            )
        if not options:
            # Both rules can empty the list at once. The working-hours answer
            # comes first because it tells the employee to clock in and work —
            # the action they can actually take right now.
            def _fmt_projects(items: list[str]) -> str:
                if str(lang or "en").strip().lower().startswith("ar"):
                    return "\n".join(f"• {item}" for item in items)
                return ", ".join(items)

            if in_hours:
                message = t("overtime.working_hours_blocked", lang, projects=_fmt_projects(in_hours))
            else:
                hours = int(OVERTIME_WINDOW_MINUTES // 60)
                message = t(
                    "overtime.shift_window_blocked",
                    lang,
                    projects=_fmt_projects(outside_window),
                    before=hours,
                    after=hours,
                )
            show_info_dialog_async(
                t("overtime.not_available_title", lang), message, lang=lang, is_success=False
            )
            return

        pending_request_id: str | None = None
        with self._server_state_lock:
            state = self._attendance_state
        if state is not None and state.can_clock_in_with_overtime and state.overtime_request_id:
            pending_request_id = str(state.overtime_request_id)

        show_remote_overtime_dialog_async(
            options,
            self._handle_remote_overtime_start,
            pending_overtime_request_id=pending_request_id,
            lang=lang,
        )

    def _handle_remote_overtime_start(
        self,
        option: TrackerProjectOption,
        reason: str,
        pending_request_id: str | None,
        report_error: Callable[[str], None],
        close_dialog: Callable[[], None],
    ) -> None:
        """The dialog callback runs on the UI thread; do the work in a worker."""
        lang = self.config.language
        # Claimed on the UI thread, before the worker starts, so two clicks in
        # the same tick cannot both get through (POST overtime-requests and
        # POST WorkFromHome have no idempotency key).
        with self._overtime_flow_lock:
            if self._overtime_submit_in_progress:
                report_error(t("overtime.in_progress", lang))
                return
            self._overtime_submit_in_progress = True
        threading.Thread(
            target=self._remote_overtime_worker,
            args=(option, reason, pending_request_id, report_error, close_dialog),
            name="RemoteOvertimeStart",
            daemon=True,
        ).start()

    def _finish_overtime_submit(self) -> None:
        with self._overtime_flow_lock:
            self._overtime_submit_in_progress = False

    def _remote_overtime_worker(
        self,
        option: TrackerProjectOption,
        reason: str,
        pending_request_id: str | None,
        report_error: Callable[[str], None],
        close_dialog: Callable[[], None],
    ) -> None:
        try:
            self._remote_overtime_worker_inner(
                option, reason, pending_request_id, report_error, close_dialog
            )
        finally:
            self._finish_overtime_submit()

    def _remote_overtime_worker_inner(
        self,
        option: TrackerProjectOption,
        reason: str,
        pending_request_id: str | None,
        report_error: Callable[[str], None],
        close_dialog: Callable[[], None],
    ) -> None:
        api_client = self.api_client
        lang = self.config.language
        if api_client is None:
            report_error(t("remote_ot_not_signed_in", lang))
            return
        # FR-09.5: switching projects requires a Clock-out first. The Desktop has
        # no project switcher, so picking a different project here is the only
        # way a switch can be attempted during an active session — say so plainly
        # instead of letting the Server answer with a generic conflict.
        current_project_id, current_project_name = self._active_session_project()
        if current_project_id is not None and str(option.project_id) != current_project_id:
            message = t(
                "overtime.project_switch_blocked",
                lang,
                project=current_project_name or t("menu_project_none", lang),
            )
            self._on_notification(message, t("notif_project_switch_blocked_title", lang))
            report_error(message)
            return
        # Rules 1 and 2 are re-checked here, not only when the picker opened:
        # the dialog can sit on screen while the employee clocks in from the
        # phone or while their working day starts. This is the check the filed
        # request is actually judged by.
        clocked_in_block = self._overtime_open_session_block()
        if clocked_in_block is not None:
            report_error(clocked_in_block)
            return
        working_hours_block = self._overtime_working_hours_block(
            option, self._overtime_plans(api_client)
        )
        if working_hours_block is not None:
            logger.info(
                "Overtime refused locally: project %s is inside its working hours.",
                option.project_id,
            )
            report_error(working_hours_block)
            return
        try:
            if pending_request_id:
                # Recover from a network failure after the request was created:
                # reuse the existing request instead of creating a duplicate.
                overtime_request = TrackerOvertimeRequest(
                    request_id=int(pending_request_id),
                    category="",
                    status="",
                    reason=reason,
                    can_clock_in=True,
                    project_id=option.project_id,
                    work_type=option.work_type,
                )
            else:
                overtime_request = api_client.create_overtime_request(option.project_id, reason)
                if not overtime_request.can_clock_in:
                    raise TrackerApiError(
                        200,
                        "overtime.clock_in_blocked",
                        t("overtime.clock_in_blocked", lang),
                    )
            if _is_on_site_work_type(overtime_request.work_type or option.work_type):
                # No client-side refusal here (INT-006, 2026-12-09). It used to
                # block every on-site project, but the Server authorizes the
                # session itself and accepts a remote clock-in on an on-site
                # project — so the Server's answer, not this guess, decides.
                logger.info(
                    "Overtime clock-in on an on-site project (%s); the Server decides.",
                    overtime_request.work_type or option.work_type,
                )
            clock_in = api_client.clock_in_remote_overtime(
                option.project_id,
                overtime_request.request_id,
            )
            if not clock_in.success or not clock_in.attendance_id:
                # The Server refuses attendance on a project that stopped
                # accepting it. Report it as its own condition (not a generic
                # "blocked") and never retry: the next dialog open fetches a
                # fresh `clock-in/options`, which excludes archived projects.
                if str(clock_in.status or "") in CLOSED_PROJECT_STATUSES:
                    raise TrackerApiError(
                        200,
                        "overtime.project_closed",
                        clock_in.message
                        or t("overtime.project_closed", lang, project=option.name),
                    )
                raise TrackerApiError(
                    200,
                    "overtime.clock_in_blocked",
                    clock_in.message or t("overtime.clock_in_blocked", lang),
                )
        except TrackerApiError as exc:
            logger.warning("Remote overtime start failed (%s): %s", exc.code, exc.message)
            report_error(self._overtime_error_message(exc))
            return
        except (TypeError, ValueError) as exc:
            logger.warning("Invalid overtime request identifier: %s", exc)
            report_error(t("overtime.generic", lang, code="invalid_response", message=str(exc)))
            return
        except Exception as exc:
            logger.exception("Unexpected failure starting remote overtime.")
            report_error(t("overtime.generic", lang, code="unexpected", message=str(exc)))
            return

        # Act immediately: do not wait for SignalR or fallback polling.
        self._refresh_capture_authority()
        self._start_server_request(load_hello=False)
        self._on_notification(
            t("remote_ot_started", lang, project=option.name),
            t("remote_ot_success_title", lang),
        )
        self._on_server_state_change()
        close_dialog()

    def _stop_remote_overtime(self) -> None:
        active = self._active_overtime()
        if active is None:
            # No Server-side session: still drain any locally held segments.
            self._request_remote_flush()
            return
        threading.Thread(
            target=self._stop_overtime_worker,
            args=active,
            name="RemoteOvertimeStop",
            daemon=True,
        ).start()

    def _stop_overtime_worker(
        self,
        attendance_id: str,
        overtime_request_id: str,
        *,
        reason: str = "Stopped overtime from TTS Desktop",
        timeout: int | None = None,
    ) -> bool:
        """Flush -> clock out -> force upload -> refresh Server state.

        Returns ``True`` only when the Server confirmed the clock-out, so a
        caller that must not leave the session open (the quit path) can tell
        "closed" from "we tried". ``reason``/``timeout`` let that caller speak
        for itself instead of borrowing the menu wording and blocking forever.
        """
        lang = self.config.language
        api_client = self.api_client
        if api_client is None:
            self._on_notification(t("remote_ot_not_signed_in", lang), t("remote_ot_error_title", lang))
            return False

        try:
            self._remote_collector.flush(int(time.time()), str(attendance_id))
        except Exception as exc:
            # Local segments remain in the SQLite outbox; never discard them.
            logger.warning("Could not flush overtime segments before clock-out: %s", exc)

        try:
            try:
                numeric_attendance_id = int(attendance_id)
            except (TypeError, ValueError) as exc:
                raise TrackerApiError(
                    200,
                    "invalid_response",
                    f"Attendance id {attendance_id!r} is not numeric.",
                ) from exc
            result = api_client.clock_out_remote(
                numeric_attendance_id, reason=reason, timeout=timeout
            )
            if not result.success:
                raise TrackerApiError(
                    200,
                    "clock_out_failed",
                    result.message or "The server did not confirm the clock-out.",
                )
        except TrackerApiError as exc:
            logger.warning("Remote overtime clock-out failed (%s): %s", exc.code, exc.message)
            self._on_notification(self._overtime_error_message(exc), t("remote_ot_error_title", lang))
            self._refresh_capture_authority()
            self._on_server_state_change()
            return False
        except Exception:
            logger.exception("Unexpected failure during remote overtime clock-out.")
            self._on_notification(
                t("overtime.network_error", lang), t("remote_ot_error_title", lang)
            )
            self._refresh_capture_authority()
            self._on_server_state_change()
            return False

        # The clock-out is confirmed: drain every pending segment immediately so
        # the Employee Dashboard shows the overtime hours on its next refresh.
        try:
            if self._remote_uploader is not None:
                self._remote_uploader.upload_pending(force=True)
                failed = (
                    self._remote_uploader.last_upload_failed
                    or self.db.has_failed_remote_outbox()
                )
                self._update_remote_sync_status(failed)
        except Exception as exc:
            logger.warning("Could not upload overtime segments after clock-out: %s", exc)
            self._update_remote_sync_status(True)

        self._refresh_capture_authority()
        self._sync_remote_work_snapshot(None, "clock_out")
        clear_dashboard_cache()
        self._on_notification(
            t("remote_ot_stopped", lang),
            t("remote_ot_success_title", lang),
        )
        self._on_server_state_change()
        return True

    # ---------------------------------------------------------
    # Remote Meeting Project-Switching Flow
    # ---------------------------------------------------------
    def _meeting_clock_out_remote(self, attendance_id: str, reason: str) -> bool:
        """Flush and close the active remote session on the server."""
        api_client = self.api_client
        if api_client is None or not attendance_id:
            return False
        try:
            self._remote_collector.flush(int(time.time()), str(attendance_id))
        except Exception as exc:
            logger.warning("Could not flush segments before meeting clock-out: %s", exc)
        try:
            result = api_client.clock_out_remote(int(attendance_id), reason=reason)
            if not result.success:
                logger.warning("Meeting clock-out failed: %s", result.message)
                return False
        except Exception as exc:
            logger.warning("Meeting clock-out error: %s", exc)
            return False
        try:
            if self._remote_uploader is not None:
                self._remote_uploader.upload_pending(force=True)
        except Exception as exc:
            logger.warning("Upload after meeting clock-out failed: %s", exc)
        self._sync_remote_work_snapshot(None, "clock_out")
        self._refresh_capture_authority()
        clear_dashboard_cache()
        self._on_server_state_change()
        return True

    def _meeting_clock_in_remote(self, project_id: int, project_name: str | None) -> str | None:
        """Clock in remotely to ``project_id`` and return the new attendance_id."""
        api_client = self.api_client
        if api_client is None:
            return None
        try:
            result = api_client.clock_in_remote(int(project_id))
            if not result.success or result.attendance_id is None:
                logger.warning("Meeting clock-in failed: %s", result.message)
                return None
            new_att_id = str(result.attendance_id)
            try:
                session = api_client.get_current_session()
            except Exception:
                session = None
            if session is not None and session.is_open:
                self._sync_remote_work_snapshot(session, "desktop_meeting")
            else:
                self.tracker.set_remote_work_snapshot(
                    attendance_id=new_att_id,
                    project_id=str(project_id),
                    project_name=project_name,
                    active=True,
                    tracker_allowed=True,
                )
            self._refresh_capture_authority()
            clear_dashboard_cache()
            self._on_server_state_change()
            return new_att_id
        except Exception as exc:
            logger.warning("Meeting clock-in error: %s", exc)
            return None

    def _on_meeting_started(self, signal: MeetingSignal, start_ts: int) -> None:
        """Prompt remote employee whether the detected meeting is on the same or another project."""
        if not self.tracker.remote_work_session_active or self.api_client is None:
            return
        try:
            active_remote = self.db.get_active_remote_work_session()
        except Exception:
            active_remote = None
        if not active_remote:
            return

        orig_att_id = str(active_remote["attendance_id"])
        orig_pid = (
            int(active_remote["project_id"])
            if active_remote.get("project_id") is not None
            else None
        )
        orig_pname = str(active_remote.get("project_name") or "")

        with self._remote_meeting_lock:
            tracked = self._remote_meeting_state
            if tracked is not None and str(
                tracked.get("curr_attendance_id") or tracked.get("orig_attendance_id") or ""
            ) == orig_att_id:
                # A start for the session we are already tracking is the same
                # call coming back after a capture gap (the Server clocked
                # session 174 out and handed it straight back on 2026-12-13).
                # The employee was asked once already; asking again in the
                # middle of the call is what made the prompt feel broken. A new
                # attendance is a new call and is still asked about.
                logger.info(
                    "Meeting start ignored: attendance %s is already tracked for this call.",
                    orig_att_id,
                )
                return
            self._remote_meeting_state = {
                "mode": "same",
                "orig_attendance_id": orig_att_id,
                "orig_project_id": orig_pid,
                "orig_project_name": orig_pname,
                "curr_attendance_id": orig_att_id,
                "curr_project_id": orig_pid,
                "curr_project_name": orig_pname,
            }

        lang = self.config.language

        def _on_options(options: list[tuple[int, str]], _err: str | None) -> None:
            def _handle_choice(choice: str, new_pid: int | None, new_pname: str | None) -> None:
                # The Server needs the project picked here even when no clock
                # switch follows ("same" and "unlisted" both stay on the
                # covering remote session). Store it on the meeting session
                # recorded at this call's start: the Outbox then includes
                # meetingProjectId on the client-session item, and a late
                # answer re-sends the same clientSessionId with the new value.
                # "unlisted" stores null, so the field is omitted and the
                # Server uses the remote session's project.
                meeting_pid = (
                    new_pid if choice == "switch" else orig_pid if choice == "same" else None
                )
                try:
                    self.db.set_meeting_project_choice(
                        start_ts,
                        meeting_project_id=meeting_pid,
                        remote_project_id=orig_pid,
                    )
                except Exception as exc:
                    logger.warning("Could not record meeting project choice: %s", exc)

                def _worker() -> None:
                    if choice == "same":
                        return
                    if choice == "unlisted":
                        self.tracker.keep_meeting_watch_when_clocked_out = True
                        with self._remote_meeting_lock:
                            if self._remote_meeting_state is not None:
                                self._remote_meeting_state["mode"] = "unlisted"
                                self._remote_meeting_state["curr_attendance_id"] = None
                                self._remote_meeting_state["curr_project_id"] = None
                                self._remote_meeting_state["curr_project_name"] = None
                        self._meeting_clock_out_remote(
                            orig_att_id, "Meeting on unlisted project"
                        )
                        return
                    if choice == "switch" and new_pid is not None:
                        # The picker hides the active project, but a stale
                        # dialog, a duplicate option, or a direct callback
                        # must not be able to clock out and straight back in
                        # on the very same project: that is not a switch, it
                        # just manufactures a fresh attendance/session.
                        with self._remote_meeting_lock:
                            state = self._remote_meeting_state
                            active_pid = state.get("curr_project_id") if state else None
                        if (orig_pid is not None and str(new_pid) == str(orig_pid)) or (
                            active_pid is not None and str(new_pid) == str(active_pid)
                        ):
                            logger.info(
                                "Meeting switch ignored: project %s is already the active "
                                "remote project; no clock-out/clock-in.",
                                new_pid,
                            )
                            return
                        self._meeting_clock_out_remote(
                            orig_att_id,
                            f"Switching to meeting on project {new_pname or new_pid}",
                        )
                        new_att_id = self._meeting_clock_in_remote(new_pid, new_pname)
                        with self._remote_meeting_lock:
                            if self._remote_meeting_state is not None:
                                self._remote_meeting_state["mode"] = "switched"
                                self._remote_meeting_state["curr_attendance_id"] = new_att_id
                                self._remote_meeting_state["curr_project_id"] = new_pid
                                self._remote_meeting_state["curr_project_name"] = new_pname

                threading.Thread(target=_worker, daemon=True, name="MeetingStartSwitch").start()

            show_remote_meeting_start_dialog_async(
                orig_pname,
                options,
                _handle_choice,
                lang=lang,
                current_project_id=orig_pid,
            )

        # The meeting picker must offer every project the employee is on,
        # not only the ones workable from home today.
        self._load_auto_clockin_options(_on_options, apply_tts_filter=False)

    def _on_meeting_ended(self, signal: MeetingSignal | None, end_ts: int) -> None:
        """Prompt remote employee after meeting ends (120s timeout auto clocks out)."""
        self.tracker.keep_meeting_watch_when_clocked_out = False
        with self._remote_meeting_lock:
            state = self._remote_meeting_state
            self._remote_meeting_state = None
        if not state or self.api_client is None:
            return

        lang = self.config.language
        mode = str(state.get("mode") or "same")
        orig_pid = state.get("orig_project_id")
        orig_pname = state.get("orig_project_name")
        curr_att_id = state.get("curr_attendance_id")
        curr_pid = state.get("curr_project_id")
        curr_pname = state.get("curr_project_name")

        def _on_options(options: list[tuple[int, str]], _err: str | None) -> None:
            def _handle_end(action: str, chosen_pid: int | None, chosen_pname: str | None) -> None:
                def _worker() -> None:
                    if action == "keep_curr":
                        return
                    if action == "return_prev" and orig_pid is not None:
                        # "Return" is only meaningful when the meeting ran on
                        # a different project. A same-project pair would just
                        # close and reopen the same attendance for no reason.
                        if curr_pid is not None and str(orig_pid) == str(curr_pid):
                            logger.info(
                                "Meeting end ignored: project %s is already the active "
                                "remote project; no clock-out/clock-in.",
                                orig_pid,
                            )
                            return
                        if curr_att_id:
                            self._meeting_clock_out_remote(
                                str(curr_att_id),
                                f"Meeting ended, returning to project {orig_pname or orig_pid}",
                            )
                        self._meeting_clock_in_remote(int(orig_pid), orig_pname)
                        return
                    if action == "project" and chosen_pid is not None:
                        if (
                            mode != "unlisted"
                            and curr_pid is not None
                            and str(chosen_pid) == str(curr_pid)
                        ):
                            # Still clocked into that project — a clock-in
                            # here would be a duplicate, not a continuation.
                            return
                        if mode != "unlisted" and curr_att_id:
                            # The end picker can now be opened while still
                            # clocked in ("switched"/"same" modes): the switch
                            # must close the current attendance before the
                            # new one opens, exactly like the start picker.
                            self._meeting_clock_out_remote(
                                str(curr_att_id),
                                f"Meeting ended, switching to project "
                                f"{chosen_pname or chosen_pid}",
                            )
                        self._meeting_clock_in_remote(int(chosen_pid), chosen_pname)
                        return
                    if action == "clockout":
                        if mode != "unlisted" and curr_att_id:
                            self._meeting_clock_out_remote(
                                str(curr_att_id), "Meeting ended (clock-out)"
                            )

                threading.Thread(target=_worker, daemon=True, name="MeetingEndSwitch").start()

            show_remote_meeting_end_dialog_async(
                mode=mode,
                prev_project_name=orig_pname,
                curr_project_name=curr_pname,
                remote_projects=options,
                on_result=_handle_end,
                lang=lang,
                timeout_seconds=120,
                prev_project_id=orig_pid,
                curr_project_id=curr_pid,
            )

        # Same rule as the start prompt: the "which project will you continue
        # on" picker lists every project the employee is on.
        self._load_auto_clockin_options(_on_options, apply_tts_filter=False)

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
            # A palette change applies to the next window that opens, no restart.
            set_active_theme(getattr(new_config, "dashboard_theme", "light"))
            # Apply the persisted verbosity immediately (no restart needed).
            set_level(new_config.log_level)
            logging.getLogger(__name__).info("Settings saved; language=%s", new_config.language)
            # Update autostart registry key if changed
            set_autostart(new_config.autostart_enabled)

            self._on_tracker_state_change()
            if self._icon:
                self._icon.notify(t("notif_settings_saved", new_config.language), "BUSSMA_TTS")

        show_settings_dialog_async(
            self.config,
            on_save,
            db=self.db,
            # The Server-owned cadence is shown read-only in the dialog.
            server_presence_check_minutes=self.tracker.server_presence_check_minutes,
            # Projects are Server-owned: the dialog pulls the list with this
            # client and only caches it (BRD FR-16.10).
            api_client=self.api_client,
        )

    def _open_dashboard(self) -> None:
        try:
            open_dashboard(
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

    def _resolve_update_source(self) -> str:
        source = (getattr(self.config, "update_source_path", "") or "").strip()
        if not source:
            from time_tracker.core.config import DEFAULT_CONFIG
            source = DEFAULT_CONFIG.get("update_source_path", "")
        return str(source or "").strip()

    def _start_auto_update_watch(self) -> None:
        if not getattr(self.config, "auto_update_enabled", True):
            return
        if self._auto_update_thread is not None and self._auto_update_thread.is_alive():
            return
        self._auto_update_stop_event.clear()
        self._auto_update_thread = threading.Thread(
            target=self._auto_update_loop,
            name="AutoUpdateWatch",
            daemon=True,
        )
        self._auto_update_thread.start()

    def _auto_update_loop(self) -> None:
        # Wait briefly so startup authentication and initial UI settle first.
        if self._auto_update_stop_event.wait(30.0):
            return
        while not self._auto_update_stop_event.is_set():
            try:
                self._run_background_update_check()
            except Exception as exc:
                logger.warning("Background auto-update check error: %s", exc)
            if self._auto_update_stop_event.wait(1800.0):
                return

    def _run_background_update_check(self) -> None:
        if not getattr(self.config, "auto_update_enabled", True):
            return
        with self._update_in_progress_lock:
            if self._update_in_progress or self._quit_in_progress:
                return
        source = self._resolve_update_source()
        if not source:
            return
        info = check_for_update(
            source,
            APP_VERSION,
            required_publisher=getattr(self.config, "required_update_publisher", ""),
        )
        if info:
            self._on_update_available(info, is_manual=False)

    def _start_silent_auto_update(self, info: UpdateInfo) -> None:
        """Download, verify, silently install, and relaunch in the background."""
        with self._update_in_progress_lock:
            if self._update_in_progress or self._quit_in_progress:
                return
            self._update_in_progress = True

        def _worker() -> None:
            launched = False
            try:
                lang = self.config.language
                installer_path: Path | None = None
                is_temp_download = False

                if info.download_url:
                    dest_path = (
                        Path(tempfile.gettempdir())
                        / f"TimeTracker_Setup_{safe_version_slug(info.version)}_{uuid.uuid4().hex[:8]}.exe"
                    )
                    logger.info("Auto-updating to v%s: downloading installer...", info.version)
                    ok = download_installer(
                        download_url=info.download_url,
                        dest_path=dest_path,
                        expected_sha256=info.sha256,
                    )
                    if not ok:
                        logger.warning("Silent auto-update download failed for v%s.", info.version)
                        return
                    installer_path = dest_path
                    is_temp_download = True
                elif info.installer_path:
                    installer_path = info.installer_path

                if installer_path is None:
                    return

                launched = launch_installer(
                    installer_path,
                    info.sha256,
                    required_publisher=getattr(self.config, "required_update_publisher", ""),
                    prompt_after_install=False,
                    language=lang,
                    auto_relaunch=True,
                    cleanup_temp_installer=is_temp_download,
                )
                if not launched:
                    logger.warning("Silent auto-update failed to launch installer for v%s.", info.version)
                    if is_temp_download:
                        installer_path.unlink(missing_ok=True)
                    return

                logger.info("Silent auto-update launched installer for v%s; exiting for relaunch.", info.version)
                self._quit_for_update()
            except Exception as exc:
                logger.error("Silent auto-update failed for v%s: %s", info.version, exc)
            finally:
                if not launched:
                    with self._update_in_progress_lock:
                        self._update_in_progress = False

        threading.Thread(target=_worker, name="SilentAutoUpdate", daemon=True).start()

    def _quit_for_update(self) -> None:
        """Exit cleanly for an in-place update without clocking out on the server."""
        with self._server_state_lock:
            if self._quit_in_progress:
                return
            self._quit_in_progress = True
        self._finish_quit()

    def _check_update_manual(self) -> None:
        """Triggered when the user clicks 'Check for Updates' in tray menu."""
        lang = self.config.language
        if self._icon:
            try:
                self._icon.notify(t("update_checking", lang), "BUSSMA_TTS")
            except Exception:
                logger.debug("Ignored exception on a best-effort path", exc_info=True)

        def _worker() -> None:
            source = self._resolve_update_source()

            error_reason: list[str | None] = [None]

            def on_reject(reason: str) -> None:
                error_reason[0] = reason

            try:
                info = check_for_update(
                    source,
                    APP_VERSION,
                    on_reject=on_reject,
                    required_publisher=getattr(self.config, "required_update_publisher", ""),
                )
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
        """Install silently in the background, or prompt when triggered manually."""
        if not is_manual:
            if not getattr(self.config, "auto_update_enabled", True):
                if self.launch_mode == "autostart":
                    logger.info("Autostart launch: deferring the update offer for version %s.", info.version)
                    return
            else:
                self._start_silent_auto_update(info)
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

    def _apply_outbox_scope(self, session: TrackerAuthSession | None) -> None:
        """Tie queued Remote Work rows to the account signed in now (INT-015).

        Without it, signing out with unsent rows and signing in as somebody else
        on the same Windows profile uploaded A's events as B's time, and stored
        A's application names and break notes under B.

        Nothing is set until the employee id is actually known: a session that
        started on a stored profile while the network was down (INT-007) has no
        id yet, and guessing one would put rows under the wrong account.
        """
        if session is None:
            return
        tenant = getattr(getattr(session, "profile", None), "tenant", None)
        user_id = getattr(session, "user_id", None)
        if not isinstance(user_id, str) or not user_id.strip():
            return
        try:
            self.db.set_outbox_scope(
                tenant if isinstance(tenant, str) else None,
                user_id,
            )
        except Exception as exc:  # pragma: no cover - defensive
            logger.warning("Could not set the Remote Work Outbox account scope: %s", exc)

    def _logout_worker(self) -> None:
        session = self.api_client.session if self.api_client is not None else self.auth_session
        if session is None:
            return
        # Send what this account queued *before* its credentials go away: once
        # the device is revoked the rows can never be uploaded under it, and
        # they must never be uploaded under the next account either (INT-015).
        if self._remote_uploader is not None:
            try:
                self._remote_uploader.upload_pending(force=True)
            except Exception as exc:
                logger.warning("Could not flush queued Remote Work rows before sign-out: %s", exc)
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
        with self._server_state_lock:
            if self._quit_in_progress:
                return
            self._quit_in_progress = True
        if self._active_overtime() is not None and self.api_client is not None:
            lang = self.config.language
            answer = win32_message_box(
                t("remote_ot_quit_title", lang),
                t("remote_ot_quit_message", lang),
                0x04 | 0x20,
            )
            if answer != 6:  # IDNO: keep the application running.
                with self._server_state_lock:
                    self._quit_in_progress = False
                return
            threading.Thread(
                target=self._quit_after_overtime_stop,
                name="RemoteOvertimeQuit",
                daemon=True,
            ).start()
            return
        self._clock_out_before_quit()
        self._finish_quit()

    def _stop_tracker_for_quit(self) -> None:
        """Stop the tracker loop and close its open sessions before any network call.

        The quit path used to clock out on the network first. During an in-app
        update the installer terminated the process while that call was in
        flight, so ``tracker.stop()`` never ran: the meeting session stayed
        open in SQLite and the next start closed it as an orphan at its last
        heartbeat, splitting one call in two. Closing locally first makes the
        quit safe even when the process is killed mid-exit.
        """
        if self._tracker_stopped:
            return
        self._tracker_stopped = True
        try:
            self.tracker.stop()
        except Exception as exc:
            logger.warning("Quit: could not stop the tracker cleanly: %s", exc)

    def _clock_out_live_meeting_before_quit(self) -> None:
        """End a meeting the phone left open before the ordinary clock-out.

        A TTS-tracked meeting is the hub's current session, but it carries no
        ``isMeeting`` flag: after the local project-switch flow the hub can
        still name the remote session on the project, and a clock-out of that
        id closes the project while the meeting stays open on the phone. The
        Server owns the running meetings, so ask it directly and clock out the
        meeting's own ``attendanceId`` — the same call that ends a meeting
        from the call-ended prompt, just with the quit's bounded timeout.

        When the hub already points at the meeting, the ordinary quit path
        below closes that id, so no second call is made here.
        """
        if self._quit_meeting_checked or self.api_client is None:
            return
        self._quit_meeting_checked = True
        getter = getattr(self.api_client, "get_live_meeting", None)
        if not callable(getter):
            return
        try:
            meeting = getter(timeout=QUIT_CLOCKOUT_TIMEOUT_SECONDS)
        except Exception as exc:
            # A read failure must never hold the quit: the Server's own sweep
            # still closes an abandoned meeting.
            logger.warning("Quit: could not read the running meeting: %s", exc)
            return
        if meeting is None or not isinstance(getattr(meeting, "running", None), bool):
            return
        if not meeting.running:
            return
        raw_id = getattr(meeting, "attendance_id", None)
        try:
            meeting_id = int(raw_id)
        except (TypeError, ValueError):
            if raw_id is not None:
                logger.warning("Quit: meeting id %r is not numeric; not closing it.", raw_id)
            return
        if meeting_id <= 0:
            return
        attendance_id = str(meeting_id)
        if attendance_id in self._quit_closed_attendance_ids:
            return
        current_id = self._active_attendance_id()
        if current_id is not None and str(current_id) == attendance_id:
            return

        self._quit_closed_attendance_ids.add(attendance_id)
        try:
            self._remote_collector.flush(int(time.time()), attendance_id)
        except Exception as exc:
            logger.warning("Could not flush segments before the meeting quit clock-out: %s", exc)
        logger.info("Quit: closing meeting %s before exit.", attendance_id)
        try:
            result = self.api_client.clock_out_remote(
                meeting_id,
                reason=QUIT_CLOCKOUT_MEETING_REASON,
                clock_out_source=DESKTOP_QUIT_CLOCKOUT_SOURCE,
                timeout=QUIT_CLOCKOUT_TIMEOUT_SECONDS,
            )
        except Exception as exc:
            logger.warning(
                "Quit: meeting clock-out failed (%s): %s",
                getattr(exc, "code", type(exc).__name__),
                getattr(exc, "message", str(exc)),
            )
            return
        if not result.success:
            logger.warning(
                "Quit: the Server did not confirm the meeting clock-out: %s",
                result.message or "no reason given",
            )
            return
        self._record_quit_clockout(attendance_id)
        try:
            if self._remote_uploader is not None:
                self._remote_uploader.upload_pending(force=True)
        except Exception as exc:
            logger.warning("Quit: could not upload segments after the meeting clock-out: %s", exc)

    def _clock_out_before_quit(self) -> None:
        """Close the open attendance, then let the process go.

        Quitting used to leave the session open and hand it to the Server's
        FR-08 sweep, which closes a client's session after ten minutes without a
        request from it (five until 2026-12-09). The employee closed the
        application — that *is* the end of the session — so the Desktop says so
        now, exactly like the away guard does (``departure="break"``: nothing is
        charged, and the day is judged at the shift end if they never come
        back).

        Bounded on purpose: a quit may never hang on the network, so the call
        gets ``QUIT_CLOCKOUT_TIMEOUT_SECONDS`` and a failure is only logged. The
        Server's sweep still closes the session later in that case.

        The close is recorded as ours (``mark_auto_closed(reason="quit")``), so
        the next start explains it — "You were clocked out when TTS closed" and
        the way back to a clock-in — instead of looking like a finished day.
        """
        # Close local sessions first: an installer can kill this process while
        # the network clock-out below is still in flight.
        self._stop_tracker_for_quit()
        self._clock_out_live_meeting_before_quit()
        if self.api_client is None:
            return
        attendance_id = self._active_attendance_id()
        if not attendance_id or attendance_id in self._quit_closed_attendance_ids:
            return
        try:
            numeric_attendance_id = int(attendance_id)
        except (TypeError, ValueError):
            logger.warning(
                "Quit: attendance id %r is not numeric; not clocking out.", attendance_id
            )
            return
        try:
            self._remote_collector.flush(int(time.time()), attendance_id)
        except Exception as exc:
            # Segments stay in the SQLite outbox; never discard them.
            logger.warning("Could not flush segments before the quit clock-out: %s", exc)

        logger.info("Quit: closing attendance %s before exit.", attendance_id)
        try:
            result = self.api_client.clock_out_remote(
                numeric_attendance_id,
                reason=QUIT_CLOCKOUT_REASON,
                departure="break",
                clock_out_source=DESKTOP_QUIT_CLOCKOUT_SOURCE,
                timeout=QUIT_CLOCKOUT_TIMEOUT_SECONDS,
            )
        except Exception as exc:
            logger.warning(
                "Quit: clock-out failed (%s): %s",
                getattr(exc, "code", type(exc).__name__),
                getattr(exc, "message", str(exc)),
            )
            return
        if not result.success:
            logger.warning(
                "Quit: the Server did not confirm the clock-out: %s",
                result.message or "no reason given",
            )
            return

        self._record_quit_clockout(attendance_id)
        try:
            if self._remote_uploader is not None:
                self._remote_uploader.upload_pending(force=True)
        except Exception as exc:
            logger.warning("Quit: could not upload segments after the clock-out: %s", exc)

    def _record_quit_clockout(self, attendance_id: str) -> None:
        """Remember that *we* closed the session, so the next start explains it.

        Shared by both quit paths (plain quit and quit-during-overtime) so they
        cannot drift: the close is always ours, always ``reason="quit"``, and it
        always suppresses the Server's own clock-out notification for the same
        attendance.
        """
        self._mc_state_machine.mark_auto_closed(attendance_id, reason="quit")
        with self._server_state_lock:
            self._clockout_notifications_seen.add(attendance_id)
        logger.info("Quit: attendance %s closed; the next start will say so.", attendance_id)

    def _quit_after_overtime_stop(self) -> None:
        """Auto clock-out (with flush/upload) before closing the tray icon.

        Quitting during overtime takes the overtime stop's own clock-out, which
        is why it is handed the quit's reason and timeout: without them this
        branch closed the session while the Server still owed the "you were
        clocked out when TTS closed" record, and it could block the quit on a
        dead network. When that clock-out cannot be confirmed, the ordinary
        bounded quit clock-out gets one more try; ``_finish_quit`` runs either
        way.
        """
        closed = False
        try:
            # Local sessions close before the network stop below: the updater
            # can terminate this process mid-exit.
            self._stop_tracker_for_quit()
            self._clock_out_live_meeting_before_quit()
            active = self._active_overtime()
            if active is not None:
                # Same line the plain quit writes, so the log reads the same
                # whichever way the employee closed the app.
                logger.info("Quit: closing attendance %s before exit.", active[0])
                closed = self._stop_overtime_worker(
                    active[0],
                    active[1],
                    reason=QUIT_CLOCKOUT_REASON,
                    timeout=QUIT_CLOCKOUT_TIMEOUT_SECONDS,
                )
                if closed:
                    self._record_quit_clockout(active[0])
            if not closed:
                self._clock_out_before_quit()
        finally:
            self._finish_quit()

    def _finish_quit(self) -> None:
        self._server_poll_stop_event.set()
        self._away_watch_stop_event.set()
        self._auto_update_stop_event.set()
        self._stop_tracker_for_quit()
        # Release the cached SQLite handle (PERF-02) so the WAL is checkpointed
        # and the file is not left open while the process exits.
        try:
            self.db.close()
        except Exception:
            logger.debug("Ignored exception on a best-effort path", exc_info=True)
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
                if lparam == win32.WM_LBUTTONUP:
                    try:
                        self._show_status_summary()
                    except Exception as exc:
                        logger.warning("Error opening status summary on left-click: %s", exc)
                    return None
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
        # Start on the truth: until the first Server evaluation arrives nothing
        # is being recorded, and a green badge for those seconds would be a lie.
        self._current_icon_state = self._display_icon_state()
        initial_img = self._get_icon_image(self._current_icon_state)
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
        self._start_device_claim_refresh()
        self._start_eligibility_watch()
        self._start_remote_sync()
        self._start_today_total_sync()
        self._start_away_watch()
        self._start_auto_update_watch()
        if self.api_client is not None:
            self._start_server_request(load_hello=True)
        try:
            self._icon.run()
        finally:
            self._server_poll_stop_event.set()
            self._remote_sync_stop_event.set()
            self._eligibility_watch_stop_event.set()
            self._today_total_sync_stop_event.set()
            self._away_watch_stop_event.set()
            self._auto_update_stop_event.set()
            if self.signalr_client is not None:
                self.signalr_client.stop()
