"""Tests for Server idleThresholdSeconds wiring and FR-17 Tray notifications."""

from __future__ import annotations

import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock

from time_tracker.core.config import Config
from time_tracker.core.database import Database
from time_tracker.core.tracker import ActivityTracker
from time_tracker.localization.i18n import t
from time_tracker.system.tts_api import (
    TrackerAttendanceState,
    TrackerHelloData,
    TrackerOvertimeDecision,
    TrackerServerSettings,
    TrackerSessionClosed,
    TrackerShift,
    TrackerWorkSession,
    parse_overtime_decision,
    parse_session,
)
from time_tracker.ui.tray import TrayApp, clockout_message


def _iso_offset(seconds: int) -> str:
    return (
        (datetime.now(timezone.utc) + timedelta(seconds=seconds))
        .isoformat(timespec="seconds")
        .replace("+00:00", "Z")
    )


def _make_tray(tmp_path: Path, lang: str = "en") -> tuple[TrayApp, ActivityTracker, list[tuple[str, str]]]:
    db = Database(tmp_path / "data.db")
    config = Config(language=lang, grace_period_seconds=180)
    tracker = ActivityTracker(db, config)
    notifications: list[tuple[str, str]] = []
    tray = TrayApp(db, config, tracker, api_client=MagicMock())
    tray._on_notification = lambda msg, title="": notifications.append((msg, title))
    return tray, tracker, notifications


def test_server_idle_threshold_wired_to_tracker_and_collector(tmp_path: Path) -> None:
    tray, tracker, _ = _make_tray(tmp_path)
    assert tracker.idle_threshold_seconds == 180

    settings = TrackerServerSettings(
        tracking_enabled=True,
        app_tracking=True,
        idle_threshold_seconds=300,
        presence_check_minutes=15,
    )
    tray._on_signalr_hello(
        TrackerHelloData(
            session=None,
            settings=settings,
            shift=None,
            holidays=(),
            server_time_utc=None,
        )
    )
    assert tracker.idle_threshold_seconds == 300
    assert tray._remote_collector.grace_seconds == 300

    # SettingsChanged updates the threshold dynamically.
    tray._on_signalr_settings_changed(
        TrackerServerSettings(
            tracking_enabled=True,
            app_tracking=True,
            idle_threshold_seconds=420,
            presence_check_minutes=15,
        )
    )
    assert tracker.idle_threshold_seconds == 420
    assert tray._remote_collector.grace_seconds == 420


def test_server_presence_check_minutes_wired_to_tracker(tmp_path: Path) -> None:
    """``presenceCheckMinutes`` must drive the client presence cadence.

    It used to be parsed from the Server payload and then dropped, leaving the
    user-editable local ``active_check_interval_min`` in charge.
    """
    tray, tracker, _ = _make_tray(tmp_path)
    # No Server snapshot yet -> local config fallback (3 min).
    assert tracker.presence_check_minutes == 3

    tray._on_signalr_hello(
        TrackerHelloData(
            session=None,
            settings=TrackerServerSettings(
                tracking_enabled=True,
                app_tracking=True,
                idle_threshold_seconds=180,
                presence_check_minutes=10,
            ),
            shift=None,
            holidays=(),
            server_time_utc=None,
        )
    )
    assert tracker.presence_check_minutes == 10

    # SettingsChanged applies the new ceiling without a restart.
    tray._on_signalr_settings_changed(
        TrackerServerSettings(
            tracking_enabled=True,
            app_tracking=True,
            idle_threshold_seconds=180,
            presence_check_minutes=0,
        )
    )
    # ``0`` is the Server's "not configured": the 3-minute default applies, not
    # "no prompt" (turning the prompt off is the local switch).
    assert tracker.presence_check_minutes == 3

    # Losing the Server snapshot restores the local fallback.
    tray._apply_server_settings(None)
    assert tracker.presence_check_minutes == 3


