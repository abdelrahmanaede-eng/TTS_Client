"""Tests for Desktop Remote Overtime (Start / Stop / Auto clock-out)."""

from __future__ import annotations

import time
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from time_tracker.core.config import Config
from time_tracker.core.database import Database
from time_tracker.core.tracker import ActivityTracker
from time_tracker.localization.i18n import t
from time_tracker.system.tts_api import (
    TrackerApiError,
    TrackerAttendancePlan,
    TrackerAttendanceState,
    TrackerClockInResult,
    TrackerClockOutResult,
    TrackerHelloData,
    TrackerOvertimeRequest,
    TrackerProjectOption,
    TrackerWorkSession,
)
from time_tracker.ui import tray as tray_module
from time_tracker.ui.tray import TrayApp


OPTION = TrackerProjectOption(
    project_id=123,
    name="Remote Project",
    work_type="remote",
    is_flexible=True,
    work_from_home_allowed=True,
    flexible_on_site=False,
    wfh_request_id=None,
    pending_wfh_request_id=None,
)


def _make_tray(tmp_path: Path) -> tuple[TrayApp, MagicMock, list[tuple[str, str]]]:
    db = Database(tmp_path / "data.db")
    config = Config(language="en", grace_period_seconds=180)
    tracker = ActivityTracker(db, config)
    api = MagicMock()
    notifications: list[tuple[str, str]] = []
    app = TrayApp(db, config, tracker, auth_session=MagicMock(), api_client=api)
    app._on_notification = lambda msg, title="": notifications.append((msg, title))
    return app, api, notifications


def _set_server_state(
    app: TrayApp,
    *,
    active: bool = True,
    request_id: str | None = "456",
    attendance_id: str | None = "900",
    age_seconds: float = 0.0,
) -> None:
    state = TrackerAttendanceState(
        state="CLOCKED_IN" if active else "CLOCKED_OUT",
        attendance_id=attendance_id,
        clock_out_at_utc=None if active else "2026-11-30T15:00:00Z",
        can_clock_in_with_overtime=bool(request_id),
        overtime_request_id=request_id,
        evaluated_at_utc=None,
    )
    session = None
    if active and attendance_id:
        session = TrackerWorkSession(
            attendance_id=attendance_id,
            project_id="123",
            project_name="Remote Project",
            check_in_utc=None,
            is_open=True,
            tracker_allowed=True,
        )
    with app._server_state_lock:
        app._attendance_state = state
        app._attendance_state_status = "ready"
        app._attendance_state_received_monotonic = time.monotonic() - age_seconds
        app._server_snapshot = TrackerHelloData(session, None, None, (), None)
        app._server_load_state = "ready"


def test_active_overtime_is_derived_only_from_fresh_server_state(tmp_path: Path) -> None:
    app, _, _ = _make_tray(tmp_path)
    assert app._active_overtime() is None

    _set_server_state(app)
    assert app._active_overtime() == ("900", "456")

    _set_server_state(app, request_id=None)
    assert app._active_overtime() is None

    _set_server_state(app, age_seconds=tray_module.SERVER_AUTHORITY_MAX_AGE_SECONDS + 10)
    assert app._active_overtime() is None


def test_menu_swaps_start_for_stop_while_overtime_is_active(tmp_path: Path) -> None:
    app, _, _ = _make_tray(tmp_path)
    labels = [str(item.text) for item in app._build_menu().items]
    assert t("action_start_overtime", "en") in labels
    assert not any("Stop Overtime" in label for label in labels)

    _set_server_state(app)
    labels = [str(item.text) for item in app._build_menu().items]
    assert t("action_stop_overtime", "en", project="Remote Project") in labels
    assert t("action_start_overtime", "en") not in labels


