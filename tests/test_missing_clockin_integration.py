"""Integration tests for the Missing Clock-in flow (S1/S2 + wiring)."""

from __future__ import annotations

import io
import json
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock
from urllib.error import HTTPError

import pytest

from time_tracker.core.config import Config
from time_tracker.core.database import Database
from time_tracker.core.missing_clockin_state import MCState, MissingClockinStateMachine
from time_tracker.core.tracker import ActivityTracker
from time_tracker.localization.i18n import t
from time_tracker.system import tts_api
from time_tracker.system.tts_auth import TrackerAuthProfile, TrackerAuthSession
from time_tracker.ui import tray as tray_module
from time_tracker.ui.tray import TrayApp


# ── S1 / S2 from the plan ───────────────────────────────────────────────────

def test_s1_retry_success() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        p = Path(tmp)
        transitions: list[tuple[MCState, MCState]] = []

        def on_change(old: MCState, new: MCState, _ctx: dict) -> None:
            transitions.append((old, new))

        sm = MissingClockinStateMachine(
            p / "opt.json", p / "sig.json", on_state_changed=on_change
        )
        sm.evaluate(
            shift_active=True,
            attendance_active=False,
            tracker_allowed=True,
            shift_id="2026-11-30",
        )
        assert sm.state == MCState.MISSING_CLOCKIN_PROMPTED
        sm.set_retry_pending()
        assert sm.state == MCState.MISSING_CLOCKIN_RETRY_PENDING
        sm.evaluate(
            shift_active=True,
            attendance_active=True,
            remote_session_active=True,
            tracker_allowed=True,
            shift_id="2026-11-30",
            attendance_id="att-100",
            project_name="Project A",
        )
        assert sm.state == MCState.REMOTE_ACTIVE
        assert (MCState.IDLE, MCState.MISSING_CLOCKIN_PROMPTED) in transitions
        assert (MCState.MISSING_CLOCKIN_RETRY_PENDING, MCState.REMOTE_ACTIVE) in transitions


def test_s2_optout_then_clockin() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        p = Path(tmp)
        sm = MissingClockinStateMachine(p / "opt.json", p / "sig.json")
        sm.evaluate(
            shift_active=True,
            attendance_active=False,
            tracker_allowed=True,
            shift_id="2026-11-30",
        )
        sm.set_opted_out("2026-11-30")
        assert sm.state == MCState.MISSING_CLOCKIN_OPTED_OUT
        assert sm.evaluate(
            shift_active=True,
            attendance_active=True,
            remote_session_active=True,
            tracker_allowed=True,
            shift_id="2026-11-30",
            attendance_id="att-200",
        ) == MCState.REMOTE_ACTIVE


# ── POST /api/Attendance/tracker/signal ─────────────────────────────────────

class _Response:
    def __init__(self, value: object) -> None:
        self._body = json.dumps(value).encode("utf-8")

    def __enter__(self) -> "_Response":
        return self

    def __exit__(self, *_args: object) -> None:
        return None

    def read(self) -> bytes:
        return self._body


def _session() -> TrackerAuthSession:
    profile = TrackerAuthProfile(
        "tenant", "employee@example.com", "device-id", "device-token", "https://apiv2.bussma.com"
    )
    return TrackerAuthSession(profile, "access-token", None, "employee-1", "Employee", profile.email)


def test_signal_request_sends_documented_body(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, object] = {}

    def fake_urlopen(request: object, timeout: int) -> _Response:
        captured["request"] = request
        return _Response({"ok": True})

    monkeypatch.setattr(tts_api, "urlopen", fake_urlopen)
    result = tts_api.TrackerApiClient(_session()).send_missing_clockin_signal(
        shift_id="2026-11-30", project_id="42", device_id="device-id", client_version="1.4.8"
    )

    request = captured["request"]
    assert request.full_url == "https://apiv2.bussma.com/api/Attendance/tracker/signal"
    assert request.get_method() == "POST"
    body = json.loads(request.data)
    assert body["signalType"] == "MISSING_CLOCKIN"
    assert body["shiftId"] == "2026-11-30"
    assert body["projectId"] == "42"
    assert body["deviceId"] == "device-id"
    assert body["clientVersion"] == "1.4.8"
    assert result is True


