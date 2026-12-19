"""Configuration manager for TimeTracker.

Handles loading, validating, and saving the configuration file located at
%LOCALAPPDATA%\\TimeTracker\\config.json. Official schedules and holidays are
server-owned; obsolete local schedule keys are removed when an old config loads.
"""

from __future__ import annotations

import json
import logging
import os
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

APP_VERSION = "2.0.6"
DEFAULT_UPDATE_SOURCE = "https://raw.githubusercontent.com/abdelrahmanaede-eng/TimeTracker-Updates/main/version.json"

#: Levels accepted by ``logging_setup`` / ``log_level`` in config.json.
LOG_LEVELS = ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL")
DEFAULT_LOG_LEVEL = "INFO"

#: Idle-threshold fallback used only when the Server settings snapshot is not
#: available yet (before the first ``Hello``). It mirrors the Server built-in
#: ``TrackerUserSettings.DefaultIdleThresholdSeconds`` = 180 s (3 min), so the
#: client can never disagree with the Server default. The Server value always
#: wins at runtime (``tracker.set_server_idle_threshold_seconds``).
DEFAULT_GRACE_PERIOD_SECONDS = 180
#: Pre-2026-12 default (5 min). The key was never user-editable, so a stored 300
#: is a stale default rather than a choice and is normalised on load.
LEGACY_GRACE_PERIOD_SECONDS = 300

#: How long a meeting must stay on screen before it is recorded. Ten seconds
#: is two ticks: the owner's complaint was that joining a call went unnoticed
#: for a whole minute ("معرفش ان انا دخلت علطول اخد وقت"). A meeting whose
#: microphone is already open needs only
#: :data:`meeting_detect.MIC_CONFIRMED_MIN_SECONDS`.
DEFAULT_MEETING_MIN_SECONDS = 10
#: How long the meeting may be unseen before it is closed. Three seconds:
#: on a 5 s tick, the first tick after the meeting closes ends the call
#: immediately (~0-5 s) instead of waiting 10-15 s. Alt-tabbing no longer
#: needs a long grace, because every visible window is inspected and an open
#: microphone keeps the call alive.
DEFAULT_MEETING_END_GRACE_SECONDS = 3

DEFAULT_DASHBOARD_THEME = "light"
DASHBOARD_THEMES: tuple[str, ...] = ("light", "dark", "warm")

DEFAULT_CONFIG: dict[str, Any] = {
    "grace_period_seconds": DEFAULT_GRACE_PERIOD_SECONDS,
    "tick_interval_seconds": 5,
    "autostart_enabled": True,
    "language": "en",
    "enable_notifications": False,
    #: Important tracker events (connection lost, sync failed, auto clock-out,
    #: session closed, ...) pop a normal in-app dialog the employee dismisses
    #: with OK / X. It replaces the Windows corner toast as the default alert;
    #: the toast stays opt-in behind ``enable_notifications``.
    "event_dialog_enabled": True,
    #: System-wide keyboard shortcuts (Ctrl+Alt+P pause/resume, Ctrl+Alt+D
    #: dashboard, Ctrl+Alt+S My Day). Registered with Win32 RegisterHotKey.
    "enable_hotkeys": True,
    "enable_stretch_reminder": True,
    "stretch_reminder_minutes": 120,
    "enable_auto_weekly_backup": True,
    "enable_app_tracking": True,
    #: Keep a short local label for the foreground browser tab (``chrome.exe ·
    #: YouTube``). Local only: it is never uploaded, and no URL is ever read.
    "enable_window_context": True,
    #: Recognise a real meeting (native client or browser tab) and record it as
    #: a meeting session. Local only: the Server never receives these sessions.
    "meeting_auto_detect": True,
    #: How long a meeting must stay on screen before it is recorded.
    "meeting_min_seconds": DEFAULT_MEETING_MIN_SECONDS,
    #: How long the meeting may be off screen before it is closed.
    "meeting_end_grace_seconds": DEFAULT_MEETING_END_GRACE_SECONDS,
    "enable_retention_cleanup": True,
    "retention_days": 90,
    "active_check_enabled": True,
    "active_check_interval_min": 3,
    #: Desktop override for the presence prompt. ``0`` = follow the
    #: organization's ``presenceCheckMinutes``; a positive value asks the
    #: employee sooner (never later, see ``tracker.presence_check_minutes``).
    "presence_check_override_min": 0,
    "update_source_path": DEFAULT_UPDATE_SOURCE,
    "auto_update_enabled": True,
    # SEC-02: when set, the updater requires a valid Authenticode signature
    # whose subject contains this publisher string. Empty = hash-only trust
    # (kept for the opt-in signing builds).
    "required_update_publisher": "",
    "enable_dashboard_server": True,
    "backup_keep_count": 8,
    "log_level": DEFAULT_LOG_LEVEL,
    # Dashboard palette chosen in Settings: light | dark | warm.
    "dashboard_theme": DEFAULT_DASHBOARD_THEME,
}


