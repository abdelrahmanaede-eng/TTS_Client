"""Windows autostart launch mode and the approved hidden-watcher gate."""

from __future__ import annotations

import threading
import time
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from time_tracker.core.config import Config
from time_tracker.core.database import Database
from time_tracker.core.tracker import ActivityTracker
from time_tracker.system import autostart, tts_signalr
from time_tracker.system.tts_api import TrackerDayTimeline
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
    db = Database(tmp_path / "data.db")
    # Keep the automatic GitHub update check out of the test.
    db.set_setting("last_update_check_date", clock.now().date().isoformat())
    config = Config()
    tracker = ActivityTracker(
        db=db,
        config=config,
        get_last_input_tick_fn=clock.input_tick,
        get_system_tick_count_fn=clock.ticks,
        is_locked_fn=lambda: False,
        time_fn=clock.time,
        now_dt_fn=clock.now,
        get_active_app_fn=lambda: "chrome.exe",
        get_foreground_hwnd_fn=lambda: None,
        get_window_title_fn=lambda _hwnd: "",
    )
    return tracker, db


def test_registry_command_marks_an_autostart_launch(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(autostart.sys, "frozen", True, raising=False)
    monkeypatch.setattr(autostart.sys, "executable", r"C:\Apps\TimeTracker.exe")
    assert "--autostart" in autostart.get_launch_command()
    assert autostart.is_autostart_launch([r"C:\Apps\TimeTracker.exe", "--autostart"]) is True
    assert autostart.is_autostart_launch([r"C:\Apps\TimeTracker.exe"]) is False


def test_ineligible_autostart_records_no_activity(tmp_path) -> None:
    clock = Clock(datetime(2026, 11, 9, 10, 0, 0))
    tracker, db = _tracker(tmp_path, clock)
    tracker.set_launch_mode("autostart")
    tracker.set_server_eligible(False)

    tracker._tick()
    assert tracker.capture_allowed is False
    assert db.get_input_events_between(0, 2_000_000_000) == []


def test_eligible_autostart_start_captures_activity(tmp_path) -> None:
    clock = Clock(datetime(2026, 11, 9, 10, 0, 0))
    tracker, db = _tracker(tmp_path, clock)
    tracker.set_launch_mode("autostart")
    tracker.set_server_eligible(True)
    tracker.set_clocked_in(True)

    tracker._tick()
    assert tracker.capture_allowed is True
    assert len(db.get_input_events_between(0, 2_000_000_000)) == 1


def test_losing_eligibility_stops_capture_without_ending_anything(tmp_path) -> None:
    clock = Clock(datetime(2026, 11, 9, 10, 0, 0))
    tracker, db = _tracker(tmp_path, clock)
    tracker.set_launch_mode("autostart")
    tracker.set_server_eligible(True)
    tracker.set_clocked_in(True)
    tracker._tick()
    first = len(db.get_input_events_between(0, 2_000_000_000))

    tracker.set_server_eligible(False)
    clock.advance(30, with_input=True)
    tracker._tick()
    assert len(db.get_input_events_between(0, 2_000_000_000)) == first


def test_manual_launch_without_server_eligibility_records_no_activity(tmp_path) -> None:
    clock = Clock(datetime(2026, 11, 9, 10, 0, 0))
    tracker, db = _tracker(tmp_path, clock)
    tracker.set_launch_mode("manual")
    tracker.set_server_eligible(False)

    tracker._tick()
    assert tracker.capture_allowed is False
    assert db.get_input_events_between(0, 2_000_000_000) == []


def test_server_eligibility_can_authorize_outside_local_schedule(tmp_path) -> None:
    clock = Clock(datetime(2026, 11, 9, 18, 0, 0))
    tracker, db = _tracker(tmp_path, clock)
    tracker.set_launch_mode("manual")
    tracker.set_server_eligible(True)
    tracker.set_clocked_in(True)

    tracker._tick()
    assert tracker.capture_allowed is True
    assert len(db.get_input_events_between(0, 2_000_000_000)) == 1


def test_tray_menu_hides_retired_local_workflows(tmp_path) -> None:
    clock = Clock(datetime(2026, 11, 9, 10, 0, 0))
    tracker, db = _tracker(tmp_path, clock)
    app = TrayApp(db, tracker.config, tracker)

    labels = [
        str(item.text).casefold()
        for item in app._build_menu().items
        if getattr(item, "text", None)
    ]
    assert not any(
        word in label
        for label in labels
        for word in ("meeting", "break", "project", "export", "half-day")
    )
    # Overtime is handled by the mobile app and the Server only: no tray entry.
    assert not any("overtime" in label for label in labels)


def test_a_blocked_remote_session_is_recorded_anyway(tmp_path) -> None:
    """Decision 1a: a remote session is recorded even with ``trackerAllowed: false``.

    The 2026-12-12 rule kept the device silent for a project whose desktop
    tracker read off; decision 1a removed the flag as a recording condition, so
    the session produces input events and outbox rows like any other.
    """
    clock = Clock(datetime(2026, 11, 9, 10, 0, 0))
    tracker, db = _tracker(tmp_path, clock)
    tracker.set_remote_work_snapshot(
        attendance_id="900",
        project_id="25",
        project_name="ERP Project",
        active=True,
        tracker_allowed=False,
    )
    tracker.set_server_eligible(True)
    tracker.set_clocked_in(True)

    tracker._tick()
    assert len(db.get_input_events_between(0, 2_000_000_000)) == 1
    assert db.get_due_remote_event_outbox() != []


def test_server_tracking_disabled_blocks_capture_and_remote_upload(tmp_path) -> None:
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
    tracker.set_server_tracking_enabled(False)

    tracker._tick()
    details = db.get_input_events_with_remote_details(0, 2_000_000_000)
    assert details == []
    assert db.get_due_remote_event_outbox() == []


def test_server_app_tracking_disabled_uses_disabled_app_name(tmp_path) -> None:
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
    tracker.set_server_tracking_enabled(True)
    tracker.set_server_app_tracking_enabled(False)

    tracker._tick()
    details = db.get_input_events_with_remote_details(0, 2_000_000_000)
    assert details
    assert details[0][1] == "Disabled"


def test_discard_prohibited_session_deletes_only_its_time_window(tmp_path) -> None:
    db = Database(tmp_path / "data.db")
    db.record_input_event(899, app_name="before.exe")
    db.record_input_event(
        900,
        app_name="inside.exe",
        remote_attendance_id="900",
        remote_project_id="25",
        remote_project_name="ERP Project",
    )
    db.record_input_event(950, app_name="unattributed-inside.exe")
    db.record_input_event(1001, app_name="after.exe")

    db.discard_remote_activity("900")

    assert [row[1] for row in db.get_input_events_with_remote_details(0, 2_000_000_000)] == [
        "before.exe",
        "unattributed-inside.exe",
        "after.exe",
    ]


def test_allowed_remote_session_attaches_server_attribution(tmp_path) -> None:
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
    details = db.get_input_events_with_remote_details(0, 2_000_000_000)
    assert details[0][4] == "900"
    assert len(db.get_due_remote_event_outbox()) == 1


def _eligibility_app(*, snapshot, load_state, hello_received, attendance_state, attendance_status, attendance_received):
    class _Tracker:
        server_eligible = False
        remote_session_collection_allowed = True
        server_tracking_enabled = False
        server_app_tracking_enabled = False
        # `_apply_attendance_clock` keeps a clock-in the hub still reports as
        # open when /state is unreachable.
        remote_work_session_active = False
        # _apply_attendance_clock reads the current value before mirroring the
        # server attendance state into it.
        clocked_in = False
        session_today = False

        def set_server_eligible(self, eligible: bool) -> None:
            self.server_eligible = eligible

        def set_server_tracking_enabled(self, enabled: bool) -> None:
            self.server_tracking_enabled = enabled

        def set_server_app_tracking_enabled(self, enabled: bool) -> None:
            self.server_app_tracking_enabled = enabled

        def set_clocked_in(self, clocked_in: bool) -> None:
            self.clocked_in = bool(clocked_in)

        def set_session_today(self, session_today: bool) -> None:
            self.session_today = bool(session_today)

    app = object.__new__(TrayApp)
    app.launch_mode = "autostart"
    app._server_state_lock = threading.RLock()
    app._server_snapshot = snapshot
    app._server_load_state = load_state
    app._hello_received_monotonic = hello_received
    app._attendance_state = attendance_state
    app._attendance_state_status = attendance_status
    app._attendance_state_received_monotonic = attendance_received
    app._settings_received_monotonic = hello_received
    app._last_eligibility_reason = None
    app.config = SimpleNamespace(language="en")
    app.tracker = _Tracker()
    return app


def test_fresh_clock_in_is_stopped_when_tracking_policy_is_unknown() -> None:
    attendance_state = SimpleNamespace(
        attendance_active=True,
        can_clock_in_with_overtime=False,
        overtime_request_id=None,
    )
    app = _eligibility_app(
        snapshot=None,
        load_state="offline",
        hello_received=None,
        attendance_state=attendance_state,
        attendance_status="ready",
        attendance_received=time.monotonic(),
    )

    TrayApp._evaluate_capture_eligibility(app)

    assert app.tracker.server_eligible is False
    assert app.tracker.server_tracking_enabled is False


def test_fresh_shift_alone_cannot_authorize_without_attendance() -> None:
    now = datetime.now(timezone.utc)
    shift = SimpleNamespace(
        is_day_off=False,
        start_utc=(now - timedelta(minutes=5)).isoformat(),
        end_utc=(now + timedelta(minutes=5)).isoformat(),
    )
    app = _eligibility_app(
        snapshot=SimpleNamespace(
            shift=shift,
            settings=SimpleNamespace(tracking_enabled=True, app_tracking=True),
        ),
        load_state="ready",
        hello_received=time.monotonic(),
        attendance_state=None,
        attendance_status="error",
        attendance_received=None,
    )

    TrayApp._evaluate_capture_eligibility(app)

    # A shift window is not attendance: without a fresh clock-in state the
    # client must not enable capture.
    assert app.tracker.server_eligible is False
    assert app.tracker.clocked_in is False


def test_expired_attendance_authority_does_not_open_autostart_gate() -> None:
    attendance_state = SimpleNamespace(
        attendance_active=True,
        can_clock_in_with_overtime=True,
        overtime_request_id="overtime-1",
    )
    app = _eligibility_app(
        snapshot=None,
        load_state="offline",
        hello_received=None,
        attendance_state=attendance_state,
        attendance_status="ready",
        attendance_received=time.monotonic() - 10_000,
    )

    TrayApp._evaluate_capture_eligibility(app)

    assert app.tracker.server_eligible is False


def test_stale_tracking_settings_cannot_reopen_capture() -> None:
    now = datetime.now(timezone.utc)
    shift = SimpleNamespace(
        is_day_off=False,
        start_utc=(now - timedelta(minutes=5)).isoformat(),
        end_utc=(now + timedelta(minutes=5)).isoformat(),
    )
    app = _eligibility_app(
        snapshot=SimpleNamespace(
            shift=shift,
            settings=SimpleNamespace(tracking_enabled=True, app_tracking=True),
        ),
        load_state="ready",
        hello_received=time.monotonic() - 10_000,
        attendance_state=None,
        attendance_status="error",
        attendance_received=None,
    )

    TrayApp._evaluate_capture_eligibility(app)

    assert app.tracker.server_eligible is False
    assert app.tracker.server_tracking_enabled is False


@pytest.mark.parametrize(
    ("timeline_version", "expected_cached"),
    [(7, True), (6, False), (None, False)],
)
def test_day_final_refresh_caches_only_the_announced_version(
    timeline_version: int | None,
    expected_cached: bool,
) -> None:
    timeline = TrackerDayTimeline(
        employee_id="employee-1",
        work_date="2026-11-28",
        is_final=True,
        final_at_utc="2026-11-29T15:30:00.000Z",
        result_version=timeline_version,
        segments=(),
        payload={},
    )
    app = object.__new__(TrayApp)
    app.api_client = SimpleNamespace(get_tracker_timeline=lambda _day: timeline)
    app._server_state_lock = threading.RLock()
    app._official_day_timelines = {}

    TrayApp._refresh_finalized_day(
        app,
        {
            "workDate": "2026-11-28",
            "finalAtUtc": "2026-11-29T15:30:00.000Z",
            "resultVersion": 7,
        },
    )

    assert ("2026-11-28" in app._official_day_timelines) is expected_cached


def test_day_final_hub_event_is_forwarded() -> None:
    received: list[dict] = []
    client = tts_signalr.TrackerSignalRClient(
        SimpleNamespace(session=SimpleNamespace(profile=SimpleNamespace(device_id="device"))),
        on_hello=lambda _data: None,
        on_session_changed=lambda _session: None,
        on_settings_changed=lambda _settings: None,
        on_relogin_required=lambda _reason: None,
        on_status_changed=lambda _status: None,
        on_day_final=received.append,
    )

    client.handle_day_final([{"workDate": "2026-11-28", "finalAtUtc": "2026-11-29T15:30:00Z", "resultVersion": 7}])
    assert received == [
        {"workDate": "2026-11-28", "finalAtUtc": "2026-11-29T15:30:00.000Z", "resultVersion": 7}
    ]

    # A malformed payload is ignored instead of changing local state.
    client.handle_day_final([None])
    assert len(received) == 1
