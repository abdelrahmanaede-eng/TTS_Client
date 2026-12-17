"""Regression tests for the problems in the 2026-12-02 TTS test report.

Only the items owned by the Desktop team live here:

* #1 a phone clock-out must end the Desktop's "working remote" state even when
  the hub never publishes ``SessionChanged``;
* #6 a phone clock-in must switch the tray at once instead of waiting for the
  once-a-minute ``/state`` poll;
* #7 the work day must be labelled with the local date, not the UTC date of a
  shift that starts at midnight Cairo time;
* #8 the Desktop must use the Server's closed-session reason and its list of
  finished days (``Hello.days``);
* #14 a test run must never write backups into the real Documents folder.
"""

from __future__ import annotations

import os
import sqlite3
import threading
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

import time_tracker.core.database as database_module
from time_tracker.core.config import Config
from time_tracker.core.database import Database
from time_tracker.core.missing_clockin_state import MCState, MissingClockinStateMachine
from time_tracker.core.tracker import ActivityTracker
from time_tracker.system.tts_api import TrackerDayStatus, TrackerHelloData, parse_hello
from time_tracker.ui.tray import TrayApp


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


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


def _open_session(attendance_id: str = "900") -> SimpleNamespace:
    return SimpleNamespace(
        attendance_id=attendance_id,
        project_id="25",
        project_name="ERP Project",
        check_in_utc="2026-12-02T08:00:00.000Z",
        is_open=True,
        tracker_allowed=True,
        close_reason=None,
    )


def _closed_state(attendance_id: str | None = "900") -> SimpleNamespace:
    return SimpleNamespace(
        attendance_active=False,
        attendance_id=attendance_id,
        clock_out_at_utc="2026-12-02T17:00:00.000Z",
        can_clock_in_with_overtime=False,
        overtime_request_id=None,
        close_reason="mobileClockOut",
    )


def _hello(session: SimpleNamespace | None, shift: SimpleNamespace | None = None) -> TrackerHelloData:
    return TrackerHelloData(
        session=session,
        settings=SimpleNamespace(tracking_enabled=True, app_tracking=True),
        shift=shift,
        holidays=(),
        server_time_utc=None,
    )


def _shift_covering_now() -> SimpleNamespace:
    """A shift window around the real clock (the policy uses real UTC now)."""
    now = datetime.now(timezone.utc).replace(microsecond=0)
    return SimpleNamespace(
        shift_id=None,
        date=now.date().isoformat(),
        start_utc=(now - timedelta(hours=2)).isoformat().replace("+00:00", "Z"),
        end_utc=(now + timedelta(hours=2)).isoformat().replace("+00:00", "Z"),
        is_day_off=False,
        start=None,
        end=None,
        time_zone_id="Africa/Cairo",
    )


def _app(
    tracker: ActivityTracker,
    *,
    session: SimpleNamespace | None,
    attendance_state: SimpleNamespace | None = None,
    attendance_authoritative: bool = True,
    hello_age: float = 0.0,
    signalr_status: str = "disconnected",
    shift: SimpleNamespace | None = None,
) -> TrayApp:
    """A TrayApp wired for the eligibility/session code paths only."""
    app = object.__new__(TrayApp)
    app._server_state_lock = threading.RLock()
    app._server_snapshot = _hello(session, shift)
    app._server_load_state = "ready"
    app._hello_received_monotonic = time.monotonic() - hello_age
    app._settings_received_monotonic = time.monotonic() - hello_age
    app._attendance_state = attendance_state
    app._attendance_state_status = "ready" if attendance_authoritative else "error"
    app._attendance_state_received_monotonic = (
        time.monotonic() if attendance_authoritative else None
    )
    app._signalr_status = signalr_status
    app._last_eligibility_reason = None
    app._last_eligibility_logged = None
    app._missing_clockin_notified = False
    app._outside_shift_notified = False
    app._notified_overtime_ids = set()
    app._clockout_notifications_seen = set()
    app._offline_capture_notified = False
    app._notified_remote_active_ids = set()
    app._had_active_remote_session = True
    app.config = tracker.config
    app.tracker = tracker
    app.api_client = None
    app._notifications = []
    app._on_notification = lambda message, title: app._notifications.append((message, title))
    app._sync_missing_clockin_state = lambda **_kwargs: None
    app._sync_calls = []

    def _fake_sync(session_arg, source):  # noqa: ANN001 - test double
        app._sync_calls.append((session_arg, source))
        with app._server_state_lock:
            app._server_snapshot = _hello(session_arg)

    app._sync_remote_work_snapshot = _fake_sync
    return app