def test_start_overtime_sequence_creates_request_then_clocks_in(tmp_path: Path) -> None:
    app, api, _ = _make_tray(tmp_path)
    events: list[tuple[object, ...]] = []

    def create(project_id: int, reason: str) -> TrackerOvertimeRequest:
        events.append(("create", project_id, reason))
        return TrackerOvertimeRequest(456, "afterShift", "pending", reason, True, project_id, "remote")

    def clock_in(project_id: int, request_id: int) -> TrackerClockInResult:
        events.append(("clock_in", project_id, request_id))
        return TrackerClockInResult(True, "900", str(project_id), None)

    api.create_overtime_request.side_effect = create
    api.clock_in_remote_overtime.side_effect = clock_in
    app._refresh_capture_authority = lambda: events.append(("refresh",))  # type: ignore[method-assign]
    app._start_server_request = lambda load_hello: events.append(("start_server", load_hello))  # type: ignore[method-assign]
    app._on_server_state_change = lambda: None  # type: ignore[method-assign]

    errors: list[str] = []
    closed: list[bool] = []
    app._remote_overtime_worker(
        OPTION,
        "Hotfix",
        None,
        errors.append,
        lambda: closed.append(True),
    )

    assert events == [
        ("create", 123, "Hotfix"),
        ("clock_in", 123, 456),
        ("refresh",),
        ("start_server", False),
    ]
    assert errors == []
    assert closed == [True]