def test_tray_emits_remote_active_and_clockout_fallback_notifications(tmp_path: Path) -> None:
    tray, tracker, notifications = _make_tray(tmp_path)
    session = TrackerWorkSession(
        attendance_id="att-42",
        project_id="7",
        project_name="Bussma Mobile",
        check_in_utc=_iso_offset(-60),
        is_open=True,
        tracker_allowed=True,
    )
    tray._sync_remote_work_snapshot(session, "hello")
    # Second call with same attendance_id must not duplicate.
    tray._sync_remote_work_snapshot(session, "poll")
    assert notifications == [
        (
            t("notif_remote_active", "en", project="Bussma Mobile"),
            t("notif_remote_active_title", "en"),
        )
    ]

    # Simulate poll-detected clock-out when tracker was clocked in.
    tracker.set_clocked_in(True)
    notifications.clear()
    state = TrackerAttendanceState(
        state="clocked_out",
        attendance_id="att-42",
        clock_out_at_utc=_iso_offset(-5),
        can_clock_in_with_overtime=False,
        overtime_request_id=None,
        evaluated_at_utc=_iso_offset(0),
    )
    tray._apply_attendance_clock(state, authoritative=True)
    assert notifications == [
        (
            t("notif_remote_clockout", "en"),
            t("notif_remote_clockout_title", "en"),
        )
    ]


def test_tray_auto_clockout_notification_is_distinct_from_mobile_clockout(tmp_path: Path) -> None:
    """FR-17.5: a Server-side automatic close must not read as a mobile clock-out."""
    tray, tracker, notifications = _make_tray(tmp_path)
    tracker.set_clocked_in(True)
    tray._apply_attendance_clock(
        TrackerAttendanceState(
            state="clocked_out",
            attendance_id="att-99",
            clock_out_at_utc=_iso_offset(-5),
            can_clock_in_with_overtime=False,
            overtime_request_id=None,
            evaluated_at_utc=_iso_offset(0),
            close_reason="autoClockOut",
        ),
        authoritative=True,
    )
    assert notifications == [
        (t("notif_auto_clockout", "en"), t("notif_auto_clockout_title", "en"))
    ]

    # A close the Server does not explain keeps the previous mobile wording.
    tracker.set_clocked_in(True)
    notifications.clear()
    tray._apply_attendance_clock(
        TrackerAttendanceState(
            state="clocked_out",
            attendance_id="att-100",
            clock_out_at_utc=_iso_offset(-1),
            can_clock_in_with_overtime=False,
            overtime_request_id=None,
            evaluated_at_utc=_iso_offset(0),
        ),
        authoritative=True,
    )
    assert notifications == [
        (t("notif_remote_clockout", "en"), t("notif_remote_clockout_title", "en"))
    ]


def test_parse_session_reads_optional_close_reason_and_stays_backward_compatible() -> None:
    payload = {
        "attendanceId": 10,
        "projectId": 25,
        "projectName": "ERP Project",
        "checkInUtc": "2026-11-26T08:00:00Z",
        "open": False,
        "trackerAllowed": True,
        "closeReason": "autoClockOut",
    }
    parsed = parse_session(payload)
    assert parsed is not None and parsed.close_reason == "autoClockOut"

    legacy = dict(payload)
    legacy.pop("closeReason")
    parsed_legacy = parse_session(legacy)
    assert parsed_legacy is not None and parsed_legacy.close_reason is None