def normalize_dashboard_theme(value: Any) -> str:
    """Return a valid dashboard palette name, falling back to the default.

    Never raises: an unknown value in config.json must not stop the app from
    starting, the dashboard simply falls back to the default palette.
    """
    candidate = str(value or "").strip().lower()
    return candidate if candidate in DASHBOARD_THEMES else DEFAULT_DASHBOARD_THEME


def normalize_log_level(value: Any) -> str:
    """Return a valid logging level name, falling back to INFO.

    Accepts any case and the numeric forms Python allows (``10``, ``"20"``),
    and never raises: a typo in config.json must not stop the app from
    starting, it just loses the verbose output.
    """
    if isinstance(value, bool):
        return DEFAULT_LOG_LEVEL
    if isinstance(value, int):
        name = logging.getLevelName(value)
        if isinstance(name, str) and name in LOG_LEVELS:
            return name
        return DEFAULT_LOG_LEVEL
    text = str(value or "").strip().upper()
    if text.isdigit():
        return normalize_log_level(int(text))
    return text if text in LOG_LEVELS else DEFAULT_LOG_LEVEL


def get_app_dir() -> Path:
    """Return %LOCALAPPDATA%\\TimeTracker directory."""
    local_app_data = os.environ.get("LOCALAPPDATA")
    if local_app_data:
        base_dir = Path(local_app_data)
    else:
        base_dir = Path.home() / "AppData" / "Local"
    app_dir = base_dir / "TimeTracker"
    app_dir.mkdir(parents=True, exist_ok=True)
    return app_dir


def get_config_path() -> Path:
    """Return path to config.json."""
    return get_app_dir() / "config.json"


def get_opt_out_state_path() -> Path:
    """Path to opt_out_state.json — Missing Clock-in FR-04.3."""
    return get_app_dir() / "opt_out_state.json"


def get_missing_clockin_signal_path() -> Path:
    """Path to last_missing_clockin_signal.json — FR-05.1."""
    return get_app_dir() / "last_missing_clockin_signal.json"


def get_missing_clockin_dismissed_path() -> Path:
    """Path to missing_clockin_dismissed.json — hidden banner, still recording."""
    return get_app_dir() / "missing_clockin_dismissed.json"


def resolve_writable_dir(candidates: list[Path], fallback: Path) -> Path:
    """Return the first writable directory among ``candidates``.

    Used by the backups/reports/dashboard helpers to avoid duplicating the
    three-candidate write-test fallback loop (QUAL-04).
    """
    for directory in candidates:
        try:
            directory.mkdir(parents=True, exist_ok=True)
            test_file = directory / ".write_test"
            test_file.touch(exist_ok=True)
            test_file.unlink(missing_ok=True)
            return directory
        except (OSError, PermissionError):
            continue
    fallback.mkdir(parents=True, exist_ok=True)
    return fallback


