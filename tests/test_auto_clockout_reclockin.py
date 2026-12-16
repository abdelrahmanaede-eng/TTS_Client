"""Tests for the auto clock-out re-clock-in dialog, filtering, and API."""

from __future__ import annotations

import json
import urllib.request
from pathlib import Path
from unittest import mock

import pytest

from time_tracker.core.missing_clockin_state import MCState, MissingClockinStateMachine
from time_tracker.system import tts_api
from time_tracker.system.tts_api import TrackerAttendancePlan, TrackerProjectOption
from time_tracker.system.tts_auth import TrackerAuthProfile, TrackerAuthSession
from time_tracker.ui import banner as banner_module
from time_tracker.ui.banner import MissingClockinBanner
from time_tracker.ui import tray as tray_module


def _session(user_id: str = "emp-42") -> TrackerAuthSession:
    profile = TrackerAuthProfile(
        "tenant",
        "emp@example.com",
        "dev-1",
        "tok-1",
        "https://apiv2.bussma.com",
    )
    return TrackerAuthSession(
        profile,
        "access-tok",
        None,
        user_id,
        "Employee",
        profile.email,
    )


def test_clock_in_remote_without_overtime_sends_project_and_user_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: list[urllib.request.Request] = []

    class FakeResp:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def read(self) -> bytes:
            return json.dumps(
                {
                    "success": True,
                    "attendanceId": 901,
                    "projectId": 123,
                }
            ).encode("utf-8")

    def fake_urlopen(req: urllib.request.Request, timeout: int = 15):
        captured.append(req)
        return FakeResp()

    monkeypatch.setattr(tts_api, "urlopen", fake_urlopen)
    result = tts_api.TrackerApiClient(_session()).clock_in_remote(123)

    assert result.success is True
    assert result.attendance_id == "901"
    assert len(captured) == 1
    req = captured[0]
    assert req.full_url == "https://apiv2.bussma.com/api/Attendance/WorkFromHome"
    body = json.loads(req.data.decode("utf-8"))
    assert body == {"projectId": 123, "userId": "emp-42"}
    assert "overtimeRequestId" not in body


def test_mark_auto_closed_persists_previous_project_and_exposes_in_context(
    tmp_path: Path,
) -> None:
    auto_path = tmp_path / "last_auto_clockout.json"
    sm = MissingClockinStateMachine(
        tmp_path / "opt_out.json",
        tmp_path / "sig.json",
        auto_close_path=auto_path,
    )
    contexts: list[dict] = []
    sm._on_state_changed = lambda _old, _new, ctx: contexts.append(ctx)

    sm.mark_auto_closed("900", project_id="42", project_name="Alpha")

    reloaded = MissingClockinStateMachine(
        tmp_path / "opt_out.json",
        tmp_path / "sig.json",
        auto_close_path=auto_path,
    )
    assert reloaded._auto_closed is not None
    assert reloaded._auto_closed.project_id == "42"
    assert reloaded._auto_closed.project_name == "Alpha"

    reloaded._on_state_changed = lambda _old, _new, ctx: contexts.append(ctx)
    state = reloaded.evaluate(
        shift_active=True,
        attendance_active=False,
        tracker_allowed=True,
        shift_id="shift-1",
        attendance_id=None,
        project_name=None,
        clocked_out=True,
        close_reason=None,
        closed_attendance_id="900",
    )
    assert state == MCState.MISSING_CLOCKIN_PROMPTED
    assert contexts[-1]["auto_closed"] is True
    assert contexts[-1]["auto_close_project_id"] == "42"
    assert contexts[-1]["auto_close_project_name"] == "Alpha"


