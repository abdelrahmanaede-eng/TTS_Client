"""Remote-only recording: the tracker hub session is the only gate.

Server decision (2026-12-02): ``Hello.session`` / ``SessionChanged`` only ever
carry the mobile *remote* session, so an on-site or mission attendance reported
by ``GET api/Attendance/state`` must never make the Desktop record. A remote
session may also stay open for days, so neither midnight nor an unreachable
``/state`` may stop it.
"""

from __future__ import annotations

import threading
import time
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any

from time_tracker.core.config import Config
from time_tracker.core.database import Database
from time_tracker.core.remote_eligibility import (
    OFFLINE_CAPTURE_CUTOFF_SECONDS,
    evaluate_capture_policy,
)
from time_tracker.core.tracker import ActivityTracker
from time_tracker.ui import tray as tray_module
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


def _tracker(tmp_path, clock: Clock) -> tuple[ActivityTracker, Database]:
    database = Database(tmp_path / "data.db")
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


def _session(
    *,
    attendance_id: str = "900",
    tracker_allowed: bool = True,
    is_open: bool = True,
) -> SimpleNamespace:
    return SimpleNamespace(
        attendance_id=attendance_id,
        project_id="25",
        project_name="ERP Project",
        check_in_utc="2026-11-09T08:00:00.000Z",
        is_open=is_open,
        tracker_allowed=tracker_allowed,
    )


def _attendance_state(*, active: bool = True) -> SimpleNamespace:
    return SimpleNamespace(
        attendance_active=active,
        attendance_id="7" if active else None,
        clock_out_at_utc=None if active else "2026-11-09T17:00:00.000Z",
        can_clock_in_with_overtime=False,
        overtime_request_id=None,
    )


def _app(
    tracker: ActivityTracker,
    *,
    session: SimpleNamespace | None,
    attendance_state: SimpleNamespace | None = None,
    attendance_authoritative: bool = True,
    attendance_age: float = 0.0,
    hello_age: float = 0.0,
    signalr_status: str = "disconnected",
    load_state: str = "ready",
    remote_plans: tuple[object, ...] = (),
) -> TrayApp:
    """A TrayApp wired for `_evaluate_capture_eligibility` only."""
    app = object.__new__(TrayApp)
    app._server_state_lock = threading.RLock()
    app._remote_plans = remote_plans
    app._server_snapshot = SimpleNamespace(
        session=session,
        settings=SimpleNamespace(tracking_enabled=True, app_tracking=True),
        shift=None,
    )
    app._server_load_state = load_state
    app._hello_received_monotonic = time.monotonic() - hello_age
    app._settings_received_monotonic = time.monotonic() - hello_age
    app._attendance_state = attendance_state
    app._attendance_state_status = "ready" if attendance_authoritative else "error"
    app._attendance_state_received_monotonic = (
        time.monotonic() - attendance_age if attendance_authoritative else None
    )
    app._signalr_status = signalr_status
    app._last_eligibility_reason = None
    app._last_eligibility_logged = None
    app._missing_clockin_notified = False
    app._outside_shift_notified = False
    app._notified_overtime_ids = set()
    app._clockout_notifications_seen = set()
    app._notified_on_site_session_ids = set()
    app._notified_tracker_off_ids = set()
    app._offline_capture_notified = False
    app.config = tracker.config
    app._on_notification = lambda *_args, **_kwargs: None
    app._sync_missing_clockin_state = lambda **_kwargs: None
    app.tracker = tracker
    return app


# ---------------------------------------------------------------------------
# On-site / mission attendance never records
# ---------------------------------------------------------------------------


def test_on_site_attendance_never_records(tmp_path) -> None:
    clock = Clock(datetime(2026, 11, 9, 10, 0, 0))
    tracker, db = _tracker(tmp_path, clock)
    app = _app(
        tracker,
        session=None,  # the hub sends no session for an on-site clock-in
        attendance_state=_attendance_state(active=True),
    )

    app._evaluate_capture_eligibility()

    # The UI still shows a clock-in (the employee is at work) …
    assert tracker.clocked_in is True
    # … but nothing is recorded, because there is no remote session.
    assert tracker.server_eligible is False
    assert tracker.capture_allowed is False

    tracker._tick()
    assert _events(db) == []


def test_remote_session_records_without_waiting_for_state(tmp_path) -> None:
    clock = Clock(datetime(2026, 11, 9, 10, 0, 0))
    tracker, db = _tracker(tmp_path, clock)
    app = _app(
        tracker,
        session=_session(),
        attendance_state=None,  # /state has not answered yet
        attendance_authoritative=False,
    )

    app._evaluate_capture_eligibility()
    assert tracker.server_eligible is True

    tracker._tick()

    assert tracker.capture_allowed is True
    assert len(_events(db)) == 1