# ---------------------------------------------------------------------------
# #1 — a phone clock-out must end "working remote" without a push
# ---------------------------------------------------------------------------


def test_closed_attendance_ends_a_stale_remote_session(tmp_path) -> None:
    clock = Clock(datetime(2026, 12, 2, 18, 0, 0))
    tracker, _db = _tracker(tmp_path, clock)
    app = _app(tracker, session=_open_session(), attendance_state=_closed_state())

    allowed = app._evaluate_capture_eligibility()

    assert allowed is False
    assert app._sync_calls == [(None, "state_reconcile")]
    assert app._server_snapshot.session is None


def test_clock_out_for_another_attendance_keeps_the_open_session(tmp_path) -> None:
    clock = Clock(datetime(2026, 12, 2, 18, 0, 0))
    tracker, _db = _tracker(tmp_path, clock)
    app = _app(tracker, session=_open_session("901"), attendance_state=_closed_state("900"))

    app._evaluate_capture_eligibility()

    assert app._sync_calls == []
    assert app._server_snapshot.session is not None


def test_active_attendance_keeps_the_session(tmp_path) -> None:
    clock = Clock(datetime(2026, 12, 2, 10, 0, 0))
    tracker, _db = _tracker(tmp_path, clock)
    active = SimpleNamespace(
        attendance_active=True,
        attendance_id="900",
        clock_out_at_utc=None,
        can_clock_in_with_overtime=False,
        overtime_request_id=None,
    )
    app = _app(tracker, session=_open_session(), attendance_state=active)

    assert app._evaluate_capture_eligibility() is True
    assert app._sync_calls == []


def test_unreachable_state_keeps_an_open_session(tmp_path) -> None:
    """A stale /state must not end a remote session that legitimately spans days."""
    clock = Clock(datetime(2026, 12, 2, 10, 0, 0))
    tracker, _db = _tracker(tmp_path, clock)
    app = _app(
        tracker,
        session=_open_session(),
        attendance_state=_closed_state(),
        attendance_authoritative=False,
    )

    assert app._evaluate_capture_eligibility() is True
    assert app._sync_calls == []


# ---------------------------------------------------------------------------
# #6 — a phone clock-in reaches the tray immediately
# ---------------------------------------------------------------------------


def _state_machine(tmp_path) -> MissingClockinStateMachine:
    return MissingClockinStateMachine(
        opt_out_path=tmp_path / "opt_out.json",
        signal_path=tmp_path / "signal.json",
    )


def test_hub_session_marks_remote_active_before_state_catches_up(tmp_path) -> None:
    clock = Clock(datetime(2026, 12, 2, 10, 0, 0))
    tracker, _db = _tracker(tmp_path, clock)
    # The last /state answer predates the clock-in: nothing open, no clock-out.
    stale_state = SimpleNamespace(
        attendance_active=False,
        attendance_id=None,
        clock_out_at_utc=None,
        can_clock_in_with_overtime=False,
        overtime_request_id=None,
    )
    app = _app(
        tracker,
        session=_open_session(),
        attendance_state=stale_state,
        hello_age=5.0,
        shift=_shift_covering_now(),
    )
    app._mc_state_machine = _state_machine(tmp_path)
    app._sync_missing_clockin_state = TrayApp._sync_missing_clockin_state.__get__(app, TrayApp)

    app._evaluate_capture_eligibility()

    assert app._mc_state_machine.state == MCState.REMOTE_ACTIVE
    info = app._mc_state_machine.remote_active_info
    assert info is not None
    assert info.attendance_id == "900"
    assert info.project_name == "ERP Project"