def test_filter_remote_tts_options_keeps_only_remote_work_type() -> None:
    """The auto clock-out banner offers ``workType: remote`` projects and
    ``workType: flexible`` projects whose plan marks today as remote.

    On-site and flexible-on-site projects are dropped. ``trackerAllowed``
    still never narrows the list (decision 1a, 2026-12-12).
    """
    from datetime import timezone

    app = object.__new__(tray_module.TrayApp)

    def _opt(
        pid: int,
        name: str,
        *,
        work_type: str = "remote",
        wfh: bool = True,
        flex_on_site: bool = False,
        tracker_allowed: bool | None = True,
    ) -> TrackerProjectOption:
        return TrackerProjectOption(
            project_id=pid,
            name=name,
            work_type=work_type,
            is_flexible=(work_type == "flexible"),
            work_from_home_allowed=wfh,
            flexible_on_site=flex_on_site,
            wfh_request_id=None,
            pending_wfh_request_id=None,
            wfh_request_allowed_now=True,
            tracker_allowed=tracker_allowed,
        )

    options = [
        _opt(1, "Remote + TTS",   work_type="remote",   wfh=True,  tracker_allowed=True),
        _opt(2, "Remote No TTS",  work_type="remote",   wfh=True,  tracker_allowed=False),
        _opt(3, "Remote No WFH",  work_type="remote",   wfh=False, tracker_allowed=True),
        _opt(4, "OnSite + TTS",   work_type="on_site",  wfh=True,  tracker_allowed=True),
        _opt(5, "Flex Remote",    work_type="flexible", wfh=True,  flex_on_site=False, tracker_allowed=True),
        _opt(6, "Flex OnSite",    work_type="flexible", wfh=True,  flex_on_site=True,  tracker_allowed=True),
        _opt(7, "Fallback Off",   work_type="remote",   wfh=True,  tracker_allowed=None),
        _opt(8, "Flex No Plan",   work_type="flexible", wfh=True,  flex_on_site=False, tracker_allowed=True),
    ]

    # Plan for project 5 (Flex Remote): flexibleWorkType = remote -> eligible.
    # Plan for project 6 (Flex OnSite): flexibleWorkType = on_site -> dropped.
    # Project 8 has no plan at all -> flexible without a plan is dropped.
    plans = (
        TrackerAttendancePlan(
            project_id="4",
            project_name="OnSite + TTS",
            time_zone_id=None,
            work_type="on_site",
            tracker_allowed=True,
            plan_name=None,
            plan_type=None,
            clock_in="09:00",
            clock_out="17:00",
            working_days=(),
        ),
        TrackerAttendancePlan(
            project_id="5",
            project_name="Flex Remote",
            time_zone_id=None,
            work_type="flexible",
            tracker_allowed=True,
            plan_name=None,
            plan_type=None,
            clock_in="09:00",
            clock_out="17:00",
            working_days=(),
            flexible_work_type="remote",
        ),
        TrackerAttendancePlan(
            project_id="6",
            project_name="Flex OnSite",
            time_zone_id=None,
            work_type="flexible",
            tracker_allowed=True,
            plan_name=None,
            plan_type=None,
            clock_in="09:00",
            clock_out="17:00",
            working_days=(),
            flexible_work_type="on_site",
        ),
    )

    filtered = app._filter_remote_tts_options(options, plans)
    # workType remote -> always in; flexible + remote plan -> in;
    # flexible + on_site plan -> out; flexible no plan -> out;
    # on_site -> out; trackerAllowed ignored.
    assert filtered == [
        (1, "Remote + TTS"),
        (2, "Remote No TTS"),
        (3, "Remote No WFH"),
        (5, "Flex Remote"),
        (7, "Fallback Off"),
    ]


def test_auto_clockout_banner_builds_one_clockin_button_and_dismiss() -> None:
    submitted: list[int] = []
    dismissed: list[bool] = []
    loaded_callbacks: list[object] = []

    def fake_load(cb) -> None:
        loaded_callbacks.append(cb)

    def fake_clock_in(pid: int, _report_err, _on_done) -> None:
        submitted.append(pid)

    with (
        mock.patch.object(banner_module, "tk") as fake_tk,
        mock.patch.object(banner_module, "ttk") as fake_ttk,
        mock.patch.object(MissingClockinBanner, "_position_window"),
    ):
        buttons: list[mock.MagicMock] = []

        def make_btn(*_a, **kw):
            b = mock.MagicMock()
            b.command = kw.get("command")
            b.__getitem__.side_effect = lambda k: "normal" if k == "state" else None
            buttons.append(b)
            return b

        fake_ttk.Button.side_effect = make_btn
        combo = mock.MagicMock()
        combo.current.return_value = 1
        fake_ttk.Combobox.return_value = combo
        fake_tk.Toplevel.return_value = mock.MagicMock()

        b = MissingClockinBanner(
            mock.MagicMock(),
            "ar",
            project_name="Alpha",
            auto_closed=True,
            close_reason="away",
            away_minutes=10,
            previous_project_id="10",
            load_clock_in_options=fake_load,
            on_clock_in=fake_clock_in,
            on_dismiss=lambda: dismissed.append(True),
        )

        assert len(loaded_callbacks) == 1
        # Only the single Clock-in action: no duplicate "continue" button.
        assert len(buttons) == 1

        # Simulate options loaded on UI thread
        b._on_project_options_loaded([(10, "Alpha"), (20, "Beta")], None)

        # Labels are project names only — no "(#id)" suffix. In an Arabic UI
        # they are bidi-wrapped for display (invisible LRM/RLM marks around the
        # Latin runs) while the raw names stay untouched on _project_options.
        from time_tracker.ui.dialogs import bidi_text

        combo.config.assert_any_call(
            values=[bidi_text("Alpha", "ar"), bidi_text("Beta", "ar")], state="readonly"
        )
        # Previous project (Alpha, index 0) is pre-selected.
        combo.current.assert_any_call(0)

        # Clock in on selected combobox index (1 -> Beta = 20)
        b._handle_clockin_selected()
        assert submitted == [20]

        # Dismiss with X -> stays clocked out
        b._handle_dismiss()
        assert dismissed == [True]


