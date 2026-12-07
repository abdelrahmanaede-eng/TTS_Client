"""Tests for Desktop Remote Overtime (Start / Stop / Auto clock-out)."""

from __future__ import annotations

import time
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from time_tracker.core.config import Config
from time_tracker.core.database import Database
from time_tracker.core.tracker import ActivityTracker
from time_tracker.localization.i18n import t
from time_tracker.system.tts_api import (
    TrackerApiError,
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


def test_on_site_project_is_rejected_before_clock_in(tmp_path: Path) -> None:
    app, api, _ = _make_tray(tmp_path)
    api.create_overtime_request.return_value = TrackerOvertimeRequest(
        456, "afterShift", "pending", "reason", True, 123, "onSite"
    )
    errors: list[str] = []

    app._remote_overtime_worker(OPTION, "reason", None, errors.append, lambda: None)

    api.clock_in_remote_overtime.assert_not_called()
    assert errors == [t("overtime.work_type_mismatch", "en")]


def test_dialog_receives_only_remote_projects_and_pending_request(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, api, _ = _make_tray(tmp_path)
    offered = [
        OPTION,
        TrackerProjectOption(456, "Office", "on_site", False, True, False, None, None),
    ]

    def fake_options(*, remote_only: bool = True, exclude_on_site: bool = False):
        """Emulate the real client: work-from-home first, then remote-only."""
        options = list(offered)
        if remote_only:
            options = [option for option in options if option.work_from_home_allowed]
        if exclude_on_site:
            options = [option for option in options if not option.is_on_site]
        return options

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
    # Remote-only mode: the on-site project is never offered for overtime, even
    # though the Server accepts a remote clock-in on it.
    api.get_clock_in_options.assert_called_once_with(exclude_on_site=True)
    assert [option.project_id for option in calls[0]["options"]] == [123]
    assert calls[0]["pending_overtime_request_id"] == "789"


def test_overtime_says_why_when_remote_only_leaves_no_project(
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
        (t("remote_ot_error_title", "en"), t("overtime.work_type_mismatch", "en"))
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