@dataclass
class Config:
    grace_period_seconds: int = DEFAULT_GRACE_PERIOD_SECONDS
    tick_interval_seconds: int = 5
    autostart_enabled: bool = True
    language: str = "en"
    #: Windows corner toast notifications are off by default: the owner asked
    #: for a quiet desktop. Set true in config.json to opt back in; no UI toggle
    #: is exposed so a Settings save can never turn them back on by accident.
    enable_notifications: bool = False
    #: Show important tracker events as a normal in-app dialog (OK / X) instead
    #: of a Windows toast. On by default: the dialog is the replacement alert.
    event_dialog_enabled: bool = True
    #: System-wide keyboard shortcuts (Ctrl+Alt+P / Ctrl+Alt+D / Ctrl+Alt+S).
    enable_hotkeys: bool = True
    enable_stretch_reminder: bool = True
    stretch_reminder_minutes: int = 120
    enable_auto_weekly_backup: bool = True
    enable_app_tracking: bool = True
    #: Record a short local label for the foreground browser tab. Local only —
    #: the label is never part of an upload and no URL is ever read.
    enable_window_context: bool = True
    #: Detect a meeting (native client or browser tab) and record it locally.
    meeting_auto_detect: bool = True
    #: Seconds a meeting must stay on screen before it is recorded.
    meeting_min_seconds: int = DEFAULT_MEETING_MIN_SECONDS
    #: Seconds the meeting may be off screen before it is closed.
    meeting_end_grace_seconds: int = DEFAULT_MEETING_END_GRACE_SECONDS
    enable_retention_cleanup: bool = True
    retention_days: int = 90
    active_check_enabled: bool = True
    active_check_interval_min: int = 3
    #: Desktop override for the presence-check cadence. ``0`` means "follow the
    #: organization's ``presenceCheckMinutes``"; a positive value asks the
    #: employee *sooner* than that ceiling. It can never ask later, because the
    #: Server credits at most ``presenceCheckMinutes`` per confirmation.
    presence_check_override_min: int = 0
    update_source_path: str = DEFAULT_UPDATE_SOURCE
    auto_update_enabled: bool = True
    required_update_publisher: str = ""
    backup_keep_count: int = 8
    enable_dashboard_server: bool = True
    # Logging verbosity: DEBUG, INFO, WARNING, ERROR or CRITICAL (default INFO).
    log_level: str = DEFAULT_LOG_LEVEL
    # Dashboard palette: "light", "dark" or "warm".
    dashboard_theme: str = DEFAULT_DASHBOARD_THEME

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    def save(self, path: Path | None = None) -> None:
        """Save current configuration to disk."""
        target_path = path or get_config_path()
        target_path.parent.mkdir(parents=True, exist_ok=True)
        with open(target_path, "w", encoding="utf-8") as f:
            json.dump(self.to_dict(), f, indent=2, ensure_ascii=False)


def _int_or_zero(value: Any) -> int:
    """Best-effort int for an optional numeric key; ``0`` when unusable.

    Used for settings where ``0`` is a meaningful value ("follow the
    organization"), so a missing or corrupt entry must not raise or silently
    become ``1``.
    """
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def _coerce_int(
    data: dict[str, Any],
    key: str,
    default: int,
    *,
    minimum: int | None = None,
    maximum: int | None = None,
) -> int:
    """Read one integer key, falling back to ``default`` for that key only.

    A malformed value is replaced by the default and the other keys are still
    read: one bad entry must never reset the whole configuration (audit F9).
    """
    value = data.get(key, default)
    if isinstance(value, bool):
        return default
    try:
        number = int(value)
    except (TypeError, ValueError):
        return default
    if minimum is not None and number < minimum:
        number = minimum
    if maximum is not None and number > maximum:
        number = maximum
    return number


def _coerce_bool(data: dict[str, Any], key: str, default: bool) -> bool:
    """Read one boolean key, accepting the usual JSON/text spellings."""
    value = data.get(key, default)
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        text = value.strip().lower()
        if text in ("1", "true", "yes", "on"):
            return True
        if text in ("0", "false", "no", "off", ""):
            return False
    return default


def _coerce_language(data: dict[str, Any]) -> str:
    """Return ``en`` or ``ar``; anything else falls back to ``en``."""
    value = str(data.get("language", "en") or "en").strip().lower()
    return value if value in ("en", "ar") else "en"


def is_valid_config(data: Any) -> bool:
    """Verify that configuration data contains valid types and ranges."""
    if not isinstance(data, dict):
        return False

    # The client has no required numeric settings: work targets are Server-owned.
    return True


