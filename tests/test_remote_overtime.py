"""A remote session opened on a day with no scheduled shift is overtime.

D3 (DECISIONS §23) and FR-12: activity on a non-work day is booked by the
Server as remote overtime, never as an ordinary clock-in. The Desktop must not
say "working Remote" and must never ask for a Clock-in on such a day — from
the first session, at clock-out, and when the employee returns to the machine.
"""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from time_tracker.core.away_clockout import AUTO_CLOCKOUT_GRACE_SECONDS
from time_tracker.core.config import Config
from time_tracker.core.database import Database
from time_tracker.core.remote_eligibility import is_scheduled_day_off
from time_tracker.core.tracker import ActivityTracker
from time_tracker.localization.i18n import t
from time_tracker.system import tts_api
from time_tracker.ui import banner as banner_module
from time_tracker.ui import tray as tray_module
from time_tracker.ui.banner import MissingClockinBanner
from time_tracker.ui.tray import TrayApp

NOW = datetime(2026, 12, 12, 12, 0, tzinfo=timezone.utc)  # a Saturday


def _plan(*, is_day_off: bool = True, clock: str = "09:00") -> SimpleNamespace:
    """A loaded remote plan whose Saturday grid is (or is not) a work day."""
    return SimpleNamespace(
        project_id="15",
        project_name="ai model",
        work_type="remote",
        time_zone_id="Africa/Cairo",
        clock_in=clock,
        clock_out="17:00",
        working_days=(),
        week=(SimpleNamespace(day_index=6, is_working_day=not is_day_off, status="off" if is_day_off else "remote"),),
    )


def _shift(*, is_day_off: bool = True) -> SimpleNamespace:
    return SimpleNamespace(is_day_off=is_day_off, date="2026-12-12", start_utc=None, end_utc=None)


class TestScheduledDayOff:
    def test_server_shift_says_day_off(self) -> None:
        assert is_scheduled_day_off(_shift(is_day_off=True), (), NOW) is True

    def test_loaded_plan_marks_today_off(self) -> None:
        assert is_scheduled_day_off(None, (_plan(),), NOW) is True

    def test_a_work_day_is_not_overtime(self) -> None:
        assert is_scheduled_day_off(_shift(is_day_off=False), (_plan(is_day_off=False),), NOW) is False

    def test_unknown_plans_are_not_claimed_as_overtime(self) -> None:
        # Nothing from the Server: we must not invent an overtime classification.
        assert is_scheduled_day_off(None, (), NOW) is False


