"""Regression tests for the attendance boundary and retired client features.

Client recording is bounded by the Server clock-in/clock-out state. A Server
shift or overtime window is not attendance and must never authorize recording,
Pause, or a non-zero Today total on its own. The client also owns no work
targets; those are calculated by the TTS Server.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from time_tracker.core.config import DEFAULT_CONFIG, Config
from time_tracker.core.database import Database
from time_tracker.core.remote_eligibility import (
    CapturePolicy,
    Eligibility,
    evaluate_capture_policy,
)
from time_tracker.core.tracker import CLOCK_STATE_NOT_STARTED, ActivityTracker
from time_tracker.ui.tray import TrayApp


class Clock:
    def __init__(self, start: datetime) -> None:
        self.dt = start
        self.wall = start.timestamp()
        self.sys_ticks = int(self.wall * 1000) & 0xFFFFFFFF
        self.last_input = self.sys_ticks

    def time(self) -> float:
        return self.wall

    def now(self) -> datetime:
        return self.dt

    def input_tick(self) -> int:
        return self.last_input

    def ticks(self) -> int:
        return self.sys_ticks

    def advance(self, seconds: float, with_input: bool = False) -> None:
        self.wall += seconds
        self.dt += timedelta(seconds=seconds)
        self.sys_ticks = int(self.wall * 1000) & 0xFFFFFFFF
        if with_input:
            self.last_input = self.sys_ticks


def _tracker(tmp_path, clock: Clock, db: Database | None = None) -> tuple[ActivityTracker, Database]:
    database = db or Database(tmp_path / "data.db")
    database.set_setting("last_update_check_date", clock.now().date().isoformat())
    tracker = ActivityTracker(
        db=database,
        config=Config(active_check_enabled=False),
        get_last_input_tick_fn=clock.input_tick,
        get_system_tick_count_fn=clock.ticks,
        is_locked_fn=lambda: False,
        time_fn=clock.time,
        now_dt_fn=clock.now,
        get_active_app_fn=lambda: "chrome.exe",
        get_foreground_hwnd_fn=lambda: None,
        get_window_title_fn=lambda _hwnd: "",
    )
    return tracker, database


def _events(db: Database) -> list[Any]:
    return db.get_input_events_between(0, 2_000_000_000)


def _menu_labels(app: TrayApp) -> list[str]:
    labels: list[str] = []

    def walk(menu) -> None:
        for item in menu.items:
            if getattr(item, "text", None):
                labels.append(str(item.text))
            submenu = getattr(item, "submenu", None)
            if submenu is not None:
                walk(submenu)

    walk(app._build_menu())
    return labels


# ---------------------------------------------------------------------------
# Server policy: attendance is mandatory
# ---------------------------------------------------------------------------


def _policy(eligibility: Eligibility, *, remote_session_active: bool = False) -> CapturePolicy:
    return CapturePolicy(
        eligibility=eligibility,
        tracking_enabled=True,
        app_tracking_enabled=True,
        tracker_allowed=True,
        remote_session_active=remote_session_active,
    )


def test_shift_eligibility_alone_cannot_authorize_capture() -> None:
    policy = _policy(Eligibility(True, "shift", shift_active=True))
    assert policy.capture_allowed is False


def test_overtime_eligibility_alone_cannot_authorize_capture() -> None:
    policy = _policy(Eligibility(True, "overtime", overtime_active=True))
    assert policy.capture_allowed is False


def test_attendance_eligibility_alone_cannot_authorize_capture() -> None:
    # GET api/Attendance/state answers CLOCKED_IN for on-site and mission
    # sessions too, so attendance alone must never open the recording gate.
    policy = _policy(Eligibility(True, "attendance", attendance_active=True))
    assert policy.capture_allowed is False


def test_remote_session_authorizes_capture() -> None:
    policy = _policy(
        Eligibility(True, "attendance", attendance_active=True),
        remote_session_active=True,
    )
    assert policy.capture_allowed is True


def test_evaluate_capture_policy_requires_a_remote_session() -> None:
    now = datetime(2026, 11, 9, 10, 0, tzinfo=timezone.utc)
    shift_only = evaluate_capture_policy(
        now,
        shift_start_utc=now - timedelta(hours=1),
        shift_end_utc=now + timedelta(hours=1),
        tracking_enabled=True,
        app_tracking_enabled=True,
        tracker_allowed=True,
    )
    assert shift_only.eligibility.shift_active is True
    assert shift_only.capture_allowed is False

    # On-site / mission clock-in: /state says CLOCKED_IN, no remote session.
    on_site = evaluate_capture_policy(
        now,
        attendance_active=True,
        tracking_enabled=True,
        app_tracking_enabled=True,
        tracker_allowed=True,
    )
    assert on_site.eligibility.attendance_active is True
    assert on_site.capture_allowed is False

    remote = evaluate_capture_policy(
        now,
        attendance_active=True,
        tracking_enabled=True,
        app_tracking_enabled=True,
        tracker_allowed=True,
        remote_session_active=True,
    )
    assert remote.capture_allowed is True

    # The session does not override the employee's tracking setting or the
    # project's tracker flag.
    assert (
        evaluate_capture_policy(
            now,
            tracking_enabled=False,
            tracker_allowed=True,
            remote_session_active=True,
        ).capture_allowed
        is False
    )
    assert (
        evaluate_capture_policy(
            now,
            tracking_enabled=True,
            tracker_allowed=False,
            remote_session_active=True,
        ).capture_allowed
        is False
    )


# ---------------------------------------------------------------------------
# Tracker recording boundary
# ---------------------------------------------------------------------------


def test_no_server_authorization_means_no_recording(tmp_path) -> None:
    # A fresh process: Hello has not answered, so no remote session is known
    # and nothing authorizes capture.
    clock = Clock(datetime(2026, 11, 9, 10, 0, 0))
    tracker, db = _tracker(tmp_path, clock)

    tracker._tick()

    assert tracker.capture_allowed is False
    assert _events(db) == []
    assert tracker.today_total_seconds == 0
    assert tracker.clock_state == CLOCK_STATE_NOT_STARTED


def test_clock_out_stops_recording_immediately(tmp_path) -> None:
    clock = Clock(datetime(2026, 11, 9, 10, 0, 0))
    tracker, db = _tracker(tmp_path, clock)
    tracker.set_remote_work_snapshot(
        attendance_id="900",
        project_id="25",
        project_name="ERP Project",
        active=True,
        tracker_allowed=True,
    )
    tracker.set_server_eligible(True)
    tracker.set_clocked_in(True)
    tracker._tick()
    assert len(_events(db)) == 1

    # Clock-out: SessionChanged(null) — the tray clears eligibility and the
    # clock-in flag, and the next tick records nothing.
    tracker.set_server_eligible(False)
    tracker.set_clocked_in(False)
    clock.advance(30, with_input=True)
    tracker._tick()
    assert len(_events(db)) == 1

    clock.advance(30, with_input=True)
    tracker._tick()
    assert len(_events(db)) == 1


def test_recovery_cannot_revive_pause_or_capture_without_a_session(tmp_path) -> None:
    clock = Clock(datetime(2026, 11, 9, 10, 0, 0))
    tracker, db = _tracker(tmp_path, clock)
    tracker.set_remote_work_snapshot(
        attendance_id="900",
        project_id="25",
        project_name="ERP Project",
        active=True,
        tracker_allowed=True,
    )
    tracker.set_server_eligible(True)
    tracker.set_clocked_in(True)
    tracker._tick()
    assert tracker.toggle_pause(30) is True
    assert db.get_open_session("break") is not None

    # Simulate a restart: new tracker over the same database, with no fresh
    # Server state yet. The persisted pause must not allow recording.
    recovered, _ = _tracker(tmp_path, clock, db)
    recovered.set_server_eligible(False)
    assert recovered.is_paused() is False
    recovered.set_clocked_in(False)
    assert db.get_open_session("break") is None
    assert recovered.capture_allowed is False

    clock.advance(30, with_input=True)
    recovered._tick()
    assert len(_events(db)) == 1


# ---------------------------------------------------------------------------
# Pause/Resume availability (UI and tracker logic)
# ---------------------------------------------------------------------------


def test_pause_menu_is_disabled_before_clock_in(tmp_path) -> None:
    clock = Clock(datetime(2026, 11, 9, 10, 0, 0))
    tracker, db = _tracker(tmp_path, clock)
    tracker.set_server_eligible(True)
    app = TrayApp(db, tracker.config, tracker)

    pause_items = [item for item in app._build_menu().items if "Pause" in str(item.text)]
    assert len(pause_items) == 1
    assert pause_items[0].enabled is False


def test_pause_menu_is_enabled_while_recording_in_attendance(tmp_path) -> None:
    clock = Clock(datetime(2026, 11, 9, 10, 0, 0))
    tracker, db = _tracker(tmp_path, clock)
    tracker.set_clocked_in(True)
    app = TrayApp(db, tracker.config, tracker)
    # The tray resets Server-derived flags until fresh state arrives.
    tracker.set_server_eligible(True)
    tracker.set_server_tracking_enabled(True)

    pause_items = [item for item in app._build_menu().items if "Pause" in str(item.text)]
    assert len(pause_items) == 1
    assert pause_items[0].enabled is True

    assert tracker.toggle_pause(15) is True
    resume_items = [item for item in app._build_menu().items if "Resume" in str(item.text)]
    assert len(resume_items) == 1
    assert resume_items[0].enabled is True

    tracker.set_clocked_in(False)
    assert tracker.is_paused() is False
    assert tracker.can_resume_tracking is False


def test_pause_is_unavailable_while_a_real_break_is_open(tmp_path) -> None:
    clock = Clock(datetime(2026, 11, 9, 10, 0, 0))
    tracker, db = _tracker(tmp_path, clock)
    tracker.set_server_eligible(True)
    tracker.set_clocked_in(True)
    db.start_session("break", "tray", int(clock.time()), note="Lunch")

    assert tracker.can_pause_tracking is False
    assert tracker.toggle_pause(15) is False
    assert tracker.is_paused() is False


def test_pause_is_rejected_when_tracking_is_not_recording(tmp_path) -> None:
    clock = Clock(datetime(2026, 11, 9, 10, 0, 0))
    tracker, _db = _tracker(tmp_path, clock)
    tracker.set_clocked_in(True)
    tracker.set_server_eligible(False)

    assert tracker.can_pause_tracking is False
    assert tracker.toggle_pause(15) is False
    assert tracker.is_paused() is False


# ---------------------------------------------------------------------------
# Retired local targets and raw data-folder access
# ---------------------------------------------------------------------------


def test_no_client_work_targets_or_calculations(tmp_path) -> None:
    assert "daily_target_hours" not in DEFAULT_CONFIG
    assert "weekly_target_hours" not in DEFAULT_CONFIG
    assert not hasattr(Config(), "daily_target_hours")
    assert not hasattr(Config(), "weekly_target_hours")

    tracker, db = _tracker(tmp_path, Clock(datetime(2026, 11, 9, 10, 0, 0)))
    assert not hasattr(tracker, "_range_totals")
    assert not hasattr(tracker, "week_summary_formatted")
    assert not hasattr(tracker, "month_summary_formatted")

    from time_tracker.core.calculator import calculate_day_metrics

    d = datetime(2026, 11, 9).date()
    metrics = calculate_day_metrics(target_date=d, events=[], sessions=[])
    assert not hasattr(metrics, "target_hours")
    assert not hasattr(metrics, "remaining_hours")


def test_open_data_folder_is_not_exposed_in_the_ui(tmp_path) -> None:
    clock = Clock(datetime(2026, 11, 9, 10, 0, 0))
    tracker, db = _tracker(tmp_path, clock)
    app = TrayApp(db, tracker.config, tracker)

    labels = [label.casefold() for label in _menu_labels(app)]
    assert not any("data folder" in label for label in labels)
    assert not any("open data" in label for label in labels)
    assert not hasattr(app, "_open_data_folder")
    assert Path(db.db_path).exists()