def load_config(path: Path | None = None) -> Config:
    """Load configuration from disk. Fill missing keys with defaults, or recreate if corrupted."""
    config_path = path or get_config_path()

    if not config_path.exists():
        cfg = Config()
        cfg.save(config_path)
        return cfg

    try:
        with open(config_path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError) as exc:  # unreadable file, bad UTF-8 or bad JSON
        logger.warning("Config unreadable (%s); recreating defaults.", exc)
        cfg = Config()
        cfg.save(config_path)
        return cfg

    if not is_valid_config(data):
        logger.warning("Config file is not a JSON object; recreating defaults.")
        cfg = Config()
        cfg.save(config_path)
        return cfg

    # Fill any newly added config fields from defaults
    merged: dict[str, Any] = dict(DEFAULT_CONFIG)
    merged.update(data)

    # Every key is validated on its own below: a single malformed value falls
    # back to that key's default and the rest of the file is kept (audit F9).
    # In particular a stored meeting window that is a valid positive integer is
    # the operator's choice and is kept as it is — it is no longer rewritten to
    # the current default just because it equals an old default value.

    # Normalise the retired 5-minute idle fallback to the Server's 3-minute
    # default. The value was never exposed in Settings, so 300 is a stale
    # default and not an operator choice.
    stored_grace = _coerce_int(
        merged, "grace_period_seconds", DEFAULT_GRACE_PERIOD_SECONDS, minimum=1, maximum=3600
    )
    if stored_grace == LEGACY_GRACE_PERIOD_SECONDS:
        stored_grace = DEFAULT_GRACE_PERIOD_SECONDS

    cfg = Config(
        grace_period_seconds=stored_grace,
        tick_interval_seconds=_coerce_int(merged, "tick_interval_seconds", 5, minimum=1, maximum=300),
        autostart_enabled=_coerce_bool(merged, "autostart_enabled", True),
        language=_coerce_language(merged),
        enable_notifications=_coerce_bool(merged, "enable_notifications", False),
        # Absent key means "on": existing installs get the dialog alert and the
        # shortcuts when they upgrade; a stored ``false`` is the explicit opt-out.
        event_dialog_enabled=_coerce_bool(merged, "event_dialog_enabled", True),
        enable_hotkeys=_coerce_bool(merged, "enable_hotkeys", True),
        enable_stretch_reminder=_coerce_bool(merged, "enable_stretch_reminder", True),
        stretch_reminder_minutes=_coerce_int(merged, "stretch_reminder_minutes", 120, minimum=1),
        enable_auto_weekly_backup=_coerce_bool(merged, "enable_auto_weekly_backup", True),
        enable_app_tracking=_coerce_bool(merged, "enable_app_tracking", True),
        # Absent key means "on": a build that has never asked must behave
        # like the owner's build. A stored ``false`` is the explicit opt-out.
        enable_window_context=_coerce_bool(merged, "enable_window_context", True),
        meeting_auto_detect=_coerce_bool(merged, "meeting_auto_detect", True),
        meeting_min_seconds=_coerce_int(
            merged, "meeting_min_seconds", DEFAULT_MEETING_MIN_SECONDS, minimum=10, maximum=1800
        ),
        meeting_end_grace_seconds=_coerce_int(
            merged, "meeting_end_grace_seconds", DEFAULT_MEETING_END_GRACE_SECONDS, minimum=0, maximum=900
        ),
        enable_retention_cleanup=_coerce_bool(merged, "enable_retention_cleanup", True),
        retention_days=_coerce_int(merged, "retention_days", 90, minimum=0),
        active_check_enabled=_coerce_bool(merged, "active_check_enabled", True),
        active_check_interval_min=_coerce_int(merged, "active_check_interval_min", 3, minimum=1, maximum=60),
        # 0 is meaningful here ("follow the organization"), so it is kept
        # instead of being clamped up to 1.
        presence_check_override_min=_coerce_int(
            merged, "presence_check_override_min", 0, minimum=0, maximum=60
        ),
        update_source_path=str(merged.get("update_source_path") or DEFAULT_UPDATE_SOURCE).strip(),
        auto_update_enabled=_coerce_bool(merged, "auto_update_enabled", True),
        required_update_publisher=str(merged.get("required_update_publisher") or "").strip(),
        backup_keep_count=_coerce_int(merged, "backup_keep_count", 8, minimum=1, maximum=52),
        enable_dashboard_server=_coerce_bool(merged, "enable_dashboard_server", True),
        log_level=normalize_log_level(merged.get("log_level", DEFAULT_LOG_LEVEL)),
        dashboard_theme=normalize_dashboard_theme(merged.get("dashboard_theme", DEFAULT_DASHBOARD_THEME)),
    )
    if {
        "work_start",
        "work_end",
        "work_days",
        "holidays",
        "daily_target_hours",
        "weekly_target_hours",
    }.intersection(data):
        logger.info("Removing obsolete local work schedule and target settings from configuration.")
        cfg.save(config_path)
    return cfg
