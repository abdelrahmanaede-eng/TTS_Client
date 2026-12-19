"""Tests for the Settings refactor (A8): per-card builders, search, reset.

The window is opened on the real Tk UI thread (skipped silently when Tk is
unavailable, like the other dialog tests). ``Config.save`` is patched so a
test never touches the employee's real config.json.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from time_tracker.core.config import DEFAULT_UPDATE_SOURCE, Config
from time_tracker.localization.i18n import t
from time_tracker.ui import dialogs
from time_tracker.ui import settings_dialog as settings_module

SETTINGS_SOURCE = Path(settings_module.__file__).read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# Pure logic (no display needed)
# ---------------------------------------------------------------------------

class TestCardSearchMatching:
    def _window(self, lang: str = "en"):
        window = object.__new__(settings_module._SettingsWindow)
        window.lang = lang
        return window

    def test_empty_query_matches_every_card(self) -> None:
        window = self._window()
        card = {"title_key": "sec_data", "keys": []}
        assert window._card_matches(card, "") is True

    def test_matches_title_label_and_hint_case_insensitively(self) -> None:
        window = self._window("en")
        card = {
            "title_key": "sec_data",
            "keys": [
                ("lbl_retention_days", "", {}),
                ("retention_hint", "", {}),
            ],
        }
        assert window._card_matches(card, "retention") is True
        assert window._card_matches(card, "RETENTION") is True
        assert window._card_matches(card, "keep forever") is True  # from the hint
        assert window._card_matches(card, "dashboard") is False

    def test_matches_arabic_text(self) -> None:
        window = self._window("ar")
        card = {"title_key": "sec_data", "keys": [("lbl_backup_keep", "", {})]}
        assert window._card_matches(card, "الاحتفاظ") is True
        assert window._card_matches(card, "البريد") is False

    def test_matches_button_prefix_text(self) -> None:
        window = self._window("en")
        card = {"title_key": "tab_projects", "keys": [("btn_refresh_projects", "", {})]}
        assert window._card_matches(card, "refresh from server") is True


class TestExceptionNarrowingGuard:
    """QUAL-02: the new Settings module must not regress to blanket catches."""

    def test_only_documented_defensive_catches_remain(self) -> None:
        lines = SETTINGS_SOURCE.splitlines()
        broad = [
            (i, line)
            for i, line in enumerate(lines, 1)
            if "except Exception" in line
        ]
        assert len(broad) <= 2, f"unexpected broad catches: {broad}"
        for _lineno, line in broad:
            assert "noqa: BLE001" in line or "defensive" in line, line

    def test_specific_exception_types_are_used(self) -> None:
        for expected in (
            "except tk.TclError",
            "except (sqlite3.Error, OSError)",
            "except (TrackerApiError, sqlite3.Error",
        ):
            assert expected in SETTINGS_SOURCE, expected


# ---------------------------------------------------------------------------
# Tk tests
# ---------------------------------------------------------------------------

def _open_settings(monkeypatch: pytest.MonkeyPatch, config: Config | None = None):
    """Build the Settings window synchronously; returns (window, saved, cfg)."""
    if not dialogs._tk_available:
        return None
    master = dialogs.ensure_ui_thread()
    if master is None:
        return None
    monkeypatch.setattr(settings_module, "dispatch_to_ui", lambda fn, fallback=None: fn())
    monkeypatch.setattr(Config, "save", lambda self, path=None: None)
    saved: list[Config] = []
    cfg = config or Config(language="en")
    settings_module._last_settings_window = None
    settings_module.show_settings_dialog_async(cfg, saved.append)
    window = settings_module._last_settings_window
    assert window is not None
    return window, saved, cfg


def _close(window) -> None:
    try:
        window.root.destroy()
    except Exception:
        pass
    settings_module._last_settings_window = None


class TestSettingsWindow:
    def test_builds_one_card_per_builder(self, monkeypatch: pytest.MonkeyPatch) -> None:
        opened = _open_settings(monkeypatch)
        if opened is None:
            return
        window, _saved, _cfg = opened
        try:
            titles = [c["title_key"] for c in window.cards]
            assert titles == [
                "sec_language",
                "sec_dashboard",
                "tab_features",
                "sec_data",
                "sec_update",
                "tab_projects",
            ]
            # Every card is packed and has at least its title in the search index.
            assert all(c["frame"].winfo_manager() == "pack" for c in window.cards)
        finally:
            _close(window)

    def test_search_filters_cards_and_reports_no_results(self, monkeypatch: pytest.MonkeyPatch) -> None:
        opened = _open_settings(monkeypatch)
        if opened is None:
            return
        window, _saved, _cfg = opened
        try:
            window.search_var.set("shortcut")
            window._apply_search()
            visible = [c["title_key"] for c in window.cards if c["frame"].winfo_manager()]
            assert visible == ["tab_features"]

            window.search_var.set("zzzz-no-such-setting")
            window._apply_search()
            visible = [c["title_key"] for c in window.cards if c["frame"].winfo_manager()]
            assert visible == []
            assert window.no_results_lbl.winfo_manager() == "pack"
            assert t("settings_no_results", "en") in window.no_results_lbl.cget("text")

            window.search_var.set("")
            window._apply_search()
            visible = [c["title_key"] for c in window.cards if c["frame"].winfo_manager()]
            assert len(visible) == 6
            assert window.no_results_lbl.winfo_manager() == ""
        finally:
            _close(window)

    def test_language_switch_retranslates_and_keeps_search_working(self, monkeypatch: pytest.MonkeyPatch) -> None:
        opened = _open_settings(monkeypatch, config=Config(language="ar"))
        if opened is None:
            return
        window, _saved, _cfg = opened
        try:
            assert window.lang == "ar"
            # An Arabic word from the features card filters down to that card.
            window.search_var.set("اختصارات")
            window._apply_search()
            assert [c["title_key"] for c in window.cards if c["frame"].winfo_manager()] == ["tab_features"]

            window._switch_language("en")
            assert window.lang == "en"
            # Card titles are retranslated in place.
            lang_title = next(
                widget for widget, key, _prefix, _fmt in window.translations if key == "sec_language"
            )
            assert t("sec_language", "en") in lang_title.cget("text")
            # The old Arabic query matches nothing in English; a new English
            # query matches again, so the filter follows the language switch.
            assert [c["title_key"] for c in window.cards if c["frame"].winfo_manager()] == []
            window.search_var.set("shortcut")
            window._apply_search()
            assert [c["title_key"] for c in window.cards if c["frame"].winfo_manager()] == ["tab_features"]
        finally:
            _close(window)

    def test_reset_to_defaults_restores_form_and_save_applies(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        cfg = Config(
            language="ar",
            dashboard_theme="dark",
            retention_days=30,
            backup_keep_count=3,
            event_dialog_enabled=False,
            enable_hotkeys=False,
            update_source_path="https://example.com/version.json",
            presence_check_override_min=2,
        )
        opened = _open_settings(monkeypatch, config=cfg)
        if opened is None:
            return
        window, saved, _cfg = opened
        try:
            window._reset_to_defaults()
            assert window.lang_var.get() == "en"
            assert window.lang == "en"
            assert window.theme_var.get() == "light"
            assert window.retention_var.get() == "90"
            assert window.backup_keep_var.get() == "8"
            assert bool(window.event_dialog_var.get()) is True
            assert bool(window.hotkeys_var.get()) is True
            assert window.update_entry.get() == DEFAULT_UPDATE_SOURCE
            assert window.interval_var.get() == str(window.default_interval)
            assert "Defaults restored" in window.reset_status_lbl.cget("text")

            window._save()
            assert len(saved) == 1
            new_cfg = saved[0]
            assert new_cfg.language == "en"
            assert new_cfg.dashboard_theme == "light"
            assert new_cfg.retention_days == 90
            assert new_cfg.backup_keep_count == 8
            assert new_cfg.event_dialog_enabled is True
            assert new_cfg.enable_hotkeys is True
            assert new_cfg.update_source_path == DEFAULT_UPDATE_SOURCE
            assert new_cfg.presence_check_override_min == window.default_interval
        finally:
            settings_module._last_settings_window = None

    def test_save_keeps_form_choices_and_preserves_non_ui_fields(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        cfg = Config(
            language="ar",
            enable_notifications=True,
            log_level="DEBUG",
            required_update_publisher="Bussma EA",
            grace_period_seconds=120,
            meeting_min_seconds=25,
        )
        opened = _open_settings(monkeypatch, config=cfg)
        if opened is None:
            return
        window, saved, _cfg = opened
        try:
            window.theme_var.set("warm")
            window.retention_var.set("45")
            window.backup_keep_var.set("5")
            window.event_dialog_var.set(False)
            window.hotkeys_var.set(False)
            window.update_entry.delete(0, "end")
            window.update_entry.insert(0, "  https://updates.example.com/v.json  ")
            window.interval_var.set("7")
            window._save()
            assert len(saved) == 1
            new_cfg = saved[0]
            assert new_cfg.language == "ar"
            assert new_cfg.dashboard_theme == "warm"
            assert new_cfg.retention_days == 45
            assert new_cfg.backup_keep_count == 5
            assert new_cfg.event_dialog_enabled is False
            assert new_cfg.enable_hotkeys is False
            assert new_cfg.update_source_path == "https://updates.example.com/v.json"
            assert new_cfg.presence_check_override_min == 7
            # Fields the dialog does not edit are preserved verbatim.
            assert new_cfg.enable_notifications is True
            assert new_cfg.log_level == "DEBUG"
            assert new_cfg.required_update_publisher == "Bussma EA"
            assert new_cfg.grace_period_seconds == 120
            assert new_cfg.meeting_min_seconds == 25
            # Policy features stay pinned on.
            assert new_cfg.autostart_enabled is True
            assert new_cfg.enable_app_tracking is True
            assert new_cfg.meeting_auto_detect is True
        finally:
            settings_module._last_settings_window = None