def test_session_snapshot_makes_the_tracker_eligible_on_its_own(tmp_path) -> None:
    clock = Clock(datetime(2026, 11, 9, 10, 0, 0))
    tracker, db = _tracker(tmp_path, clock)
    app = object.__new__(TrayApp)
    app.db = db
    app.tracker = tracker
    app.config = tracker.config
    app._server_state_lock = threading.RLock()
    app._notified_remote_active_ids = set()
    app._had_active_remote_session = False
    app._remote_collector = SimpleNamespace(discard=lambda _attendance_id: 0)
    app._on_notification = lambda *_args, **_kwargs: None
    app._evaluate_capture_eligibility = lambda: tracker.set_server_eligible(True)

    TrayApp._sync_remote_work_snapshot(app, _session(), "hello")

    assert tracker.remote_work_session_active is True
    assert tracker.server_eligible is True
    assert tracker.capture_allowed is True


def test_closed_session_stops_capture_on_the_push(tmp_path) -> None:
    clock = Clock(datetime(2026, 11, 9, 10, 0, 0))
    tracker, db = _tracker(tmp_path, clock)
    app = _app(tracker, session=_session(), attendance_state=_attendance_state())
    app._evaluate_capture_eligibility()
    tracker.set_clocked_in(True)
    tracker._tick()
    assert len(_events(db)) == 1

    # SessionChanged(null): the hub says the remote session is over.
    app._server_snapshot = SimpleNamespace(
        session=None,
        settings=SimpleNamespace(tracking_enabled=True, app_tracking=True),
        shift=None,
    )
    app._evaluate_capture_eligibility()
    assert tracker.server_eligible is False

    clock.advance(30, with_input=True)
    tracker._tick()
    assert len(_events(db)) == 1


# ---------------------------------------------------------------------------
# A session that stays open across midnight keeps recording
# ---------------------------------------------------------------------------


def test_open_remote_session_records_across_midnight(tmp_path) -> None:
    clock = Clock(datetime(2026, 11, 9, 23, 59, 0))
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

    clock.advance(120, with_input=True)  # 00:01 the next day
    tracker._tick()

    assert tracker.current_date == clock.now().date()
    assert tracker.clocked_in is True
    assert tracker.capture_allowed is True
    assert len(_events(db)) == 2


def test_midnight_without_a_session_still_starts_clean(tmp_path) -> None:
    clock = Clock(datetime(2026, 11, 9, 23, 59, 0))
    tracker, db = _tracker(tmp_path, clock)
    # A clock-in flag left over from an on-site session, with no remote
    # session: nothing is recorded, and midnight must clear the flag.
    tracker.set_clocked_in(True)
    tracker.set_server_eligible(False)
    tracker._tick()

    clock.advance(120, with_input=True)
    tracker._tick()

    assert tracker.clocked_in is False
    assert tracker.session_today is False
    assert tracker.capture_allowed is False
    assert len(_events(db)) == 0


# ---------------------------------------------------------------------------
# An unreachable /state must not end a session the hub still reports
# ---------------------------------------------------------------------------


def test_unreachable_state_keeps_an_open_session_clocked_in(tmp_path) -> None:
    clock = Clock(datetime(2026, 11, 9, 10, 0, 0))
    tracker, _db = _tracker(tmp_path, clock)
    tracker.set_remote_work_snapshot(
        attendance_id="900",
        project_id="25",
        project_name="ERP Project",
        active=True,
        tracker_allowed=True,
    )
    tracker.set_clocked_in(True)

    app = object.__new__(TrayApp)
    app.tracker = tracker

    TrayApp._apply_attendance_clock(app, None, False)

    assert tracker.clocked_in is True


def test_unreachable_state_clears_clock_in_without_a_session(tmp_path) -> None:
    clock = Clock(datetime(2026, 11, 9, 10, 0, 0))
    tracker, _db = _tracker(tmp_path, clock)
    tracker.set_clocked_in(True)

    app = object.__new__(TrayApp)
    app.tracker = tracker

    TrayApp._apply_attendance_clock(app, None, False)

    assert tracker.clocked_in is False


# ---------------------------------------------------------------------------
# Ten minutes offline stops recording (five until 2026-12-09)
# ---------------------------------------------------------------------------


def test_the_offline_cutoff_is_ten_minutes() -> None:
    # The owner asked for ten: a person who keeps working through a ten-minute
    # outage must not lose those minutes.
    assert OFFLINE_CAPTURE_CUTOFF_SECONDS == 600


