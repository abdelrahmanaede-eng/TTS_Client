"""Tests for the tray's "why is recording off" line and the overtime guards.

Covers §5.1 of the 2026-12-06 review: one clear reason instead of a status the
employee has to interpret, an immediate outbox push when the hub reconnects, and
one overtime flow at a time.
"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock

import pytest

from time_tracker.core.config import Config
from time_tracker.core.database import Database
from time_tracker.core.remote_eligibility import CapturePolicy, Eligibility
from time_tracker.core.remote_upload import RemoteUploader
from time_tracker.core.tracker import ActivityTracker
from time_tracker.localization.i18n import t
from time_tracker.system.tts_api import (
    TrackerApiError,
    TrackerHelloData,
    TrackerProjectOption,
    TrackerServerSettings,
)
from time_tracker.system.tts_auth import TrackerAuthProfile, TrackerAuthSession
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


def _make_tray(tmp_path: Path) -> tuple[TrayApp, MagicMock, Database]:
    db = Database(tmp_path / "data.db")
    config = Config(language="en", grace_period_seconds=180)
    tracker = ActivityTracker(db, config)
    api = MagicMock()
    app = TrayApp(db, config, tracker, auth_session=MagicMock(), api_client=api)
    app._on_notification = lambda msg, title="": None
    return app, api, db


def _policy(**overrides: bool) -> CapturePolicy:
    base = {
        "eligibility": Eligibility(eligible=True, reason=None),
        "tracking_enabled": True,
        "app_tracking_enabled": True,
        "tracker_allowed": True,
        "remote_session_active": True,
        "server_reachable": True,
    }
    base.update(overrides)
    return CapturePolicy(**base)  # type: ignore[arg-type]


# ----------------------------------------------------------------------
# 5.1.1 — one clear reason
# ----------------------------------------------------------------------
@pytest.mark.parametrize(
    "overrides, expected",
    [
        ({}, None),
        ({"remote_session_active": False}, "no_session"),
        ({"tracking_enabled": False}, "tracking_off"),
        ({"tracker_allowed": False}, "project_blocked"),
        ({"server_reachable": False}, "offline"),
        # Priority: the first thing the employee can act on wins.
        ({"remote_session_active": False, "tracking_enabled": False}, "no_session"),
        ({"tracking_enabled": False, "server_reachable": False}, "tracking_off"),
    ],
)
def test_block_reason_names_the_first_condition_that_fails(overrides: dict, expected: str | None) -> None:
    assert _policy(**overrides).block_reason == expected


def test_every_reason_code_has_a_translation() -> None:
    for reason in ("no_session", "tracking_off", "project_blocked", "offline"):
        for lang in ("en", "ar"):
            text = t(f"reason_{reason}", lang)
            assert text != f"reason_{reason}", f"{reason} has no {lang} text"


def test_the_tooltip_says_why_recording_is_off(tmp_path: Path) -> None:
    app, _api, _db = _make_tray(tmp_path)
    app._capture_policy = _policy(remote_session_active=False)

    tooltip = app._format_tooltip()

    assert "no open Remote session" in tooltip
    # The original line is still there: the reason is an addition, not a swap.
    assert "BUSSMA_TTS" in tooltip


def test_the_tooltip_is_unchanged_while_recording_is_allowed(tmp_path: Path) -> None:
    app, _api, _db = _make_tray(tmp_path)
    app._capture_policy = _policy()

    tooltip = app._format_tooltip()

    assert "no open Remote session" not in tooltip
    assert tooltip.count("\n") == 0


def test_the_status_menu_shows_recording_state_and_last_sync(tmp_path: Path) -> None:
    app, _api, _db = _make_tray(tmp_path)
    app._capture_policy = _policy(tracker_allowed=False)

    def mt(key: str, lang_arg: str | None = None, **kwargs: object) -> str:
        return t(key, lang_arg or "en", **kwargs)

    menu = app._build_server_submenu(mt)
    labels = [str(getattr(item, "text", "")) for item in menu.items]

    assert any("Recording:" in label and "does not allow the tracker" in label for label in labels)
    assert any("Last sync:" in label for label in labels)


def test_last_sync_uses_the_uploader_timestamp(tmp_path: Path) -> None:
    app, _api, _db = _make_tray(tmp_path)
    from datetime import datetime, timezone

    uploader = MagicMock()
    uploader.last_success_utc = datetime(2026, 12, 7, 9, 31, tzinfo=timezone.utc)
    app._remote_uploader = uploader

    assert app._last_sync_text() != t("erp_last_sync_never", "en")


def test_last_sync_says_never_before_the_first_upload(tmp_path: Path) -> None:
    app, _api, _db = _make_tray(tmp_path)
    app._remote_uploader = MagicMock(last_success_utc=None)

    assert app._last_sync_text() == t("erp_last_sync_never", "en")


# ----------------------------------------------------------------------
# F2 — the employee row shows the name, not the login handle
# ----------------------------------------------------------------------
def _employee_row(app: TrayApp) -> str:
    def mt(key: str, lang_arg: str | None = None, **kwargs: object) -> str:
        return t(key, lang_arg or "en", **kwargs)

    labels = [str(getattr(item, "text", "")) for item in app._build_server_submenu(mt).items]
    return next(label for label in labels if label.startswith("Employee:"))


def test_the_employee_row_shows_the_name(tmp_path: Path) -> None:
    app, _api, _db = _make_tray(tmp_path)
    app.api_client = None
    app.auth_session = TrackerAuthSession(
        TrackerAuthProfile("tenant", "e2e.remote@bussma.com", "device-id", "device-token", "https://x"),
        "access-token",
        None,
        "employee-1",
        "e2e.remote",
        "e2e.remote@bussma.com",
    )
    app._employee_display_name = "Rana Remote"

    assert _employee_row(app) == "Employee: Rana Remote"


def test_the_employee_row_falls_back_to_the_handle(tmp_path: Path) -> None:
    """Until the name arrives (or on a Server that has none) the row is unchanged."""
    app, _api, _db = _make_tray(tmp_path)
    app.api_client = None
    app.auth_session = TrackerAuthSession(
        TrackerAuthProfile("tenant", "e2e.remote@bussma.com", "device-id", "device-token", "https://x"),
        "access-token",
        None,
        "employee-1",
        "e2e.remote",
        "e2e.remote@bussma.com",
    )

    assert _employee_row(app) == "Employee: e2e.remote (e2e.remote@bussma.com)"


def test_the_name_is_read_once_per_sign_in(tmp_path: Path) -> None:
    app, api, _db = _make_tray(tmp_path)
    api.get_employee_display_name.return_value = "Rana Remote"

    app._refresh_employee_name(api)
    app._refresh_employee_name(api)

    assert app._employee_display_name == "Rana Remote"
    api.get_employee_display_name.assert_called_once()


def test_a_failed_name_read_leaves_the_handle_in_place(tmp_path: Path) -> None:
    app, api, _db = _make_tray(tmp_path)
    api.get_employee_display_name.side_effect = TrackerApiError(404, "employee.not_found", "No such employee.")

    app._refresh_employee_name(api)

    assert app._employee_display_name is None



# ----------------------------------------------------------------------
# 5.1.2 — push the outbox as soon as the hub is back
# ----------------------------------------------------------------------
def test_a_hello_pushes_the_outbox_immediately(tmp_path: Path) -> None:
    app, _api, _db = _make_tray(tmp_path)
    app._request_remote_flush = MagicMock()

    hello = TrackerHelloData(
        session=None,
        settings=TrackerServerSettings(
            tracking_enabled=True,
            app_tracking=True,
            idle_threshold_seconds=180,
            presence_check_minutes=5,
        ),
        shift=None,
        holidays=(),
        server_time_utc=None,
    )
    app._on_signalr_hello(hello)

    app._request_remote_flush.assert_called_once_with()


def test_the_uploader_records_when_a_cycle_sent_something(tmp_path: Path) -> None:
    db = Database(tmp_path / "data.db")
    uploader = RemoteUploader(db, MagicMock())
    uploader.send_segments = MagicMock(return_value=2)  # type: ignore[method-assign]
    uploader.send_events = MagicMock(return_value=0)  # type: ignore[method-assign]
    uploader.send_client_sessions = MagicMock(return_value=0)  # type: ignore[method-assign]

    uploader.upload_pending()

    assert uploader.last_success_utc is not None


def test_an_empty_cycle_is_not_a_sync(tmp_path: Path) -> None:
    db = Database(tmp_path / "data.db")
    uploader = RemoteUploader(db, MagicMock())
    uploader.send_segments = MagicMock(return_value=0)  # type: ignore[method-assign]
    uploader.send_events = MagicMock(return_value=0)  # type: ignore[method-assign]
    uploader.send_client_sessions = MagicMock(return_value=0)  # type: ignore[method-assign]

    uploader.upload_pending()

    assert uploader.last_success_utc is None


def test_a_failed_cycle_is_not_a_sync(tmp_path: Path) -> None:
    db = Database(tmp_path / "data.db")
    uploader = RemoteUploader(db, MagicMock())

    def failing(force: bool = False) -> int:
        uploader._last_segments_failed = True
        return 3

    uploader.send_segments = failing  # type: ignore[method-assign]
    uploader.send_events = MagicMock(return_value=0)  # type: ignore[method-assign]
    uploader.send_client_sessions = MagicMock(return_value=0)  # type: ignore[method-assign]

    uploader.upload_pending()

    assert uploader.last_success_utc is None


# ----------------------------------------------------------------------
# 5.1.3 — one overtime flow at a time
# ----------------------------------------------------------------------
def test_a_second_overtime_click_does_not_open_a_second_picker(tmp_path: Path, monkeypatch) -> None:
    app, _api, _db = _make_tray(tmp_path)
    app._overtime_dialog_opening = True
    started: list[int] = []

    class FakeThread:
        def __init__(self, *args, **kwargs) -> None:
            started.append(1)

        def start(self) -> None:
            pass

    monkeypatch.setattr("time_tracker.ui.tray.threading.Thread", FakeThread)

    app._start_remote_overtime()

    assert started == []


def test_the_picker_flag_is_released_after_the_flow(tmp_path: Path) -> None:
    app, _api, _db = _make_tray(tmp_path)

    app._prepare_remote_overtime_dialog()

    assert app._overtime_dialog_opening is False


def test_a_second_submit_is_refused(tmp_path: Path, monkeypatch) -> None:
    app, _api, _db = _make_tray(tmp_path)
    app._overtime_submit_in_progress = True
    errors: list[str] = []
    started: list[int] = []

    class FakeThread:
        def __init__(self, *args, **kwargs) -> None:
            started.append(1)

        def start(self) -> None:
            pass

    monkeypatch.setattr("time_tracker.ui.tray.threading.Thread", FakeThread)

    app._handle_remote_overtime_start(OPTION, "why", None, errors.append, lambda: None)

    assert started == []
    assert errors and "already being sent" in errors[0]


def test_the_submit_flag_is_claimed_before_the_worker_starts(tmp_path: Path, monkeypatch) -> None:
    app, _api, _db = _make_tray(tmp_path)
    started: list[int] = []

    class FakeThread:
        def __init__(self, *args, **kwargs) -> None:
            started.append(1)

        def start(self) -> None:
            pass

    monkeypatch.setattr("time_tracker.ui.tray.threading.Thread", FakeThread)

    app._handle_remote_overtime_start(OPTION, "why", None, lambda _m: None, lambda: None)

    assert started == [1]
    assert app._overtime_submit_in_progress is True
    app._finish_overtime_submit()
    assert app._overtime_submit_in_progress is False


# ----------------------------------------------------------------------
# Hello.shiftReason (contract §9.1): a null shift must explain itself.
# ----------------------------------------------------------------------
def _hello_with_shift_reason(reason: str | None) -> TrackerHelloData:
    return TrackerHelloData(
        session=None,
        settings=None,
        shift=None,
        holidays=(),
        server_time_utc=None,
        shift_reason=reason,
    )


@pytest.mark.parametrize(
    "reason, expected",
    [
        ("no_active_project", "no active project to clock in on"),
        ("no_schedule", "no working hours or attendance plan"),
        ("unavailable", "schedule could not be read"),
        ("a_future_reason", "a_future_reason"),  # forward-compatible fallback
        (None, None),
    ],
)
def test_shift_reason_is_explained_in_status_and_menu(
    tmp_path: Path, reason: str | None, expected: str | None
) -> None:
    app, _api, _db = _make_tray(tmp_path)
    app._server_snapshot = _hello_with_shift_reason(reason)
    app._server_load_state = "ready"
    app._signalr_status = "connected"

    erp = app._collect_erp_status("en")
    if expected is None:
        assert erp["shift_reason_text"] is None
    else:
        assert expected in erp["shift_reason_text"]

    def mt(key: str, lang_arg: str | None = None, **kwargs: object) -> str:
        return t(key, lang_arg or "en", **kwargs)

    labels = [str(getattr(item, "text", "")) for item in app._build_server_submenu(mt).items]
    assert any("Shift:" in label for label in labels) is (expected is not None)


def test_shift_reason_has_arabic_text(tmp_path: Path) -> None:
    app, _api, _db = _make_tray(tmp_path)
    app._server_snapshot = _hello_with_shift_reason("no_schedule")
    app._server_load_state = "ready"
    app._signalr_status = "connected"

    erp = app._collect_erp_status("ar")

    assert "خطة حضور" in erp["shift_reason_text"]


def test_an_unusable_server_time_zone_is_logged_once(caplog) -> None:
    """A Windows zone id stops capture; it must not do so silently."""
    import logging as _logging

    from time_tracker.core import remote_eligibility

    remote_eligibility._logged_bad_zones.clear()
    with caplog.at_level(_logging.WARNING, logger=remote_eligibility.__name__):
        assert remote_eligibility._zone("Egypt Standard Time") is None
        assert remote_eligibility._zone("Egypt Standard Time") is None

    warnings = [r for r in caplog.records if "unusable time zone" in r.getMessage()]
    assert len(warnings) == 1
    assert "Africa/Cairo" in warnings[0].getMessage()


def test_each_distinct_unusable_time_zone_is_logged_once(caplog) -> None:
    """A second bad id must not be swallowed by the first one's log slot."""
    import logging as _logging

    from time_tracker.core import remote_eligibility

    remote_eligibility._logged_bad_zones.clear()
    with caplog.at_level(_logging.WARNING, logger=remote_eligibility.__name__):
        assert remote_eligibility._zone("Egypt Standard Time") is None
        assert remote_eligibility._zone("Arab Standard Time") is None
        assert remote_eligibility._zone("Egypt Standard Time") is None
        assert remote_eligibility._zone("Arab Standard Time") is None

    warnings = [r for r in caplog.records if "unusable time zone" in r.getMessage()]
    assert len(warnings) == 2
    assert "Egypt Standard Time" in warnings[0].getMessage()
    assert "Arab Standard Time" in warnings[1].getMessage()


def test_a_valid_iana_zone_is_returned() -> None:
    from time_tracker.core import remote_eligibility

    assert remote_eligibility._zone("Africa/Cairo") is not None
    assert remote_eligibility._zone("") is None