def test_start_is_blocked_while_overtime_is_active(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    app, api, _ = _make_tray(tmp_path)
    _set_server_state(app)
    dialogs: list[object] = []
    infos: list[tuple[str, str]] = []
    monkeypatch.setattr(
        tray_module,
        "show_remote_overtime_dialog_async",
        lambda *args, **kwargs: dialogs.append((args, kwargs)),
    )
    monkeypatch.setattr(
        tray_module,
        "show_info_dialog_async",
        lambda title, message, **kwargs: infos.append((title, message)),
    )

    app._start_remote_overtime()

    assert dialogs == []
    assert infos == [(t("remote_ot_error_title", "en"), t("remote_ot_project_change_blocked", "en"))]
    api.create_overtime_request.assert_not_called()


def test_recovery_reuses_pending_request_without_duplicating(tmp_path: Path) -> None:
    app, api, _ = _make_tray(tmp_path)
    events: list[tuple[object, ...]] = []

    def clock_in(project_id: int, request_id: int) -> TrackerClockInResult:
        events.append(("clock_in", project_id, request_id))
        return TrackerClockInResult(True, "900", str(project_id), None)

    api.clock_in_remote_overtime.side_effect = clock_in
    app._refresh_capture_authority = lambda: None  # type: ignore[method-assign]
    app._start_server_request = lambda load_hello: None  # type: ignore[method-assign]
    app._on_server_state_change = lambda: None  # type: ignore[method-assign]

    app._remote_overtime_worker(OPTION, "Hotfix", "456", lambda msg: None, lambda: None)

    api.create_overtime_request.assert_not_called()
    assert events == [("clock_in", 123, 456)]


def test_on_site_project_is_sent_to_the_server_instead_of_refused(
    tmp_path: Path,
) -> None:
    """INT-006 (2026-12-09): the Server authorizes the session, not the client.

    An on-site project used to be refused here, which hid a legitimate remote
    overtime from an employee whose plan says on site. The client now sends the
    clock-in and lets the Server's answer decide.
    """
    app, api, _ = _make_tray(tmp_path)
    api.create_overtime_request.return_value = TrackerOvertimeRequest(
        456, "afterShift", "pending", "reason", True, 123, "onSite"
    )
    errors: list[str] = []

    app._remote_overtime_worker(OPTION, "reason", None, errors.append, lambda: None)

    api.clock_in_remote_overtime.assert_called_once_with(123, 456)
    assert errors == []


def test_dialog_receives_every_project_and_the_pending_request(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, api, _ = _make_tray(tmp_path)
    offered = [
        OPTION,
        TrackerProjectOption(456, "Office", "on_site", False, True, False, None, None),
    ]

    def fake_options():
        """The real client returns everything the Server offers, unfiltered."""
        return list(offered)

    api.get_clock_in_options.side_effect = fake_options
    state = TrackerAttendanceState(
        state="CLOCKED_OUT",
        attendance_id=None,
        clock_out_at_utc="2026-11-30T14:00:00Z",
        can_clock_in_with_overtime=True,
        overtime_request_id="789",
        evaluated_at_utc=None,
    )
    with app._server_state_lock:
        app._attendance_state = state
    calls: list[dict[str, object]] = []
    monkeypatch.setattr(
        tray_module,
        "show_remote_overtime_dialog_async",
        lambda options, on_start, **kwargs: calls.append({"options": options, **kwargs}),
    )
    app._refresh_capture_authority = lambda: True  # type: ignore[method-assign]

    app._prepare_remote_overtime_dialog()

    assert len(calls) == 1
    # INT-006 (2026-12-09): the session's trackerAllowed decides what is
    # recorded, so an on-site project is a legitimate overtime project too and
    # is no longer hidden from the picker.
    api.get_clock_in_options.assert_called_once_with()
    assert [option.project_id for option in calls[0]["options"]] == [123, 456]
    assert calls[0]["pending_overtime_request_id"] == "789"


def test_overtime_says_why_when_the_server_offers_no_project(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, api, _ = _make_tray(tmp_path)
    api.get_clock_in_options.return_value = []
    shown: list[tuple[str, str]] = []
    monkeypatch.setattr(
        tray_module,
        "show_info_dialog_async",
        lambda title, message, **kwargs: shown.append((title, message)),
    )
    monkeypatch.setattr(
        tray_module,
        "show_remote_overtime_dialog_async",
        lambda *a, **k: pytest.fail("the picker must not open with no project"),
    )
    app._refresh_capture_authority = lambda: True  # type: ignore[method-assign]

    app._prepare_remote_overtime_dialog()

    assert shown == [
        (t("remote_ot_error_title", "en"), t("overtime.no_project_available", "en"))
    ]


def test_stop_overtime_sequence_flush_clock_out_upload_and_cache_clear(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    app, api, _ = _make_tray(tmp_path)
    events: list[tuple[object, ...]] = []

    app._remote_collector.flush = lambda ts, att: events.append(("flush", att))  # type: ignore[method-assign]
    uploader = app._remote_uploader
    assert uploader is not None
    uploader.upload_pending = lambda force: events.append(("upload", force))  # type: ignore[method-assign]
    app._refresh_capture_authority = lambda: events.append(("refresh",))  # type: ignore[method-assign]
    app._sync_remote_work_snapshot = lambda session, source: events.append(("sync", source))  # type: ignore[method-assign]
    app._update_remote_sync_status = lambda failed: events.append(("sync_status", failed))  # type: ignore[method-assign]
    monkeypatch.setattr(tray_module, "clear_dashboard_cache", lambda: events.append(("clear_cache",)))
    app._on_server_state_change = lambda: None  # type: ignore[method-assign]

    clock_out_calls: list[dict[str, object]] = []
    api.clock_out_remote.side_effect = lambda att, **kwargs: (
        events.append(("clock_out", att))
        or clock_out_calls.append({"att": att, **kwargs})
        or TrackerClockOutResult(True, str(att), None, None)
    )

    assert app._stop_overtime_worker("900", "456") is True

    assert events == [
        ("flush", "900"),
        ("clock_out", 900),
        ("upload", True),
        ("sync_status", False),
        ("refresh",),
        ("sync", "clock_out"),
        ("clear_cache",),
    ]
    # The menu's Stop keeps its own wording and its unbounded (foreground) call;
    # the quit path is the one that overrides both.
    assert clock_out_calls == [
        {"att": 900, "reason": "Stopped overtime from TTS Desktop", "timeout": None}
    ]


def test_clock_out_failure_keeps_retry_available_and_local_outbox(
    tmp_path: Path,
) -> None:
    app, api, notifications = _make_tray(tmp_path)
    _set_server_state(app)
    events: list[tuple[object, ...]] = []
    app._remote_collector.flush = lambda ts, att: events.append(("flush", att))  # type: ignore[method-assign]
    uploader = app._remote_uploader
    assert uploader is not None
    uploader.upload_pending = lambda force: events.append(("upload", force))  # type: ignore[method-assign]
    api.clock_out_remote.side_effect = TrackerApiError(None, "network_error", "offline")
    app._refresh_capture_authority = lambda: events.append(("refresh",))  # type: ignore[method-assign]
    app._on_server_state_change = lambda: None  # type: ignore[method-assign]

    assert app._stop_overtime_worker("900", "456") is False

    assert events == [("flush", "900"), ("refresh",)]
    assert notifications == [(t("overtime.network_error", "en"), t("remote_ot_error_title", "en"))]
    # Server state was untouched, so the Stop action stays available for retry.
    assert app._active_overtime() == ("900", "456")


# ---------------------------------------------------------------------------
# The two rules: nothing open, and never inside working hours
# ---------------------------------------------------------------------------

ALL_DAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")


def _plan(
    project_id: str = "123",
    clock_in: str = "13:00",
    clock_out: str = "17:00",
    name: str = "Remote Project",
) -> TrackerAttendancePlan:
    return TrackerAttendancePlan(
        project_id=project_id,
        project_name=name,
        time_zone_id="UTC",
        work_type="remote",
        tracker_allowed=True,
        plan_name=None,
        plan_type=None,
        clock_in=clock_in,
        clock_out=clock_out,
        working_days=ALL_DAYS,
    )


def _clocked_out(app: TrayApp) -> None:
    """The employee is signed in with nothing open and no pending request."""
    _set_server_state(app, active=False, request_id=None)


def test_start_is_refused_while_a_session_is_already_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, api, _ = _make_tray(tmp_path)
    # Clocked in on the mobile, no overtime: an overtime request would open a
    # second attendance, so it must be refused before the picker is even built.
    # The check runs in the worker, after it refreshes the attendance state (F8),
    # so the test drives the worker instead of the menu click.
    _set_server_state(app, request_id=None)
    dialogs: list[object] = []
    infos: list[tuple[str, str]] = []
    monkeypatch.setattr(
        tray_module,
        "show_remote_overtime_dialog_async",
        lambda *args, **kwargs: dialogs.append((args, kwargs)),
    )
    monkeypatch.setattr(
        tray_module,
        "show_info_dialog_async",
        lambda title, message, **kwargs: infos.append((title, message)),
    )
    app._refresh_capture_authority = lambda: True  # type: ignore[method-assign]

    app._prepare_remote_overtime_dialog_inner()

    assert dialogs == []
    assert infos == [
        (
            t("overtime.not_available_title", "en"),
            t("overtime.clocked_in_blocked", "en", project="Remote Project"),
        )
    ]
    api.get_clock_in_options.assert_not_called()


def test_start_overtime_refreshes_before_refusing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """F8 (E2E 2026-12-11): right after a clock-out the cached state still said
    "clocked in", and Start Overtime was refused with 'You are clocked in on
    "None"' for up to SERVER_AUTHORITY_MAX_AGE_SECONDS. The refusal must come
    from a fresh read, and the stale Hello snapshot must not override it."""
    app, api, _ = _make_tray(tmp_path)
    # The cache and the snapshot both still say "clocked in"…
    _set_server_state(app)
    # …but the Server, asked again, says the session is closed.
    api.get_attendance_state.return_value = TrackerAttendanceState(
        state="CLOCKED_OUT",
        attendance_id="900",
        clock_out_at_utc="2026-12-07T16:00:00Z",
        can_clock_in_with_overtime=False,
        overtime_request_id=None,
        evaluated_at_utc=None,
    )
    api.get_clock_in_options.return_value = [OPTION]
    with app._server_state_lock:
        app._remote_plans = (_plan("123", "09:00", "17:00"),)
    monkeypatch.setattr(
        tray_module, "utc_now", lambda: datetime(2026, 12, 7, 18, 0, tzinfo=timezone.utc)
    )
    infos: list[tuple[str, str]] = []
    monkeypatch.setattr(
        tray_module,
        "show_info_dialog_async",
        lambda title, message, **kwargs: infos.append((title, message)),
    )
    offered: list[list[int]] = []
    monkeypatch.setattr(
        tray_module,
        "show_remote_overtime_dialog_async",
        lambda options, *args, **kwargs: offered.append([option.project_id for option in options]),
    )

    app._prepare_remote_overtime_dialog_inner()

    api.get_attendance_state.assert_called_once_with()
    assert infos == [], "a fresh 'clocked out' must not be refused"
    assert offered == [[123]]


def test_picker_skips_a_project_that_is_inside_its_working_hours(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, api, _ = _make_tray(tmp_path)
    _clocked_out(app)
    evening = TrackerProjectOption(456, "Evening", "remote", False, True, False, None, None)
    api.get_clock_in_options.return_value = [OPTION, evening]
    with app._server_state_lock:
        app._remote_plans = (
            _plan("123", "13:00", "17:00"),
            # 16:00-23:00, not 20:00-23:00: at 15:00 the evening shift is one
            # hour away, so it is inside the Server's before-shift window. A
            # shift five hours away would be dropped by the window rule below
            # and this test would be measuring the wrong rule.
            _plan("456", "16:00", "23:00", name="Evening"),
        )
    app._refresh_capture_authority = lambda: True  # type: ignore[method-assign]
    monkeypatch.setattr(
        tray_module, "utc_now", lambda: datetime(2026, 12, 7, 15, 0, tzinfo=timezone.utc)
    )
    offered: list[list[int]] = []
    monkeypatch.setattr(
        tray_module,
        "show_remote_overtime_dialog_async",
        lambda options, *args, **kwargs: offered.append([option.project_id for option in options]),
    )

    app._prepare_remote_overtime_dialog_inner()

    # 15:00 is inside 13:00-17:00, so that project is work time, not overtime.
    assert offered == [[456]]


def test_picker_explains_when_every_project_is_inside_its_working_hours(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, api, _ = _make_tray(tmp_path)
    _clocked_out(app)
    api.get_clock_in_options.return_value = [OPTION]
    with app._server_state_lock:
        app._remote_plans = (_plan("123", "09:00", "17:00"),)
    app._refresh_capture_authority = lambda: True  # type: ignore[method-assign]
    monkeypatch.setattr(
        tray_module, "utc_now", lambda: datetime(2026, 12, 7, 15, 0, tzinfo=timezone.utc)
    )
    infos: list[tuple[str, str]] = []
    monkeypatch.setattr(
        tray_module,
        "show_info_dialog_async",
        lambda title, message, **kwargs: infos.append((title, message)),
    )
    monkeypatch.setattr(
        tray_module,
        "show_remote_overtime_dialog_async",
        lambda *args, **kwargs: pytest.fail("no project is available for overtime"),
    )

    app._prepare_remote_overtime_dialog_inner()

    assert infos == [
        (
            t("overtime.not_available_title", "en"),
            t("overtime.working_hours_blocked", "en", projects="Remote Project (9:00 AM-5:00 PM)"),
        )
    ]


def test_picker_skips_a_project_outside_the_before_after_shift_window(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Bug F10 (E2E 2026-12-11): at night the picker offered a 09:00-17:00
    project, the employee wrote a reason, and Start then said
    ``overtime.outside_window``. The Server only accepts a request up to two
    hours before the shift or after it, so the picker must not offer it."""
    app, api, _ = _make_tray(tmp_path)
    _clocked_out(app)
    api.get_clock_in_options.return_value = [OPTION]
    with app._server_state_lock:
        app._remote_plans = (_plan("123", "09:00", "17:00"),)
    app._refresh_capture_authority = lambda: True  # type: ignore[method-assign]
    monkeypatch.setattr(
        tray_module, "utc_now", lambda: datetime(2026, 12, 7, 22, 0, tzinfo=timezone.utc)
    )
    infos: list[tuple[str, str]] = []
    monkeypatch.setattr(
        tray_module,
        "show_info_dialog_async",
        lambda title, message, **kwargs: infos.append((title, message)),
    )
    monkeypatch.setattr(
        tray_module,
        "show_remote_overtime_dialog_async",
        lambda *args, **kwargs: pytest.fail("the project is outside its overtime window"),
    )

    app._prepare_remote_overtime_dialog_inner()

    assert infos == [
        (
            t("overtime.not_available_title", "en"),
            t(
                "overtime.shift_window_blocked",
                "en",
                projects="Remote Project (9:00 AM-5:00 PM)",
                before=2,
                after=2,
            ),
        )
    ]


def test_picker_keeps_a_project_whose_shift_is_two_hours_away(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The boundary is the Server's: 120 minutes before the start is still inside
    # the window, so it must stay selectable.
    app, api, _ = _make_tray(tmp_path)
    _clocked_out(app)
    api.get_clock_in_options.return_value = [OPTION]
    with app._server_state_lock:
        app._remote_plans = (_plan("123", "09:00", "17:00"),)
    app._refresh_capture_authority = lambda: True  # type: ignore[method-assign]
    monkeypatch.setattr(
        tray_module, "utc_now", lambda: datetime(2026, 12, 7, 7, 0, tzinfo=timezone.utc)
    )
    offered: list[list[int]] = []
    monkeypatch.setattr(
        tray_module,
        "show_remote_overtime_dialog_async",
        lambda options, *args, **kwargs: offered.append([option.project_id for option in options]),
    )

    app._prepare_remote_overtime_dialog_inner()

    assert offered == [[123]]


def test_submit_refuses_when_the_working_day_started_meanwhile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The picker can sit on screen until 13:00; the filed request must still be
    # judged by the clock at the moment of filing.
    app, api, _ = _make_tray(tmp_path)
    with app._server_state_lock:
        app._remote_plans = (_plan("123", "13:00", "17:00"),)
    monkeypatch.setattr(
        tray_module, "utc_now", lambda: datetime(2026, 12, 7, 13, 5, tzinfo=timezone.utc)
    )
    errors: list[str] = []

    app._remote_overtime_worker(OPTION, "Hotfix", None, errors.append, lambda: None)

    api.create_overtime_request.assert_not_called()
    api.clock_in_remote_overtime.assert_not_called()
    assert errors == [
        t("overtime.working_hours_blocked", "en", projects="Remote Project (1:00 PM-5:00 PM)")
    ]


def test_submit_refuses_when_a_session_was_opened_from_the_phone(
    tmp_path: Path,
) -> None:
    app, api, _ = _make_tray(tmp_path)
    _set_server_state(app, request_id=None)
    errors: list[str] = []

    app._remote_overtime_worker(OPTION, "Hotfix", None, errors.append, lambda: None)

    api.create_overtime_request.assert_not_called()
    assert errors == [t("overtime.clocked_in_blocked", "en", project="Remote Project")]


def test_submit_still_works_outside_the_working_hours(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, api, _ = _make_tray(tmp_path)
    with app._server_state_lock:
        app._remote_plans = (_plan("123", "13:00", "17:00"),)
    monkeypatch.setattr(
        tray_module, "utc_now", lambda: datetime(2026, 12, 7, 18, 0, tzinfo=timezone.utc)
    )
    api.create_overtime_request.return_value = TrackerOvertimeRequest(
        456, "afterShift", "pending", "Hotfix", True, 123, "remote"
    )
    api.clock_in_remote_overtime.return_value = TrackerClockInResult(True, "900", "123", None)
    app._refresh_capture_authority = lambda: True  # type: ignore[method-assign]
    app._start_server_request = lambda load_hello: None  # type: ignore[method-assign]
    app._on_server_state_change = lambda: None  # type: ignore[method-assign]
    closed: list[bool] = []
    errors: list[str] = []

    app._remote_overtime_worker(OPTION, "Hotfix", None, errors.append, lambda: closed.append(True))

    assert errors == []
    assert closed == [True]