def test_policy_requires_a_recent_server_contact() -> None:
    now = datetime(2026, 11, 9, 10, 0, tzinfo=timezone.utc)
    reachable = evaluate_capture_policy(
        now,
        tracking_enabled=True,
        tracker_allowed=True,
        remote_session_active=True,
        server_reachable=True,
    )
    assert reachable.capture_allowed is True

    offline = evaluate_capture_policy(
        now,
        tracking_enabled=True,
        tracker_allowed=True,
        remote_session_active=True,
        server_reachable=False,
    )
    assert offline.capture_allowed is False


def test_ten_minutes_offline_stops_recording(tmp_path) -> None:
    clock = Clock(datetime(2026, 11, 9, 10, 0, 0))
    tracker, db = _tracker(tmp_path, clock)
    app = _app(
        tracker,
        session=_session(),
        attendance_state=_attendance_state(),
        attendance_age=OFFLINE_CAPTURE_CUTOFF_SECONDS + 1,
        hello_age=OFFLINE_CAPTURE_CUTOFF_SECONDS + 1,
    )

    app._evaluate_capture_eligibility()
    assert tracker.server_eligible is False

    tracker.set_clocked_in(True)
    tracker._tick()
    assert tracker.capture_allowed is False
    assert _events(db) == []


def test_a_contact_inside_the_cutoff_keeps_recording(tmp_path) -> None:
    clock = Clock(datetime(2026, 11, 9, 10, 0, 0))
    tracker, db = _tracker(tmp_path, clock)
    app = _app(
        tracker,
        session=_session(),
        attendance_state=_attendance_state(),
        attendance_age=OFFLINE_CAPTURE_CUTOFF_SECONDS - 1,
    )

    app._evaluate_capture_eligibility()
    assert tracker.server_eligible is True

    tracker.set_clocked_in(True)
    tracker._tick()
    assert len(_events(db)) == 1


def test_an_outage_of_six_minutes_keeps_recording(tmp_path) -> None:
    """Six minutes used to stop recording; the owner wants ten kept."""
    clock = Clock(datetime(2026, 11, 9, 10, 0, 0))
    tracker, db = _tracker(tmp_path, clock)
    app = _app(
        tracker,
        session=_session(),
        attendance_state=_attendance_state(),
        attendance_age=360,
        hello_age=360,
    )

    app._evaluate_capture_eligibility()
    assert tracker.server_eligible is True

    tracker.set_clocked_in(True)
    tracker._tick()
    assert len(_events(db)) == 1


def test_a_connected_hub_counts_as_reachable(tmp_path) -> None:
    clock = Clock(datetime(2026, 11, 9, 10, 0, 0))
    tracker, db = _tracker(tmp_path, clock)
    app = _app(
        tracker,
        session=_session(),
        attendance_state=None,
        attendance_authoritative=False,
        signalr_status="connected",
    )

    app._evaluate_capture_eligibility()
    assert tracker.server_eligible is True

    tracker.set_clocked_in(True)
    tracker._tick()
    assert len(_events(db)) == 1


def test_offline_stop_is_announced_once_per_outage(tmp_path) -> None:
    clock = Clock(datetime(2026, 11, 9, 10, 0, 0))
    tracker, _db = _tracker(tmp_path, clock)
    app = _app(
        tracker,
        session=_session(),
        attendance_state=_attendance_state(),
        attendance_age=OFFLINE_CAPTURE_CUTOFF_SECONDS + 1,
        hello_age=OFFLINE_CAPTURE_CUTOFF_SECONDS + 1,
    )
    notifications: list[tuple[str, str]] = []
    app._on_notification = lambda message, title: notifications.append((message, title))

    app._evaluate_capture_eligibility()
    app._evaluate_capture_eligibility()
    assert len(notifications) == 1
    assert notifications[0][1] == "Recording Stopped"
    assert "10 minutes" in notifications[0][0]

    # Back online: nothing is announced, and the notice re-arms.
    app._attendance_state_received_monotonic = time.monotonic()
    app._attendance_state_status = "ready"
    app._evaluate_capture_eligibility()
    assert len(notifications) == 1

    # A second outage is its own notice.
    app._attendance_state_received_monotonic = (
        time.monotonic() - OFFLINE_CAPTURE_CUTOFF_SECONDS - 1
    )
    app._evaluate_capture_eligibility()
    assert len(notifications) == 2


# ---------------------------------------------------------------------------
# Project cache: only remote-recordable projects reach Settings
# ---------------------------------------------------------------------------