@pytest.mark.parametrize("status,expected", [(409, True), (404, False), (503, False)])
def test_signal_treats_409_as_success_and_other_errors_as_failure(
    monkeypatch: pytest.MonkeyPatch, status: int, expected: bool
) -> None:
    def fake_urlopen(request: object, timeout: int) -> None:
        raise HTTPError(
            request.full_url,
            status,
            "error",
            None,
            io.BytesIO(json.dumps({"code": "test_error", "detail": "no"}).encode("utf-8")),
        )

    monkeypatch.setattr(tts_api, "urlopen", fake_urlopen)
    assert tts_api.TrackerApiClient(_session()).send_missing_clockin_signal(
        shift_id="x", project_id=None, device_id=None, client_version="1"
    ) is expected


# ── TrayApp wiring ──────────────────────────────────────────────────────────

def _make_tray(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[TrayApp, list[tuple[str, str]], list[object]]:
    monkeypatch.setattr(tray_module, "get_opt_out_state_path", lambda: tmp_path / "opt.json")
    monkeypatch.setattr(tray_module, "get_missing_clockin_signal_path", lambda: tmp_path / "sig.json")
    monkeypatch.setattr(
        tray_module,
        "get_missing_clockin_dismissed_path",
        lambda: tmp_path / "dismissed.json",
    )
    db = Database(tmp_path / "data.db")
    config = Config(language="en")
    tracker = ActivityTracker(db, config)
    api = MagicMock()
    app = TrayApp(db, config, tracker, auth_session=MagicMock(), api_client=api)
    notifications: list[tuple[str, str]] = []
    ui_calls: list[object] = []
    app._on_notification = lambda msg, title="": notifications.append((msg, title))
    monkeypatch.setattr(tray_module, "dispatch_to_ui", lambda func, *args, **kwargs: ui_calls.append(func))
    app._send_missing_clockin_signal = lambda *args: None  # type: ignore[method-assign]
    return app, notifications, ui_calls


def _active_shift_snapshot(session: object | None = None) -> tts_api.TrackerHelloData:
    now = datetime.now(timezone.utc)
    shift = tts_api.TrackerShift(
        date=now.date().isoformat(),
        start=(now - timedelta(hours=1)).strftime("%H:%M"),
        end=(now + timedelta(hours=1)).strftime("%H:%M"),
        time_zone_id="UTC",
        is_day_off=False,
        start_utc=(now - timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ"),
        end_utc=(now + timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ"),
    )
    return tts_api.TrackerHelloData(session, None, shift, (), None)


def _remote_session(
    attendance_id: str = "900",
    project_name: str | None = "Project A",
    project_id: str = "25",
    tracker_allowed: bool = True,
) -> tts_api.TrackerWorkSession:
    return tts_api.TrackerWorkSession(
        attendance_id=attendance_id,
        project_id=project_id,
        project_name=project_name,
        check_in_utc="2026-12-07T07:49:00Z",
        is_open=True,
        tracker_allowed=tracker_allowed,
    )


def test_tray_feeds_fresh_server_state_into_state_machine(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, notifications, ui_calls = _make_tray(tmp_path, monkeypatch)
    snapshot = _active_shift_snapshot()
    result = SimpleNamespace(shift_active=True, attendance_active=False, overtime_active=False)

    app._sync_missing_clockin_state(
        result=result,
        hello_is_authoritative=True,
        attendance_is_authoritative=True,
        snapshot=snapshot,
        attendance_state=SimpleNamespace(attendance_id=None),
    )

    assert app._mc_state_machine.state == MCState.MISSING_CLOCKIN_PROMPTED
    assert notifications == [
        (t("notif_missing_clockin", "en"), t("notif_missing_clockin_title", "en"))
    ]
    assert ui_calls, "the banner creation must be dispatched to the UI thread"

    # A second evaluation for the same shift must not repeat the toast/banner.
    app._sync_missing_clockin_state(
        result=result,
        hello_is_authoritative=True,
        attendance_is_authoritative=True,
        snapshot=snapshot,
        attendance_state=SimpleNamespace(attendance_id=None),
    )
    assert len(notifications) == 1


def test_tray_ignores_stale_server_state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    app, notifications, ui_calls = _make_tray(tmp_path, monkeypatch)
    app._sync_missing_clockin_state(
        result=SimpleNamespace(shift_active=False, attendance_active=False, overtime_active=False),
        hello_is_authoritative=False,
        attendance_is_authoritative=False,
        snapshot=None,
        attendance_state=None,
    )
    assert app._mc_state_machine.state == MCState.IDLE
    assert notifications == []
    assert ui_calls == []


def test_retry_success_moves_to_remote_active(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, _notifications, _ui_calls = _make_tray(tmp_path, monkeypatch)
    snapshot = _active_shift_snapshot()
    app._sync_missing_clockin_state(
        result=SimpleNamespace(shift_active=True, attendance_active=False, overtime_active=False),
        hello_is_authoritative=True,
        attendance_is_authoritative=True,
        snapshot=snapshot,
        attendance_state=SimpleNamespace(attendance_id=None),
    )
    app.api_client.get_attendance_state.return_value = tts_api.TrackerAttendanceState(
        state="CLOCKED_IN",
        attendance_id="900",
        clock_out_at_utc=None,
        can_clock_in_with_overtime=False,
        overtime_request_id=None,
        evaluated_at_utc=None,
    )
    refreshed: list[bool] = []
    remote_snapshot = _active_shift_snapshot(session=_remote_session())

    def fake_refresh() -> bool:
        refreshed.append(True)
        app._sync_missing_clockin_state(
            result=SimpleNamespace(shift_active=True, attendance_active=True, overtime_active=False),
            hello_is_authoritative=True,
            attendance_is_authoritative=True,
            snapshot=remote_snapshot,
            attendance_state=SimpleNamespace(attendance_id="900"),
            remote_session_active=True,
        )
        return True

    app._refresh_capture_authority = fake_refresh  # type: ignore[method-assign]
    app._handle_mc_retry()

    assert refreshed == [True]
    assert app._mc_state_machine.state == MCState.REMOTE_ACTIVE


def test_banner_prefers_the_live_hub_attendance_over_stale_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The 2026-12-14 log showed the *previous* attendance id on the banner.

    ``/state`` lags one poll behind SessionChanged; when the hub has an open
    session, its id is the live one (188, not the already-closed 187).
    """
    app, _notifications, ui_calls = _make_tray(tmp_path, monkeypatch)
    snapshot = _active_shift_snapshot(session=_remote_session("188"))
    ui_calls.clear()

    app._sync_missing_clockin_state(
        result=SimpleNamespace(shift_active=True, attendance_active=True, overtime_active=False),
        hello_is_authoritative=True,
        attendance_is_authoritative=True,
        snapshot=snapshot,
        attendance_state=SimpleNamespace(attendance_id="187", clock_out_at_utc=None),
        remote_session_active=True,
    )
    for call in ui_calls:
        if callable(call):
            call()

    assert app._mc_state_machine.state == MCState.REMOTE_ACTIVE
    info = app._mc_state_machine.remote_active_info
    assert info is not None
    assert info.attendance_id == "188"


def test_on_site_clock_in_does_not_claim_remote_work(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Field report 2026-12-07: an on-site clock-in showed "working Remote".

    ``/state`` answers CLOCKED_IN for an on-site session too, and an on-site
    session never reaches the tracker hub — so the banner claimed remote work
    and had no project name to show ("Project: None"). It must stay quiet: no
    banner, and no clock-in prompt either.
    """
    app, notifications, ui_calls = _make_tray(tmp_path, monkeypatch)
    snapshot = _active_shift_snapshot()  # the hub carries no session
    ui_calls.clear()

    app._sync_missing_clockin_state(
        result=SimpleNamespace(shift_active=True, attendance_active=True, overtime_active=False),
        hello_is_authoritative=True,
        attendance_is_authoritative=True,
        snapshot=snapshot,
        attendance_state=SimpleNamespace(attendance_id="137", clock_out_at_utc=None),
        remote_session_active=False,
    )

    assert app._mc_state_machine.state == MCState.NON_REMOTE_ACTIVE
    assert app._show_remote_active_banner not in ui_calls
    assert app._show_missing_clockin_banner not in ui_calls
    assert notifications == [], "nothing to announce: the Server owns on-site time"


def test_retry_after_an_on_site_clock_in_closes_the_prompt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Retry must not leave "you opened TTS without clocking in" on screen.

    The employee pressed Retry after clocking in *on site*: /state says
    CLOCKED_IN, the hub carries no session. The warning banner is already up and
    the REMOTE_ACTIVE-only guard does not cover that transition.
    """
    app, _notifications, ui_calls = _make_tray(tmp_path, monkeypatch)
    snapshot = _active_shift_snapshot()
    app._sync_missing_clockin_state(
        result=SimpleNamespace(shift_active=True, attendance_active=False, overtime_active=False),
        hello_is_authoritative=True,
        attendance_is_authoritative=True,
        snapshot=snapshot,
        attendance_state=SimpleNamespace(attendance_id=None),
    )
    assert app._mc_state_machine.state == MCState.MISSING_CLOCKIN_PROMPTED
    ui_calls.clear()

    app._sync_missing_clockin_state(
        result=SimpleNamespace(shift_active=True, attendance_active=True, overtime_active=False),
        hello_is_authoritative=True,
        attendance_is_authoritative=True,
        snapshot=snapshot,
        attendance_state=SimpleNamespace(attendance_id="137", clock_out_at_utc=None),
        remote_session_active=False,
    )

    assert app._mc_state_machine.state == MCState.NON_REMOTE_ACTIVE
    assert app._close_mc_banner in ui_calls


def test_a_blocked_project_shows_the_remote_card(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Decision 1a: ``trackerAllowed: false`` no longer hides the card.

    The 2026-12-12 rule hid the green card because nothing was recorded for a
    project whose desktop tracker read off. Since decision 1a the session *is*
    recorded, so the card is the truth and must be raised — and the
    "tracker off" notification it used to explain the silence is gone with it.
    """
    app, notifications, ui_calls = _make_tray(tmp_path, monkeypatch)
    raised: list[tuple] = []
    app._show_remote_active_banner = lambda *args, **kwargs: raised.append(args)  # type: ignore[method-assign]
    snapshot = _active_shift_snapshot(session=_remote_session(tracker_allowed=False))
    ui_calls.clear()

    app._sync_missing_clockin_state(
        result=SimpleNamespace(shift_active=True, attendance_active=True, overtime_active=False),
        hello_is_authoritative=True,
        attendance_is_authoritative=True,
        snapshot=snapshot,
        attendance_state=SimpleNamespace(attendance_id="900", clock_out_at_utc=None),
        remote_session_active=True,
    )
    for call in ui_calls:
        if callable(call):
            call()

    assert app._mc_state_machine.state == MCState.REMOTE_ACTIVE
    info = app._mc_state_machine.remote_active_info
    assert info is not None
    assert info.attendance_id == "900"
    assert raised, "the green card is raised for a session that is recorded"
    assert app._show_missing_clockin_banner not in ui_calls
    assert notifications == [], "the session is recorded, so there is nothing to explain"


def test_switching_to_a_blocked_project_keeps_the_remote_card(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Decision 1a: a card on screen survives a switch to a "blocked" project."""
    app, _notifications, ui_calls = _make_tray(tmp_path, monkeypatch)
    app._sync_missing_clockin_state(
        result=SimpleNamespace(shift_active=True, attendance_active=True, overtime_active=False),
        hello_is_authoritative=True,
        attendance_is_authoritative=True,
        snapshot=_active_shift_snapshot(session=_remote_session()),
        attendance_state=SimpleNamespace(attendance_id="900", clock_out_at_utc=None),
        remote_session_active=True,
    )
    assert app._mc_state_machine.state == MCState.REMOTE_ACTIVE
    ui_calls.clear()

    app._sync_missing_clockin_state(
        result=SimpleNamespace(shift_active=True, attendance_active=True, overtime_active=False),
        hello_is_authoritative=True,
        attendance_is_authoritative=True,
        snapshot=_active_shift_snapshot(
            session=_remote_session("901", "ERP Project", "26", tracker_allowed=False)
        ),
        attendance_state=SimpleNamespace(attendance_id="901", clock_out_at_utc=None),
        remote_session_active=True,
    )

    assert app._mc_state_machine.state == MCState.REMOTE_ACTIVE
    info = app._mc_state_machine.remote_active_info
    assert info is not None
    assert info.attendance_id == "901"
    assert info.project_name == "ERP Project"
    assert app._close_mc_banner not in ui_calls


def test_a_hub_session_without_a_project_name_uses_the_cached_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``SessionChanged`` may carry ``projectName: null`` for a known project."""
    app, _notifications, ui_calls = _make_tray(tmp_path, monkeypatch)
    app.db.replace_projects_cache(
        [
            tts_api.TrackerProject(
                project_id="25",
                name="ai model",
                active=True,
                tracker_allowed=True,
            )
        ]
    )
    snapshot = _active_shift_snapshot(session=_remote_session(project_name=None))

    app._sync_missing_clockin_state(
        result=SimpleNamespace(shift_active=True, attendance_active=True, overtime_active=False),
        hello_is_authoritative=True,
        attendance_is_authoritative=True,
        snapshot=snapshot,
        attendance_state=SimpleNamespace(attendance_id="137", clock_out_at_utc=None),
        remote_session_active=True,
    )

    info = app._mc_state_machine.remote_active_info
    assert info is not None
    assert info.project_name == "ai model"
    assert info.started_at_utc == "2026-12-07T07:49:00Z", "the session's own check-in"


def test_opt_out_confirmation_persists_for_shift(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, _notifications, _ui_calls = _make_tray(tmp_path, monkeypatch)
    snapshot = _active_shift_snapshot()
    with app._server_state_lock:
        app._server_snapshot = snapshot
    captured: dict[str, object] = {}

    def fake_dialog(lang: str, *, on_confirmed, on_cancelled) -> None:  # type: ignore[no-untyped-def]
        captured["lang"] = lang
        captured["confirmed"] = on_confirmed

    monkeypatch.setattr(tray_module, "show_opt_out_confirm_dialog_async", fake_dialog)
    app._handle_mc_opt_out()

    assert captured["lang"] == "en"
    captured["confirmed"]()
    assert app._mc_state_machine.state == MCState.MISSING_CLOCKIN_OPTED_OUT
    assert (tmp_path / "opt.json").exists()


# ── Clock-out must end the session, not look like a missing clock-in ────────

def test_clock_out_today_moves_to_clocked_out(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A clock-out inside the shift window is not a "never clocked in"."""
    app, notifications, _ui_calls = _make_tray(tmp_path, monkeypatch)
    snapshot = _active_shift_snapshot()
    clock_out_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    app._sync_missing_clockin_state(
        result=SimpleNamespace(shift_active=True, attendance_active=False, overtime_active=False),
        hello_is_authoritative=True,
        attendance_is_authoritative=True,
        snapshot=snapshot,
        attendance_state=SimpleNamespace(attendance_id="900", clock_out_at_utc=clock_out_at),
    )

    assert app._mc_state_machine.state == MCState.CLOCKED_OUT
    assert notifications == [], "clocking out must not ask the employee to clock in"


def test_yesterdays_clock_out_still_prompts_today(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Yesterday's closed attendance must not silence today's missing clock-in."""
    app, _notifications, _ui_calls = _make_tray(tmp_path, monkeypatch)
    snapshot = _active_shift_snapshot()
    yesterday = (datetime.now(timezone.utc) - timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%SZ")

    app._sync_missing_clockin_state(
        result=SimpleNamespace(shift_active=True, attendance_active=False, overtime_active=False),
        hello_is_authoritative=True,
        attendance_is_authoritative=True,
        snapshot=snapshot,
        attendance_state=SimpleNamespace(attendance_id="899", clock_out_at_utc=yesterday),
    )

    assert app._mc_state_machine.state == MCState.MISSING_CLOCKIN_PROMPTED


def test_leaving_remote_active_closes_the_banner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The green "working Remote" banner must not survive the clock-out."""
    app, _notifications, ui_calls = _make_tray(tmp_path, monkeypatch)

    app._on_mc_state_changed(
        MCState.REMOTE_ACTIVE,
        MCState.CLOCKED_OUT,
        {"shift_id": "2026-12-03", "project_name": None, "attendance_id": "900"},
    )

    assert app._close_mc_banner in ui_calls


# ── Hiding the banner must leave a way back ────────────────────────────────

def test_dismissing_hides_the_banner_for_the_shift(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, _notifications, ui_calls = _make_tray(tmp_path, monkeypatch)
    snapshot = _active_shift_snapshot()
    with app._server_state_lock:
        app._server_snapshot = snapshot
    app._sync_missing_clockin_state(
        result=SimpleNamespace(shift_active=True, attendance_active=False, overtime_active=False),
        hello_is_authoritative=True,
        attendance_is_authoritative=True,
        snapshot=snapshot,
        attendance_state=SimpleNamespace(attendance_id=None),
    )
    ui_calls.clear()

    app._handle_mc_dismiss()

    assert app._mc_state_machine.state == MCState.MISSING_CLOCKIN_DISMISSED
    assert app._close_mc_banner in ui_calls
    assert (tmp_path / "dismissed.json").exists()
    # The next authoritative poll must not resurrect the banner.
    app._sync_missing_clockin_state(
        result=SimpleNamespace(shift_active=True, attendance_active=False, overtime_active=False),
        hello_is_authoritative=True,
        attendance_is_authoritative=True,
        snapshot=snapshot,
        attendance_state=SimpleNamespace(attendance_id=None),
    )
    assert app._mc_state_machine.state == MCState.MISSING_CLOCKIN_DISMISSED
    assert app._show_missing_clockin_banner not in ui_calls


def test_tray_menu_offers_the_clock_in_check_while_missing_clock_in(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, _notifications, _ui_calls = _make_tray(tmp_path, monkeypatch)
    labels = [str(item.text) for item in app._build_menu().items]
    assert t("action_clockin_check", "en") not in labels

    snapshot = _active_shift_snapshot()
    app._sync_missing_clockin_state(
        result=SimpleNamespace(shift_active=True, attendance_active=False, overtime_active=False),
        hello_is_authoritative=True,
        attendance_is_authoritative=True,
        snapshot=snapshot,
        attendance_state=SimpleNamespace(attendance_id=None),
    )
    assert t("action_clockin_check", "en") in [
        str(item.text) for item in app._build_menu().items
    ]

    # Still there after the employee hides the banner or opts out.
    app._mc_state_machine.set_dismissed(app._mc_current_shift_id() or "unknown")
    assert t("action_clockin_check", "en") in [
        str(item.text) for item in app._build_menu().items
    ]
    app._mc_state_machine.set_opted_out(app._mc_current_shift_id() or "unknown")
    assert t("action_clockin_check", "en") in [
        str(item.text) for item in app._build_menu().items
    ]


def test_reopen_from_the_tray_restores_the_prompt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, _notifications, ui_calls = _make_tray(tmp_path, monkeypatch)
    snapshot = _active_shift_snapshot()
    with app._server_state_lock:
        app._server_snapshot = snapshot
    app._sync_missing_clockin_state(
        result=SimpleNamespace(shift_active=True, attendance_active=False, overtime_active=False),
        hello_is_authoritative=True,
        attendance_is_authoritative=True,
        snapshot=snapshot,
        attendance_state=SimpleNamespace(attendance_id=None),
    )
    app._mc_state_machine.set_dismissed(app._mc_current_shift_id() or "unknown")
    app.api_client.get_attendance_state.return_value = tts_api.TrackerAttendanceState(
        state="CLOCKED_OUT",
        attendance_id=None,
        clock_out_at_utc=None,
        can_clock_in_with_overtime=False,
        overtime_request_id=None,
        evaluated_at_utc=None,
    )

    app._handle_mc_reopen()

    assert app._mc_state_machine.state in (
        MCState.MISSING_CLOCKIN_PROMPTED,
        MCState.MISSING_CLOCKIN_RETRY_PENDING,
    )
    assert not (tmp_path / "dismissed.json").exists(), "reopening clears the dismissal"
    # dispatch_to_ui is stubbed in this file, so drain what it queued: the
    # reopen must ask for the banner to be painted again.
    shown: list[bool] = []
    app._show_missing_clockin_banner = lambda *a, **k: shown.append(True)
    for queued in list(ui_calls):
        if callable(queued):
            queued()
    assert shown, "reopening must re-show the Missing Clock-in banner"