def test_tray_emits_missing_clockin_outside_shift_and_overtime_notifications(tmp_path: Path) -> None:
    tray, _, notifications = _make_tray(tmp_path)
    now_mono = time.monotonic()
    settings = TrackerServerSettings(
        tracking_enabled=True,
        app_tracking=True,
        idle_threshold_seconds=300,
        presence_check_minutes=15,
    )

    # 1) Inside shift without clock-in -> Missing Clock-in notification (once).
    tray._server_load_state = "ready"
    tray._hello_received_monotonic = now_mono
    tray._settings_received_monotonic = now_mono
    tray._attendance_state_status = "ready"
    tray._attendance_state_received_monotonic = now_mono
    tray._server_snapshot = TrackerHelloData(
        session=None,
        settings=settings,
        shift=TrackerShift(
            date="2026-11-30",
            start="09:00",
            end="17:00",
            start_utc=_iso_offset(-1800),
            end_utc=_iso_offset(1800),
            is_day_off=False,
            time_zone_id="UTC",
        ),
        holidays=(),
        server_time_utc=None,
    )
    tray._attendance_state = TrackerAttendanceState(
        state="none",
        attendance_id=None,
        clock_out_at_utc=None,
        can_clock_in_with_overtime=False,
        overtime_request_id=None,
        evaluated_at_utc=_iso_offset(0),
    )
    tray._evaluate_capture_eligibility()
    tray._evaluate_capture_eligibility()
    assert notifications == [
        (t("notif_missing_clockin", "en"), t("notif_missing_clockin_title", "en"))
    ]

    # 2) Outside shift without clock-in + active overtime request -> Outside Shift + Overtime.
    notifications.clear()
    tray._server_snapshot = TrackerHelloData(
        session=None,
        settings=settings,
        shift=TrackerShift(
            date="2026-11-30",
            start="09:00",
            end="17:00",
            start_utc=_iso_offset(-7200),
            end_utc=_iso_offset(-3600),
            is_day_off=False,
            time_zone_id="UTC",
        ),
        holidays=(),
        server_time_utc=None,
    )
    tray._attendance_state = TrackerAttendanceState(
        state="none",
        attendance_id=None,
        clock_out_at_utc=None,
        can_clock_in_with_overtime=True,
        overtime_request_id="ot-99",
        evaluated_at_utc=_iso_offset(0),
    )
    tray._evaluate_capture_eligibility()
    assert (t("notif_overtime_active", "en", request_id="ot-99"), t("notif_overtime_active_title", "en")) in notifications

    # 3) Outside shift without overtime -> Outside Shift notification.
    notifications.clear()
    tray._attendance_state = TrackerAttendanceState(
        state="none",
        attendance_id=None,
        clock_out_at_utc=None,
        can_clock_in_with_overtime=False,
        overtime_request_id=None,
        evaluated_at_utc=_iso_offset(0),
    )
    tray._evaluate_capture_eligibility()
    assert notifications == [
        (t("notif_outside_shift", "en"), t("notif_outside_shift_title", "en"))
    ]


def test_tray_emits_connection_lost_notification_once_on_disconnect(tmp_path: Path) -> None:
    tray, _, notifications = _make_tray(tmp_path)
    tray._on_signalr_status_changed("connected")
    tray._on_signalr_status_changed("disconnected")
    tray._on_signalr_status_changed("disconnected")
    assert notifications == [
        (t("notif_connection_lost", "en"), t("notif_connection_lost_title", "en"))
    ]

    # Reconnecting and disconnecting again fires the notification again.
    notifications.clear()
    tray._on_signalr_status_changed("connected")
    tray._on_signalr_status_changed("disconnected")
    assert notifications == [
        (t("notif_connection_lost", "en"), t("notif_connection_lost_title", "en"))
    ]


def test_overtime_decision_notifies_once_per_request_and_status(tmp_path: Path) -> None:
    """FR-17.7: the Server decides; the Desktop announces it exactly once."""
    tray, _, notifications = _make_tray(tmp_path)
    tray._on_signalr_overtime_request_changed(
        TrackerOvertimeDecision(request_id="481", status="Approved")
    )
    # A replayed decision (reconnect, duplicate Server event) stays silent.
    tray._on_signalr_overtime_request_changed(
        TrackerOvertimeDecision(request_id="481", status="approved")
    )
    assert notifications == [
        (
            t("notif_overtime_approved", "en", request_id="481"),
            t("notif_overtime_approved_title", "en"),
        )
    ]

    notifications.clear()
    tray._on_signalr_overtime_request_changed(
        TrackerOvertimeDecision(request_id="481", status="Rejected")
    )
    assert notifications == [
        (
            t("notif_overtime_rejected", "en", request_id="481"),
            t("notif_overtime_rejected_title", "en"),
        )
    ]

    # Pending is not a decision and must not be announced.
    notifications.clear()
    tray._on_signalr_overtime_request_changed(
        TrackerOvertimeDecision(request_id="482", status="Pending")
    )
    assert notifications == []