def test_auto_clockout_banner_hides_picker_for_empty_or_single_option() -> None:
    """Nothing to choose means no chooser on the auto clock-out card.

    Zero remote options hide the whole choice row and the Clock In button —
    only the status and the Reload link remain. A single remote option hides
    the dropdown too (one project is not a choice) while Clock In acts on it
    directly. Two or more options bring the dropdown back.
    """
    with (
        mock.patch.object(banner_module, "tk") as fake_tk,
        mock.patch.object(banner_module, "ttk") as fake_ttk,
        mock.patch.object(MissingClockinBanner, "_position_window"),
    ):
        fake_tk.Toplevel.return_value = mock.MagicMock()
        combo = mock.MagicMock()
        fake_ttk.Combobox.return_value = combo
        submitted: list[int] = []

        b = MissingClockinBanner(
            mock.MagicMock(),
            "en",
            project_name="Alpha",
            auto_closed=True,
            close_reason="away",
            previous_project_id="10",
            load_clock_in_options=lambda _cb: None,
            on_clock_in=lambda pid, _e, _d: submitted.append(pid),
        )
        label = b._select_project_label
        btn = b._clockin_btn

        # Zero remote options: picker row, dropdown and Clock In all hide.
        b._on_project_options_loaded([], None)
        label.pack_forget.assert_called()
        combo.pack_forget.assert_called()
        btn.pack_forget.assert_called()

        # A single remote option: the dropdown row hides, Clock In stays and
        # submits that one project (hidden combobox has no selection -> idx 0).
        b._on_project_options_loaded([(10, "Alpha")], None)
        btn.pack.assert_called_with(fill="x")
        combo.current.return_value = -1
        b._handle_clockin_selected()
        assert submitted == [10]

        # Several options again: the picker shows once more, above the action
        # button (``before=`` keeps label -> combo -> button order).
        b._on_project_options_loaded([(10, "Alpha"), (20, "Beta")], None)
        anchor = b._picker_anchor
        combo.pack.assert_called_with(fill="x", pady=(0, 8), before=anchor)
        label.pack.assert_called_with(fill="x", pady=(8, 2), before=anchor)


def test_auto_clockout_banner_preselects_previous_project_or_first() -> None:
    with (
        mock.patch.object(banner_module, "tk") as fake_tk,
        mock.patch.object(banner_module, "ttk") as fake_ttk,
        mock.patch.object(MissingClockinBanner, "_position_window"),
    ):
        combo = mock.MagicMock()
        fake_ttk.Combobox.return_value = combo
        fake_tk.Toplevel.return_value = mock.MagicMock()

        b = MissingClockinBanner(
            mock.MagicMock(),
            "en",
            project_name="OldProject",
            auto_closed=True,
            close_reason="away",
            previous_project_id="99",
            load_clock_in_options=lambda _cb: None,
            on_clock_in=lambda _pid, _e, _d: None,
        )
        b._on_project_options_loaded([(10, "Alpha"), (20, "Beta")], None)

        # Previous project is not eligible -> first eligible option is selected
        # and the single Clock-in button stays enabled for it.
        combo.current.assert_any_call(0)
        b._clockin_btn.config.assert_any_call(state="normal")

        b2 = MissingClockinBanner(
            mock.MagicMock(),
            "en",
            project_name="Beta",
            auto_closed=True,
            close_reason="away",
            previous_project_id="20",
            load_clock_in_options=lambda _cb: None,
            on_clock_in=lambda _pid, _e, _d: None,
        )
        b2._on_project_options_loaded([(10, "Alpha"), (20, "Beta")], None)
        combo.current.assert_any_call(1)