def _make_tray(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[TrayApp, list[tuple[str, str]]]:
    monkeypatch.setattr(tray_module, "get_opt_out_state_path", lambda: tmp_path / "opt.json")
    monkeypatch.setattr(tray_module, "get_missing_clockin_signal_path", lambda: tmp_path / "sig.json")
    monkeypatch.setattr(
        tray_module, "get_missing_clockin_dismissed_path", lambda: tmp_path / "dismissed.json"
    )
    db = Database(tmp_path / "data.db")
    config = Config(language="en")
    tracker = ActivityTracker(db, config)
    app = TrayApp(db, config, tracker, auth_session=MagicMock(), api_client=MagicMock())
    notifications: list[tuple[str, str]] = []
    app._on_notification = lambda msg, title="": notifications.append((msg, title))
    app._remote_collector = MagicMock()
    app._remote_uploader = None
    app._refresh_capture_authority = lambda: True  # type: ignore[method-assign]
    app._on_server_state_change = lambda: None  # type: ignore[method-assign]
    return app, notifications


def _open_session(app: TrayApp, *, day_off: bool) -> None:
    session = tts_api.TrackerWorkSession(
        attendance_id="162",
        project_id="15",
        project_name="ai model",
        check_in_utc="2026-12-12T13:37:40Z",
        is_open=True,
        tracker_allowed=True,
    )
    with app._server_state_lock:
        # Keyword arguments on purpose: ``TrackerHelloData`` takes
        # (session, settings, shift, holidays, server_time_utc), so a positional
        # shift lands in ``settings`` and the day-off answer then comes from the
        # plan and the *real* weekday — the test passed only on a Saturday.
        app._server_snapshot = tts_api.TrackerHelloData(
            session=session,
            settings=None,
            shift=_shift(is_day_off=day_off),
            holidays=(),
            server_time_utc=None,
        )
        app._remote_plans = (_plan(is_day_off=day_off),)
    app.tracker.set_remote_work_snapshot(
        attendance_id="162",
        project_id="15",
        project_name="ai model",
        active=True,
        tracker_allowed=True,
    )


def _rendered_overtime_banner_texts(mode: str) -> list[str]:
    """Build a banner with Tk widgets mocked; return every label's text."""
    texts: list[str] = []
    win = MagicMock()
    win.winfo_children.return_value = []

    def _label(*_args: object, **kwargs: object) -> MagicMock:
        text = kwargs.get("text")
        if isinstance(text, str):
            texts.append(text)
        return MagicMock()

    with (
        patch.object(banner_module.tk, "Toplevel", return_value=win),
        patch.object(banner_module.tk, "Frame", return_value=MagicMock()),
        patch.object(banner_module.tk, "Label", side_effect=_label),
        patch.object(banner_module.ttk, "Button", return_value=MagicMock()),
        patch.object(MissingClockinBanner, "_position_window"),
        patch.object(MissingClockinBanner, "_tick_duration"),
    ):
        banner = MissingClockinBanner(MagicMock(), "en")
        if mode == "live":
            banner.switch_to_remote_active(
                "ai model", "2026-12-12T13:37:40Z", "en", overtime=True
            )
        else:
            banner.switch_to_remote_overtime_closed("ai model", "en")
    return texts


class TestRemoteOvertimeAnnouncement:
    def test_session_start_says_overtime_and_not_working_remote(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        app, notifications = _make_tray(tmp_path, monkeypatch)
        _open_session(app, day_off=True)

        app._sync_remote_work_snapshot(app._server_snapshot.session, "hello")

        assert notifications == [
            (
                t("notif_remote_overtime_active", "en", project="ai model"),
                t("notif_remote_overtime_active_title", "en"),
            )
        ]
        assert "162" in app._notified_remote_overtime_ids

    def test_a_work_day_keeps_the_ordinary_remote_wording(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        app, notifications = _make_tray(tmp_path, monkeypatch)
        _open_session(app, day_off=False)

        app._sync_remote_work_snapshot(app._server_snapshot.session, "hello")

        assert notifications == [
            (
                t("notif_remote_active", "en", project="ai model"),
                t("notif_remote_active_title", "en"),
            )
        ]
        assert "162" not in app._notified_remote_overtime_ids

    def test_clockout_on_a_day_off_says_overtime_saved(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        app, notifications = _make_tray(tmp_path, monkeypatch)
        _open_session(app, day_off=True)
        app.api_client.clock_out_remote.return_value = tts_api.TrackerClockOutResult(
            success=True, attendance_id="162", clock_out_at_utc="2026-12-12T13:57:35Z", message=None
        )

        app._auto_clockout_worker("162", AUTO_CLOCKOUT_GRACE_SECONDS)

        assert notifications == [
            (
                t("notif_remote_overtime_clockout", "en", project="ai model"),
                t("notif_remote_overtime_clockout_title", "en"),
            )
        ]
        # The generic away wording tells them to clock in again — wrong on a
        # day off, where no ordinary clock-in applies.
        assert all("notif_auto_clockout_away" not in msg for msg, _ in notifications)

    def test_a_non_string_project_name_never_leaks_into_the_banner(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A mock/odd project name must not render as '<MagicMock ...>'.

        The banner resolves names through ``_hub_session_project_name``; a
        non-string must be discarded so the cached name (or no line at all)
        is used instead of a Python repr.
        """
        app, _notifications = _make_tray(tmp_path, monkeypatch)
        session = SimpleNamespace(project_name=MagicMock(), project_id="15")
        # With no cached project either, the answer is simply "no name".
        assert app._hub_session_project_name(session) is None

        # A real string is passed through unchanged.
        session.project_name = "ai model"
        assert app._hub_session_project_name(session) == "ai model"

    def test_a_non_string_hub_name_falls_back_to_the_cached_project(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The bad object is discarded, not printed — the cache names the project."""
        app, _notifications = _make_tray(tmp_path, monkeypatch)
        monkeypatch.setattr(
            app.db,
            "get_project_by_remote_id",
            lambda project_id: {"name": "ai model"} if project_id == "15" else None,
        )
        session = SimpleNamespace(project_name=MagicMock(), project_id="15")
        assert app._hub_session_project_name(session) == "ai model"

    def test_live_and_return_banners_render_the_real_project_name(self) -> None:
        """Both overtime dialogs show 'ai model' and never a Python repr."""
        for mode in ("live", "closed"):
            texts = _rendered_overtime_banner_texts(mode)
            assert any("Overtime project: ai model" in text for text in texts)
            assert any("ai model" in text for text in texts)
            assert all("MagicMock" not in text for text in texts)
            assert any("Overtime" in text for text in texts)
            if mode == "live":
                assert any("You are working Remote Overtime" == text for text in texts)
            else:
                assert any("Your Remote Overtime was saved" == text for text in texts)

    def test_banner_wording_for_live_and_return_never_asks_for_clockin(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Both surfaces exist in both languages: the live overtime banner and
        # the read-only result banner left on screen for the return to the PC.
        for lang in ("en", "ar"):
            assert "overtime" in t("banner_remote_overtime_title", lang).lower() or "إضافي" in t(
                "banner_remote_overtime_title", lang
            )
            assert "ai model" in t(
                "banner_remote_overtime_project", lang, project="ai model"
            )
            assert t("banner_remote_overtime_closed_title", lang)
            # If the words "Clock-in" appear at all it is only to say it does
            # not apply — never an instruction to perform one.
            for key in ("banner_remote_overtime_message",):
                text = t(key, lang).lower()
                if "clock-in" in text or "clock in" in text:
                    assert ("does not apply" in text) or ("مش بيطبيق" in text)