def test_parse_overtime_decision_reads_optional_review_fields() -> None:
    parsed = parse_overtime_decision(
        {
            "requestId": 481,
            "status": "Approved",
            "reviewedAtUtc": "2026-12-02T09:00:00Z",
            "reason": "Approved by PM",
        }
    )
    assert parsed.request_id == "481"
    assert parsed.status == "Approved"
    assert parsed.reviewed_at_utc == "2026-12-02T09:00:00.000Z"
    assert parsed.reason == "Approved by PM"

    minimal = parse_overtime_decision({"requestId": "482", "status": "Rejected"})
    assert minimal.reviewed_at_utc is None and minimal.reason is None


# ---------------------------------------------------------------------------
# P2-1 — the Server's close reason and replayed decisions
# ---------------------------------------------------------------------------


def test_session_closed_notifies_once_with_the_project_switch_wording(tmp_path: Path) -> None:
    tray, _tracker, notifications = _make_tray(tmp_path)
    closed = TrackerSessionClosed(
        attendance_id="812",
        project_name="ERP",
        close_reason="projectSwitch",
        close_source="project_switch",
    )

    tray._on_signalr_session_closed(closed)

    assert len(notifications) == 1
    assert "switched project" in notifications[0][0]
    assert notifications[0][1] == t("notif_session_closed_title", "en")

    # SessionChanged(null) announces the same close: one message, not two.
    tray._on_signalr_session_closed(closed)
    assert len(notifications) == 1


def test_admin_override_has_its_own_wording(tmp_path: Path) -> None:
    tray, _tracker, notifications = _make_tray(tmp_path)
    tray._on_signalr_session_closed(
        TrackerSessionClosed(attendance_id="99", close_reason="adminOverride")
    )
    assert len(notifications) == 1
    assert "administrator" in notifications[0][0]


def test_hello_last_closed_session_is_silent_when_nothing_was_recording(tmp_path: Path) -> None:
    tray, _tracker, notifications = _make_tray(tmp_path)
    tray._had_active_remote_session = False
    snapshot = TrackerHelloData(
        session=None,
        settings=None,
        shift=None,
        holidays=(),
        server_time_utc=None,
        last_closed_session=TrackerSessionClosed(
            attendance_id="555", close_reason="autoClockOut"
        ),
    )

    tray._on_signalr_hello(snapshot)

    assert notifications == []
    assert "555" in tray._clockout_notifications_seen


def test_hello_last_closed_session_is_announced_after_a_local_close(tmp_path: Path) -> None:
    tray, _tracker, notifications = _make_tray(tmp_path)
    tray._had_active_remote_session = True
    snapshot = TrackerHelloData(
        session=None,
        settings=None,
        shift=None,
        holidays=(),
        server_time_utc=None,
        last_closed_session=TrackerSessionClosed(
            attendance_id="777", close_reason="missedClockOut"
        ),
    )

    tray._on_signalr_hello(snapshot)

    assert len(notifications) == 1
    assert "end of the day" in notifications[0][0]


def test_hello_last_closed_session_records_the_server_clock_out(tmp_path: Path) -> None:
    """A close missed while the app was not running must still get its end."""
    tray, _tracker, _notifications = _make_tray(tmp_path)
    tray.db.save_remote_work_session(
        attendance_id="888",
        project_id="10",
        project_name="ERP",
        check_in_utc="2026-12-16T09:00:00Z",
        is_open=True,
        tracker_allowed=True,
        source="signalr",
    )
    snapshot = TrackerHelloData(
        session=None,
        settings=None,
        shift=None,
        holidays=(),
        server_time_utc=None,
        last_closed_session=TrackerSessionClosed(
            attendance_id="888",
            clock_out_utc="2026-12-16T11:30:00Z",
            close_reason="autoClockOut",
        ),
    )

    tray._on_signalr_hello(snapshot)

    start = int(datetime(2026, 12, 16, 9, 0, tzinfo=timezone.utc).timestamp())
    end = int(datetime(2026, 12, 16, 11, 30, tzinfo=timezone.utc).timestamp())
    assert tray.db.get_remote_work_session_windows(start - 60, end + 60) == [(start, end)]