def test_project_cache_keeps_only_remote_eligible_projects(tmp_path) -> None:
    db = Database(tmp_path / "projects.db")
    db.replace_projects_cache(
        [
            {"project_id": 1, "name": "Remote One", "active": True, "tracker_allowed": True},
            {"project_id": 2, "name": "On Site", "active": True, "tracker_allowed": True},
            {"project_id": 3, "name": "Tracker Off", "active": True, "tracker_allowed": False},
        ]
    )

    assert db.mark_remote_eligible_projects([1]) == 1
    rows = db.list_projects(remote_only=True)
    assert [row["remote_id"] for row in rows] == ["1"]

    # A refresh that stops offering project 1 clears it again.
    assert db.mark_remote_eligible_projects([]) == 0
    assert db.list_projects(remote_only=True) == []

    # The unfiltered views (reports, attribution) still see every project.
    assert len(db.list_projects()) == 3


def test_project_cache_stores_the_tracker_flag(tmp_path) -> None:
    db = Database(tmp_path / "flags.db")
    db.replace_projects_cache(
        [{"project_id": 5, "name": "No Tracker", "active": True, "tracker_allowed": False}]
    )
    assert db.list_projects()[0]["tracker_allowed"] == 0

    # A build that omits the field keeps the last value instead of erasing it.
    db.replace_projects_cache([{"project_id": 5, "name": "No Tracker", "active": True}])
    assert db.list_projects()[0]["tracker_allowed"] == 0


# ---------------------------------------------------------------------------
# INT-017: one failed Hello must not switch recording off
# ---------------------------------------------------------------------------


def test_a_temporary_hello_failure_keeps_the_last_good_settings(tmp_path) -> None:
    """A 503 with a connected hub and an open session must keep recording.

    Settings used to count only while the load state was ``ready``, so one
    timeout/429/5xx set ``tracking_enabled`` to false and the work went
    unrecorded until the next Hello — 600 s away.
    """
    clock = Clock(datetime(2026, 11, 9, 10, 0, 0))
    tracker, db = _tracker(tmp_path, clock)
    app = _app(
        tracker,
        session=_session(),
        attendance_state=None,
        attendance_authoritative=False,
        signalr_status="connected",
        load_state="offline",  # what a temporary Hello failure sets
        hello_age=5.0,
    )

    app._evaluate_capture_eligibility()
    tracker._tick()

    assert tracker.capture_allowed is True
    assert len(_events(db)) == 1


def test_settings_expire_once_they_age_out(tmp_path) -> None:
    """Keeping the last good answer is bounded: stale settings are not trusted."""
    clock = Clock(datetime(2026, 11, 9, 10, 0, 0))
    tracker, _db = _tracker(tmp_path, clock)
    app = _app(
        tracker,
        session=_session(),
        attendance_state=None,
        attendance_authoritative=False,
        signalr_status="connected",
        load_state="offline",
        hello_age=tray_module.HELLO_REFRESH_SECONDS * 2,
    )

    app._evaluate_capture_eligibility()

    assert tracker.capture_allowed is False


def test_a_revoked_device_stops_recording_immediately(tmp_path) -> None:
    clock = Clock(datetime(2026, 11, 9, 10, 0, 0))
    tracker, _db = _tracker(tmp_path, clock)
    app = _app(
        tracker,
        session=_session(),
        attendance_state=None,
        attendance_authoritative=False,
        signalr_status="reauth_required",
        load_state="reauth_required",
    )

    app._evaluate_capture_eligibility()

    assert tracker.capture_allowed is False


# ---------------------------------------------------------------------------
# INT-006: flexible plans and hybrid days are remote work too
# ---------------------------------------------------------------------------


def _plan(*, work_type: str, flexible: str | None = None, day_status: str = "remote") -> Any:
    from time_tracker.system.tts_api import TrackerAttendancePlan, TrackerPlanDay

    week = tuple(
        TrackerPlanDay(
            day=name,
            day_index=index,
            status=day_status,
            is_working_day=index not in (5, 6),
            clock_in="09:00:00",
            clock_out="17:00:00",
        )
        for index, name in enumerate(
            ("sunday", "monday", "tuesday", "wednesday", "thursday", "friday", "saturday")
        )
    )
    return TrackerAttendancePlan(
        project_id="25",
        project_name="ERP Project",
        time_zone_id="UTC",
        work_type=work_type,
        tracker_allowed=True,
        plan_name="Plan",
        plan_type="fixed",
        clock_in="09:00:00",
        clock_out="17:00:00",
        working_days=("monday", "tuesday", "wednesday", "thursday", "sunday"),
        week=week,
        flexible_work_type=flexible,
    )


