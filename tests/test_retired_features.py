"""Compatibility checks for the reduced Server-controlled Desktop client."""

from __future__ import annotations

import json
from datetime import datetime
from types import SimpleNamespace

from time_tracker.core.config import Config, load_config
from time_tracker.core.database import Database
from time_tracker.core.tracker import ActivityTracker


def test_legacy_config_keys_are_ignored_and_removed_on_save(tmp_path) -> None:
    config_path = tmp_path / "config.json"
    config_path.write_text(
        json.dumps(
            {
                "work_start": "09:30",
                "work_end": "17:30",
                "work_days": ["Mon", "Tue", "Wed", "Thu", "Sun"],
                "daily_target_hours": 8,
                "enable_auto_weekly_export": True,
                "enable_meeting_reminder": True,
                "overtime_prompt_timeout_seconds": 90,
                "enable_smart_meeting_detection": True,
                "csv_excel_safe": True,
            }
        ),
        encoding="utf-8",
    )

    config = load_config(config_path)
    assert isinstance(config, Config)
    assert not hasattr(config, "enable_auto_weekly_export")
    assert not hasattr(config, "enable_meeting_reminder")
    assert not hasattr(config, "overtime_prompt_timeout_seconds")
    assert not hasattr(config, "enable_smart_meeting_detection")
    assert not hasattr(config, "csv_excel_safe")

    config.save(config_path)
    saved = json.loads(config_path.read_text(encoding="utf-8"))
    assert not {
        "enable_auto_weekly_export",
        "enable_meeting_reminder",
        "overtime_prompt_timeout_seconds",
        "enable_smart_meeting_detection",
        "csv_excel_safe",
    }.intersection(saved)


def test_retired_local_workflow_methods_are_not_exposed(tmp_path) -> None:
    tracker = ActivityTracker(Database(tmp_path / "data.db"), Config())

    for method in (
        "toggle_overtime",
        "toggle_meeting",
        "toggle_break",
        "add_past_meeting",
        "toggle_half_day",
        "set_current_project",
    ):
        assert not hasattr(tracker, method)


def test_end_of_day_notification_is_suppressed_without_server_eligibility(tmp_path) -> None:
    tracker = ActivityTracker(Database(tmp_path / "data.db"), Config())
    tracker._today_metrics = SimpleNamespace(
        target_hours=8,
        worked_formatted="0h 00m",
        overtime_formatted="0h 00m",
    )
    notifications: list[tuple[str, str]] = []
    tracker.on_notification = lambda message, title: notifications.append((message, title))

    tracker._check_reminders(datetime(2026, 11, 9, 17, 30), 1_794_244_200)

    assert notifications == []