def test_banner_single_option_labels_button_with_project_name() -> None:
    """With exactly one eligible project the Clock In button carries its name.

    The dropdown is hidden, so without the name on the button the employee has
    no visible indication of which project they are clocking into.
    """
    with (
        mock.patch.object(banner_module, "tk") as fake_tk,
        mock.patch.object(banner_module, "ttk") as fake_ttk,
        mock.patch.object(MissingClockinBanner, "_position_window"),
    ):
        fake_tk.Toplevel.return_value = mock.MagicMock()
        combo = mock.MagicMock()
        fake_ttk.Combobox.return_value = combo
        submitted: list[int] = []

        b = MissingClockinBanner(
            mock.MagicMock(),
            "en",
            project_name="Old",
            auto_closed=True,
            close_reason="away",
            load_clock_in_options=lambda _cb: None,
            on_clock_in=lambda pid, _e, _d: submitted.append(pid),
        )
        b._on_project_options_loaded([(42, "Remote Alpha")], None)

        # The button text must include the project name.
        btn_config_calls = [str(c) for c in b._clockin_btn.config.call_args_list]
        assert any("Remote Alpha" in call for call in btn_config_calls), (
            f"Expected project name in button label, got calls: {btn_config_calls}"
        )

        # Clicking it submits the only available project without combobox.
        b._handle_clockin_selected()
        assert submitted == [42]


def test_away_clockout_guard_note_present_keeps_last_seen_wall() -> None:
    """``note_present`` must not clear ``_last_seen_wall``.

    If it did, a sleep/hibernate immediately after a meeting would not be
    detected as a gap on the next ``observe()`` call and the auto clock-out
    would be missed.
    """
    from time_tracker.core.away_clockout import AwayClockOutGuard, AwaySnapshot

    guard = AwayClockOutGuard(grace_seconds=600)
    base = 1_000_000.0

    # First observation establishes _last_seen_wall.
    snap = AwaySnapshot(
        clocked_in=True,
        attendance_id="att-1",
        idle_seconds=0.0,
        workstation_locked=False,
        now_wall=base,
        attendance_started_wall=base,
    )
    guard.observe(snap)
    assert guard._last_seen_wall == base  # type: ignore[attr-defined]

    # note_present (meeting active) must leave _last_seen_wall intact.
    guard.note_present(now_wall=base + 60)
    assert guard._last_seen_wall == base  # type: ignore[attr-defined]

    # A large gap after the meeting (simulate sleep) is now detectable.
    snap2 = AwaySnapshot(
        clocked_in=True,
        attendance_id="att-1",
        idle_seconds=10.0,
        workstation_locked=False,
        now_wall=base + 700,          # 700 s gap > 600 s grace
        attendance_started_wall=base,
    )
    fired = guard.observe(snap2)
    assert fired, "Guard should fire after a sleep gap larger than grace"


def test_tooltip_shows_not_recording_when_capture_off() -> None:
    """When nothing is being recorded the tooltip says 'Not Recording'.

    The employee's machine status (Active/Idle) is irrelevant when the tracker
    is not collecting, and showing it caused confusion: the tooltip read
    'Active | Worked 3h 20m' after a clock-out, implying the total was growing.
    """
    from time_tracker.localization.i18n import t

    # The key must exist in both languages.
    assert t("status_not_recording", "en") == "Not Recording"
    assert t("status_not_recording", "ar") != ""
    assert t("status_not_recording", "ar") != "status_not_recording"


def test_segment_post_clockout_grace_constant_is_named() -> None:
    """SEGMENT_POST_CLOCKOUT_GRACE_SECONDS must be a named constant in remote_upload."""
    from time_tracker.core import remote_upload

    assert hasattr(remote_upload, "SEGMENT_POST_CLOCKOUT_GRACE_SECONDS")
    assert remote_upload.SEGMENT_POST_CLOCKOUT_GRACE_SECONDS == 300