# ---------------------------------------------------------------------------
# #7 — the work day is labelled with the local date
# ---------------------------------------------------------------------------


def test_shift_key_uses_the_local_work_date_for_a_midnight_shift() -> None:
    app = object.__new__(TrayApp)
    snapshot = SimpleNamespace(
        shift=SimpleNamespace(
            shift_id=None,
            date="2026-12-02",
            start_utc="2026-12-01T22:00:00.000Z",  # 00:00 on 2026-12-02 in Cairo
        )
    )

    assert app._get_current_shift_id(snapshot) == "2026-12-02"


def test_shift_key_falls_back_to_the_local_date_of_the_utc_start() -> None:
    app = object.__new__(TrayApp)
    snapshot = SimpleNamespace(
        shift=SimpleNamespace(
            shift_id=None,
            date=None,
            start_utc="2026-12-01T22:00:00.000Z",
        )
    )

    expected = (
        datetime.fromisoformat("2026-12-01T22:00:00+00:00").astimezone().date().isoformat()
    )
    assert app._get_current_shift_id(snapshot) == expected


# ---------------------------------------------------------------------------
# #8 — the Server's finished days and close reason are used
# ---------------------------------------------------------------------------


def test_hello_days_are_parsed_and_bad_entries_are_skipped() -> None:
    payload = {
        "session": None,
        "settings": {
            "trackingEnabled": True,
            "appTracking": True,
            "idleThresholdSeconds": 180,
            "presenceCheckMinutes": 3,
        },
        "shift": None,
        "holidays": [],
        "serverTimeUtc": "2026-12-02T09:00:00Z",
        "days": [
            {"workDate": "2026-11-30", "isFinal": True, "finalAtUtc": "2026-12-01T22:00:00Z", "resultVersion": 429},
            {"workDate": "2026-12-01", "isFinal": False, "finalAtUtc": None, "resultVersion": 0},
            {"workDate": "not-a-date", "isFinal": True},
            "junk",
        ],
    }

    hello = parse_hello(payload)

    assert [day.work_date for day in hello.days] == ["2026-11-30", "2026-12-01"]
    assert hello.days[0].is_final is True
    assert hello.days[0].result_version == 429


def test_hello_without_days_still_parses() -> None:
    payload = {
        "session": None,
        "settings": {
            "trackingEnabled": True,
            "appTracking": True,
            "idleThresholdSeconds": 180,
            "presenceCheckMinutes": 3,
        },
        "shift": None,
        "holidays": [],
        "serverTimeUtc": "2026-12-02T09:00:00Z",
    }

    assert parse_hello(payload).days == ()


def test_hello_parses_the_last_closed_session_and_ignores_overtime_decisions() -> None:
    """2026-12-02 contract: Hello replays the last close.

    Overtime is mobile/Server-owned now: a ``recentOvertimeDecisions`` list in
    the payload is ignored instead of parsed.
    """
    payload = {
        "session": None,
        "settings": {
            "trackingEnabled": True,
            "appTracking": True,
            "idleThresholdSeconds": 180,
            "presenceCheckMinutes": 3,
        },
        "shift": None,
        "holidays": [],
        "serverTimeUtc": "2026-12-06T09:00:00Z",
        "lastClosedSession": {
            "attendanceId": 912,
            "projectId": 4,
            "projectName": "ERP",
            "checkInUtc": "2026-12-06T07:00:00Z",
            "clockOutUtc": "2026-12-06T08:30:00Z",
            "closeReason": "autoClockOut",
            "closeSource": "shift_end",
        },
        "recentOvertimeDecisions": [
            {"requestId": 71, "status": "Rejected", "reason": "No budget"},
            {"requestId": 72, "status": "Approved"},
        ],
    }

    hello = parse_hello(payload)

    assert hello.last_closed_session is not None
    assert hello.last_closed_session.attendance_id == "912"
    assert hello.last_closed_session.project_name == "ERP"
    assert hello.last_closed_session.close_reason == "autoClockOut"
    assert hello.last_closed_session.close_source == "shift_end"
    assert not hasattr(hello, "recent_overtime_decisions")


