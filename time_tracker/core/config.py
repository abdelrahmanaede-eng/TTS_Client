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

APP_VERSION = "1.7.7"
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

#: How long a meeting must stay on screen before it is recorded. Twenty seconds
#: is two ticks: the owner's complaint was that joining a call went unnoticed for
#: a whole minute ("معرفش ان انا دخلت علطول اخد وقت"). A meeting whose microphone
#: is already open needs only :data:`meeting_detect.MIC_CONFIRMED_MIN_SECONDS`.
DEFAULT_MEETING_MIN_SECONDS = 20
#: The pre-1.7.7 default (60 s), never exposed in Settings — a stored 60 is the
#: old default, not a choice, and is normalised on load.
LEGACY_MEETING_MIN_SECONDS = 60
#: How long the meeting may be unseen before it is closed. Twenty seconds: the
#: owner asked for the "meeting ended" prompt at the moment the call ends, not
#: two minutes later. Alt-tabbing no longer needs a long grace, because every
#: visible window is inspected and an open microphone keeps the call alive.
DEFAULT_MEETING_END_GRACE_SECONDS = 20
#: The pre-1.7.7 default (120 s), normalised on load for the same reason.
LEGACY_MEETING_END_GRACE_SECONDS = 120

DEFAULT_DASHBOARD_THEME = "light"
DASHBOARD_THEMES: tuple[str, ...] = ("light", "dark", "warm")

DEFAULT_CONFIG: dict[str, Any] = {
    "grace_period_seconds": DEFAULT_GRACE_PERIOD_SECONDS,
    "tick_interval_seconds": 5,
    "autostart_enabled": True,
    "language": "en",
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

        if not is_valid_config(data):
            raise ValueError("Invalid configuration values")

        # Fill any newly added config fields from defaults
        merged: dict[str, Any] = dict(DEFAULT_CONFIG)
        merged.update(data)

        # Normalise the retired 5-minute idle fallback to the Server's 3-minute
        # default. The value was never exposed in Settings, so 300 is a stale
        # default and not an operator choice.
        try:
            stored_grace = int(merged.get("grace_period_seconds", DEFAULT_GRACE_PERIOD_SECONDS))
        except (TypeError, ValueError):
            stored_grace = DEFAULT_GRACE_PERIOD_SECONDS
        if stored_grace == LEGACY_GRACE_PERIOD_SECONDS:
            stored_grace = DEFAULT_GRACE_PERIOD_SECONDS

        # Same treatment for the two meeting windows: neither was ever exposed in
        # Settings, so a stored 60 / 120 is the pre-1.7.7 default and not an
        # operator choice. Left alone they would keep a joined call invisible for
        # a minute and delay the "meeting ended" prompt by two.
        try:
            stored_meeting_min = int(merged.get("meeting_min_seconds", DEFAULT_MEETING_MIN_SECONDS))
        except (TypeError, ValueError):
            stored_meeting_min = DEFAULT_MEETING_MIN_SECONDS
        if stored_meeting_min == LEGACY_MEETING_MIN_SECONDS:
            stored_meeting_min = DEFAULT_MEETING_MIN_SECONDS
        try:
            stored_meeting_grace = int(
                merged.get("meeting_end_grace_seconds", DEFAULT_MEETING_END_GRACE_SECONDS)
            )
        except (TypeError, ValueError):
            stored_meeting_grace = DEFAULT_MEETING_END_GRACE_SECONDS
        if stored_meeting_grace == LEGACY_MEETING_END_GRACE_SECONDS:
            stored_meeting_grace = DEFAULT_MEETING_END_GRACE_SECONDS

        cfg = Config(
            grace_period_seconds=stored_grace,
            tick_interval_seconds=int(merged.get("tick_interval_seconds", 5)),
            autostart_enabled=bool(merged.get("autostart_enabled", True)),
            language=str(merged.get("language", "en")).lower() if str(merged.get("language", "en")).lower() in ("en", "ar") else "en",
            enable_stretch_reminder=bool(merged.get("enable_stretch_reminder", True)),
            stretch_reminder_minutes=int(merged.get("stretch_reminder_minutes", 120)),
            enable_auto_weekly_backup=bool(merged.get("enable_auto_weekly_backup", True)),
            enable_app_tracking=bool(merged.get("enable_app_tracking", True)),
            # Absent key means "on": a build that has never asked must behave
            # like the owner's build. A stored ``false`` is the explicit opt-out.
            enable_window_context=bool(merged.get("enable_window_context", True)),
            meeting_auto_detect=bool(merged.get("meeting_auto_detect", True)),
            meeting_min_seconds=max(10, min(1800, stored_meeting_min)),
            meeting_end_grace_seconds=max(0, min(900, stored_meeting_grace)),
            enable_retention_cleanup=bool(merged.get("enable_retention_cleanup", True)),
            retention_days=max(0, int(merged.get("retention_days", 90))),
            active_check_enabled=bool(merged.get("active_check_enabled", True)),
            active_check_interval_min=max(1, min(60, int(merged.get("active_check_interval_min", 3)))),
            # 0 is meaningful here ("follow the organization"), so it is kept
            # instead of being clamped up to 1.
            presence_check_override_min=max(0, min(60, _int_or_zero(merged.get("presence_check_override_min", 0)))),
            update_source_path=str(merged.get("update_source_path") or DEFAULT_UPDATE_SOURCE).strip(),
            required_update_publisher=str(merged.get("required_update_publisher") or "").strip(),
            backup_keep_count=max(1, min(52, int(merged.get("backup_keep_count", 8)))),
            enable_dashboard_server=bool(merged.get("enable_dashboard_server", True)),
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

    except Exception as exc:
        logger.warning("Config corrupted or unreadable (%s); recreating defaults.", exc)
        cfg = Config()
        cfg.save(config_path)
        return cfg