def test_replayed_overtime_decisions_are_announced_once_across_restarts(tmp_path: Path) -> None:
    tray, _tracker, notifications = _make_tray(tmp_path)
    decision = TrackerOvertimeDecision(request_id="481", status="Rejected")

    tray._announce_overtime_decisions((decision,))
    assert len(notifications) == 1

    # Same Hello replayed on the next start: the key was persisted, so silence.
    restarted, _tracker2, restarted_notifications = _make_tray(tmp_path)
    restarted._announce_overtime_decisions((decision,))
    assert restarted_notifications == []


# ---------------------------------------------------------------------------
# End of the work day (2026-12-10: "tell me the time is over")
# ---------------------------------------------------------------------------


def _ended(seconds_ago: int = 30) -> datetime:
    return datetime.now(timezone.utc) - timedelta(seconds=seconds_ago)


def test_work_time_over_is_announced_once_when_recording_stopped(tmp_path: Path) -> None:
    """The Server closed the session at 17:00; /state still says clocked in."""
    tray, _tracker, notifications = _make_tray(tmp_path)
    kwargs = dict(
        shift_end=_ended(),
        capture_allowed=False,
        remote_session_active=False,
        attendance_active=True,
    )

    tray._notify_shift_end(**kwargs)
    assert notifications == [(t("notif_shift_end", "en"), t("notif_shift_end_title", "en"))]

    # The 60 s poll keeps seeing "past the end": one message, not one a minute.
    tray._notify_shift_end(**kwargs)
    assert len(notifications) == 1


def test_work_time_over_says_recording_is_still_running(tmp_path: Path) -> None:
    """An open session past the shift end is not "stopped" — say what is true."""
    tray, _tracker, notifications = _make_tray(tmp_path)
    tray._notify_shift_end(
        shift_end=_ended(),
        capture_allowed=True,
        remote_session_active=True,
        attendance_active=True,
    )
    assert notifications == [
        (t("notif_shift_end_still_recording", "en"), t("notif_shift_end_title", "en"))
    ]


def test_work_time_over_is_silent_when_nothing_was_open(tmp_path: Path) -> None:
    """Clocked out at noon: 17:00 has nothing to report."""
    tray, _tracker, notifications = _make_tray(tmp_path)
    tray._notify_shift_end(
        shift_end=_ended(),
        capture_allowed=False,
        remote_session_active=False,
        attendance_active=False,
    )
    assert notifications == []


def test_work_time_over_is_silent_during_approved_overtime(tmp_path: Path) -> None:
    tray, _tracker, notifications = _make_tray(tmp_path)
    tray._notify_shift_end(
        shift_end=_ended(),
        capture_allowed=True,
        remote_session_active=True,
        attendance_active=True,
        overtime_active=True,
    )
    assert notifications == []


def test_work_time_over_ignores_a_window_that_ended_long_ago(tmp_path: Path) -> None:
    """A Desktop started at 21:00 must not announce the 17:00 end as news."""
    tray, _tracker, notifications = _make_tray(tmp_path)
    tray._notify_shift_end(
        shift_end=_ended(3 * 3600),
        capture_allowed=False,
        remote_session_active=False,
        attendance_active=True,
    )
    assert notifications == []


def test_work_time_over_waits_for_the_end(tmp_path: Path) -> None:
    tray, _tracker, notifications = _make_tray(tmp_path)
    tray._notify_shift_end(
        shift_end=datetime.now(timezone.utc) + timedelta(minutes=5),
        capture_allowed=True,
        remote_session_active=True,
        attendance_active=True,
    )
    assert notifications == []