def test_hello_ignores_unusable_close_and_decision_entries() -> None:
    """A broken addition must never reject an otherwise usable Hello."""
    payload = {
        "session": None,
        "settings": {
            "trackingEnabled": True,
            "appTracking": True,
            "idleThresholdSeconds": 180,
            "presenceCheckMinutes": 3,
        },
        "shift": None,
        "holidays": [],
        "serverTimeUtc": "2026-12-06T09:00:00Z",
        "lastClosedSession": {"projectName": "no id"},
        "recentOvertimeDecisions": [{"requestId": 5}, "junk"],
    }

    hello = parse_hello(payload)

    assert hello.last_closed_session is None
    assert not hasattr(hello, "recent_overtime_decisions")


def test_only_changed_finished_days_are_refreshed(tmp_path, monkeypatch) -> None:
    app = object.__new__(TrayApp)
    app._server_state_lock = threading.RLock()
    app.api_client = SimpleNamespace()
    refreshed: list[dict[str, Any]] = []

    def _refresh(payload: dict[str, Any]) -> bool:
        refreshed.append(payload)
        return True

    app._refresh_finalized_day = _refresh
    monkeypatch.setattr("time_tracker.ui.tray.threading.Thread", _InlineThread)

    days = (
        TrackerDayStatus("2026-11-30", True, "2026-12-01T22:00:00.000Z", 429),
        TrackerDayStatus("2026-12-01", False, None, 0),
    )

    app._apply_hello_days(days)
    assert [payload["workDate"] for payload in refreshed] == ["2026-11-30"]

    # The same version must not be fetched again on the next Hello.
    app._apply_hello_days(days)
    assert len(refreshed) == 1

    # A new version of that day is fetched again.
    app._apply_hello_days((TrackerDayStatus("2026-11-30", True, None, 430),))
    assert len(refreshed) == 2


def test_a_failed_day_refresh_is_retried_on_the_next_hello(tmp_path, monkeypatch) -> None:
    app = object.__new__(TrayApp)
    app._server_state_lock = threading.RLock()
    app.api_client = SimpleNamespace()
    attempts: list[str] = []
    app._refresh_finalized_day = lambda payload: attempts.append(payload["workDate"]) or False
    monkeypatch.setattr("time_tracker.ui.tray.threading.Thread", _InlineThread)

    day = TrackerDayStatus("2026-11-30", True, None, 429)
    app._apply_hello_days((day,))
    app._apply_hello_days((day,))

    assert attempts == ["2026-11-30", "2026-11-30"]


def test_a_closed_session_from_hello_reports_its_reason(tmp_path) -> None:
    clock = Clock(datetime(2026, 12, 2, 18, 0, 0))
    tracker, _db = _tracker(tmp_path, clock)
    app = _app(tracker, session=None)
    closed = SimpleNamespace(
        attendance_id="900",
        project_id="25",
        project_name="ERP Project",
        check_in_utc="2026-12-02T08:00:00.000Z",
        is_open=False,
        tracker_allowed=True,
        close_reason="autoClockOut",
    )

    app._report_closed_session_from_hello(closed, had_active_session=True)
    app._report_closed_session_from_hello(closed, had_active_session=True)

    assert len(app._notifications) == 1
    message, _title = app._notifications[0]
    assert "automatic" in message.casefold() or "تلقائي" in message