def test_a_flexible_remote_plan_records(tmp_path) -> None:
    clock = Clock(datetime(2026, 11, 9, 10, 0, 0))
    tracker, db = _tracker(tmp_path, clock)
    app = _app(
        tracker,
        session=_session(),
        attendance_state=None,
        attendance_authoritative=False,
        remote_plans=(_plan(work_type="flexible", flexible="remote"),),
    )

    app._evaluate_capture_eligibility()
    tracker._tick()

    assert tracker.capture_allowed is True
    assert len(_events(db)) == 1


def test_a_remote_day_on_a_fixed_on_site_plan_records(tmp_path) -> None:
    clock = Clock(datetime(2026, 11, 9, 10, 0, 0))
    tracker, db = _tracker(tmp_path, clock)
    app = _app(
        tracker,
        session=_session(),
        attendance_state=None,
        attendance_authoritative=False,
        remote_plans=(_plan(work_type="on_site", day_status="remote"),),
    )

    app._evaluate_capture_eligibility()
    tracker._tick()

    assert tracker.capture_allowed is True
    assert len(_events(db)) == 1


def test_an_on_site_day_on_a_fixed_plan_still_does_not_record(tmp_path) -> None:
    clock = Clock(datetime(2026, 11, 9, 10, 0, 0))
    tracker, db = _tracker(tmp_path, clock)
    app = _app(
        tracker,
        session=_session(),
        attendance_state=None,
        attendance_authoritative=False,
        remote_plans=(_plan(work_type="on_site", day_status="OnSite"),),
    )

    app._evaluate_capture_eligibility()
    tracker._tick()

    assert tracker.capture_allowed is False
    assert _events(db) == []


# ---------------------------------------------------------------------------
# INT-006: flexible plans and hybrid days are remote work too
# ---------------------------------------------------------------------------


def _plan(*, work_type: str, flexible: str | None = None, day_status: str = "remote") -> Any:
    from time_tracker.system.tts_api import TrackerAttendancePlan, TrackerPlanDay

    week = tuple(
        TrackerPlanDay(
            day=name,
            day_index=index,
            status=day_status,
            is_working_day=index not in (5, 6),
            clock_in="09:00:00",
            clock_out="17:00:00",
        )
        for index, name in enumerate(
            ("sunday", "monday", "tuesday", "wednesday", "thursday", "friday", "saturday")
        )
    )
    return TrackerAttendancePlan(
        project_id="25",
        project_name="ERP Project",
        time_zone_id="UTC",
        work_type=work_type,
        tracker_allowed=True,
        plan_name="Plan",
        plan_type="fixed",
        clock_in="09:00:00",
        clock_out="17:00:00",
        working_days=("monday", "tuesday", "wednesday", "thursday", "sunday"),
        week=week,
        flexible_work_type=flexible,
    )


def test_a_flexible_remote_plan_records(tmp_path) -> None:
    clock = Clock(datetime(2026, 11, 9, 10, 0, 0))
    tracker, db = _tracker(tmp_path, clock)
    app = _app(
        tracker,
        session=_session(),
        attendance_state=None,
        attendance_authoritative=False,
        remote_plans=(_plan(work_type="flexible", flexible="remote"),),
    )

    app._evaluate_capture_eligibility()
    tracker._tick()

    assert tracker.capture_allowed is True
    assert len(_events(db)) == 1


def test_a_remote_day_on_a_fixed_on_site_plan_records(tmp_path) -> None:
    clock = Clock(datetime(2026, 11, 9, 10, 0, 0))
    tracker, db = _tracker(tmp_path, clock)
    app = _app(
        tracker,
        session=_session(),
        attendance_state=None,
        attendance_authoritative=False,
        remote_plans=(_plan(work_type="on_site", day_status="remote"),),
    )

    app._evaluate_capture_eligibility()
    tracker._tick()

    assert tracker.capture_allowed is True
    assert len(_events(db)) == 1


def test_an_on_site_day_on_a_fixed_plan_still_does_not_record(tmp_path) -> None:
    clock = Clock(datetime(2026, 11, 9, 10, 0, 0))
    tracker, db = _tracker(tmp_path, clock)
    app = _app(
        tracker,
        session=_session(),
        attendance_state=None,
        attendance_authoritative=False,
        remote_plans=(_plan(work_type="on_site", day_status="OnSite"),),
    )

    app._evaluate_capture_eligibility()
    tracker._tick()

    assert tracker.capture_allowed is False
    assert _events(db) == []