def test_work_time_over_speaks_arabic_when_that_is_the_language(tmp_path: Path) -> None:
    tray, _tracker, notifications = _make_tray(tmp_path, lang="ar")
    tray._notify_shift_end(
        shift_end=_ended(),
        capture_allowed=False,
        remote_session_active=False,
        attendance_active=True,
    )
    assert notifications == [(t("notif_shift_end", "ar"), t("notif_shift_end_title", "ar"))]
    assert "انتهى وقت العمل" in notifications[0][1]


def test_a_shift_end_close_does_not_blame_the_connection(tmp_path: Path) -> None:
    """``autoClockOut`` + ``shift_end`` is the work day ending, not an outage.

    On 2026-12-10 the Server closed session 161 with exactly that pair and the
    employee was told the connection had been lost.
    """
    tray, _tracker, notifications = _make_tray(tmp_path)
    tray._on_signalr_session_closed(
        TrackerSessionClosed(
            attendance_id="161",
            close_reason="autoClockOut",
            close_source="shift_end",
        )
    )
    assert len(notifications) == 1
    assert notifications[0] == (t("notif_shift_end", "en"), t("notif_shift_end_title", "en"))
    assert "connection" not in notifications[0][0]


def test_an_auto_close_without_a_shift_source_still_blames_the_connection() -> None:
    """The outage wording survives: only ``closeSource`` distinguishes the two."""
    assert clockout_message("autoClockOut", None, "en") == (
        t("notif_auto_clockout", "en"),
        t("notif_auto_clockout_title", "en"),
    )
    assert clockout_message("autoClockOut", "shift_end", "en") == (
        t("notif_shift_end", "en"),
        t("notif_shift_end_title", "en"),
    )


def test_a_close_at_the_end_of_the_window_is_read_as_a_shift_end(tmp_path: Path) -> None:
    """The attendance reconciliation has no ``closeSource``: the window answers.

    Both threads race for the same announcement, and only ``SessionClosed``
    carries ``closeSource`` — so a 17:00 close must not say "connection lost"
    just because the other thread spoke first.
    """
    tray, _tracker, notifications = _make_tray(tmp_path)
    tray._shift_window_bounds = (_ended(9 * 3600), _ended(5))

    message, title = tray._clockout_notification("autoClockOut")
    assert (message, title) == (t("notif_shift_end", "en"), t("notif_shift_end_title", "en"))
    assert tray._shift_end_just_announced()


def test_an_auto_close_mid_shift_keeps_the_connection_wording(tmp_path: Path) -> None:
    tray, _tracker, _notifications = _make_tray(tmp_path)
    tray._shift_window_bounds = (
        datetime.now(timezone.utc) - timedelta(hours=2),
        datetime.now(timezone.utc) + timedelta(hours=4),
    )

    message, _title = tray._clockout_notification("autoClockOut")
    assert message == t("notif_auto_clockout", "en")


def test_clockout_wording_keeps_every_other_reason() -> None:
    assert clockout_message("projectSwitch", "project_switch", "en")[0] == t(
        "notif_session_closed_project_switch", "en"
    )
    assert clockout_message("adminOverride", None, "en")[0] == t(
        "notif_session_closed_admin", "en"
    )
    assert clockout_message("missedClockOut", "day_final", "en")[0] == t(
        "notif_session_closed_missed", "en"
    )
    assert clockout_message("employeeClockOut", "manual", "en")[0] == t(
        "notif_remote_clockout", "en"
    )


def test_the_outside_shift_toast_does_not_repeat_the_work_time_over_message(
    tmp_path: Path,
) -> None:
    """Two toasts in the same minute, saying the same thing, is noise."""
    tray, _tracker, notifications = _make_tray(tmp_path)
    tray._shift_end_announced_monotonic = time.monotonic()

    result = MagicMock()
    result.shift_active = False
    result.attendance_active = False
    result.overtime_active = False
    result.eligible = False
    result.reason = None
    tray._notify_eligibility_transitions(
        hello_is_authoritative=True,
        attendance_is_authoritative=True,
        result=result,
        attendance_state=None,
    )
    assert notifications == []