def test_a_closed_session_without_a_local_session_is_silent(tmp_path) -> None:
    clock = Clock(datetime(2026, 12, 2, 18, 0, 0))
    tracker, _db = _tracker(tmp_path, clock)
    app = _app(tracker, session=None)
    closed = SimpleNamespace(
        attendance_id="900",
        is_open=False,
        close_reason="mobileClockOut",
        project_name=None,
        project_id=None,
        check_in_utc=None,
        tracker_allowed=True,
    )

    app._report_closed_session_from_hello(closed, had_active_session=False)

    assert app._notifications == []


# ---------------------------------------------------------------------------
# #14 — tests never write into the real Documents folder
# ---------------------------------------------------------------------------


def test_backups_dir_honours_the_override(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("TIMETRACKER_BACKUPS_DIR", str(tmp_path / "backups"))

    assert database_module.get_backups_dir() == tmp_path / "backups"


def test_test_session_backups_are_not_in_documents() -> None:
    configured = os.environ.get("TIMETRACKER_BACKUPS_DIR", "")

    assert configured, "tests/conftest.py must point backups at a temporary folder"
    assert "Documents" not in Path(configured).parts


class _InlineThread:
    """Run ``threading.Thread(target=...)`` inline, so a test stays synchronous."""

    def __init__(self, target=None, args=(), **_kwargs) -> None:  # noqa: ANN001
        self._target = target
        self._args = args

    def start(self) -> None:
        if self._target is not None:
            self._target(*self._args)

    def join(self, timeout=None) -> None:  # noqa: ANN001
        return None

    def is_alive(self) -> bool:
        return False


# ---------------------------------------------------------------------------
# The real snapshot path: a reconciled close must not leave anything behind
# ---------------------------------------------------------------------------


def test_reconciled_close_clears_the_stored_session(tmp_path) -> None:
    """End-to-end through the real `_sync_remote_work_snapshot`."""
    clock = Clock(datetime(2026, 12, 2, 18, 0, 0))
    tracker, db = _tracker(tmp_path, clock)
    db.save_remote_work_session(
        attendance_id="900",
        project_id="25",
        project_name="ERP Project",
        check_in_utc="2026-12-02T08:00:00.000Z",
        is_open=True,
        tracker_allowed=True,
        source="hello",
    )
    app = _app(tracker, session=_open_session(), attendance_state=_closed_state())
    app.db = db
    app._remote_uploader = None
    app._remote_collector = None
    app._request_remote_flush = lambda attendance_id=None: None
    app._sync_remote_work_snapshot = TrayApp._sync_remote_work_snapshot.__get__(app, TrayApp)

    allowed = app._evaluate_capture_eligibility()

    assert allowed is False
    assert app._server_snapshot.session is None
    assert db.get_active_remote_work_session() is None
    assert tracker.remote_work_session_active is False


# ---------------------------------------------------------------------------
# #10 — remote work has no breaks (product decision, 2026-12-02)
# ---------------------------------------------------------------------------


def test_a_remote_session_never_creates_a_break(tmp_path) -> None:
    """Opening and closing a remote session must not leave a break behind."""
    clock = Clock(datetime(2026, 12, 2, 9, 0, 0))
    tracker, db = _tracker(tmp_path, clock)
    app = _app(tracker, session=None)
    app.db = db
    app._remote_uploader = None
    app._remote_collector = None
    app._request_remote_flush = lambda attendance_id=None: None
    app._sync_remote_work_snapshot = TrayApp._sync_remote_work_snapshot.__get__(app, TrayApp)

    app._sync_remote_work_snapshot(_open_session(), "signalr")
    app._sync_remote_work_snapshot(None, "signalr")

    with sqlite3.connect(db.db_path) as conn:
        breaks = conn.execute(
            "SELECT COUNT(*) FROM sessions WHERE session_type = 'break'"
        ).fetchone()[0]
    assert breaks == 0
    # The pause is the only local "stop working" state, and it is flagged as
    # such so the Server never counts it as break time.
    assert not any("break" in message.casefold() for message, _title in app._notifications)
