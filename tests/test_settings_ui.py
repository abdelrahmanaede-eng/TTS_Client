"""Settings window: layout guards that a headless test can still pin.

The window itself needs a display, so these tests assert the *source* rules that
were expensive to discover by hand:

* the panel must never scroll to the top when a control takes focus (Tk reports
  the focus event against the canvas window item, not the control);
* a mirrored widget that is bound to a textvariable must not have its ``text``
  written back (ttk reports the variable *name* from ``cget("text")``);
* the card layout needs the private ttk family, otherwise every checkbox paints
  the theme's grey background on a white card.

Since the QUAL-01 refactor (A8) the Settings window lives in
``time_tracker/ui/settings_dialog.py``; the ``dialogs.show_settings_dialog_async``
entry point is a thin wrapper that must stay thin.
"""

from __future__ import annotations

import unittest
from pathlib import Path

import time_tracker.ui.dialogs as dialogs
import time_tracker.ui.settings_dialog as settings_dialog
from time_tracker.localization.i18n import TRANSLATIONS

SOURCE = Path(dialogs.__file__).read_text(encoding="utf-8")
SETTINGS_SOURCE = Path(settings_dialog.__file__).read_text(encoding="utf-8")


def _settings_source() -> str:
    return SETTINGS_SOURCE


class TestScrollJump(unittest.TestCase):
    def test_focus_reveal_reads_the_focused_widget_not_the_event(self) -> None:
        start = SOURCE.index("def _reveal_focused(")
        body = SOURCE[start:start + 1200]
        self.assertIn("canvas.focus_get()", body)
        self.assertNotIn("focused = event.widget", body)

    def test_container_focus_is_ignored(self) -> None:
        start = SOURCE.index("def _reveal_focused(")
        body = SOURCE[start:start + 1200]
        self.assertIn("focused is inner or focused is outer", body)

    def test_scroll_fraction_never_jumps_to_the_top_for_a_visible_widget(self) -> None:
        # The reported bug: a visible control received focus and the panel
        # jumped to 0.0 because the container itself (top = 0) was measured.
        self.assertIsNone(
            dialogs._scroll_fraction_for_focus(420, 450, 700, 1300, 260)
        )
        self.assertEqual(
            dialogs._scroll_fraction_for_focus(0, 1300, 700, 1300, 260),
            0.0,
            "a full-height container still maps to the top - hence the guard",
        )


class TestMirrorKeepsVariableValues(unittest.TestCase):
    def test_text_is_not_remembered_for_variable_bound_widgets(self) -> None:
        start = SOURCE.index("def _remember_layout(")
        body = SOURCE[start:start + 1600]
        self.assertIn('cget("textvariable")', body)
        self.assertIn("if not bound_to_variable:", body)


class TestSettingsLayout(unittest.TestCase):
    def setUp(self) -> None:
        self.src = _settings_source()

    def test_cards_use_a_private_ttk_family(self) -> None:
        self.assertIn('SELECT_STYLE = "SettingsRTL"', self.src)
        self.assertIn("style_prefix=SELECT_STYLE", self.src)
        self.assertIn("background=self.CARD", self.src)
        # A live language switch must re-apply the private family, because
        # apply_rtl() only reconfigures the shared one.
        self.assertIn(
            "configure_rtl_widget_styles(self.lang, prefix=SELECT_STYLE, background=self.CARD)",
            self.src,
        )

    def test_spinboxes_are_ttk(self) -> None:
        import re

        self.assertIn("ttk.Spinbox(", self.src)
        # "ttk.Spinbox(" contains "tk.Spinbox(", so the classic widget needs a
        # word-boundary check rather than a plain substring.
        self.assertIsNone(re.search(r"(?<!t)tk\.Spinbox\(", self.src))

    def test_every_label_is_registered_for_retranslation(self) -> None:
        self.assertIn("def _reg(self", self.src)
        self.assertIn("def _retranslate(self", self.src)
        # The header is built before the cards exist and used to stay in
        # the previous language after a switch.
        self.assertIn('_reg(self.header_title, "settings_title")', self.src)
        self.assertIn('_reg(self.header_sub, "server_schedule_note")', self.src)

    def test_scroll_position_survives_a_language_switch(self) -> None:
        self.assertIn("_restore_scroll(position)", self.src)
        self.assertIn("canvas.yview_moveto(max(0.0, min(1.0, position)))", self.src)

    def test_data_card_has_its_own_title(self) -> None:
        # The retention field label was used as the section heading, so the
        # card read "Retention (days, 0 = keep forever):" twice.
        self.assertIn('_card("sec_data"', self.src)

    def test_one_builder_per_card(self) -> None:
        """QUAL-01: the window is assembled from per-card builders, not one
        giant function; every builder must exist and be called from ``build``."""
        for builder in (
            "_build_language_card",
            "_build_theme_card",
            "_build_features_card",
            "_build_data_card",
            "_build_update_card",
            "_build_projects_card",
            "_build_action_bar",
        ):
            self.assertIn(f"def {builder}(self", self.src)
            self.assertIn(f"self.{builder}()", self.src)

    def test_dialogs_entry_point_is_only_a_wrapper(self) -> None:
        """The old ~800-line body must not come back into dialogs.py."""
        start = SOURCE.index("def show_settings_dialog_async(")
        end = SOURCE.index("\ndef ", start + 1)
        wrapper = SOURCE[start:end]
        self.assertLess(len(wrapper.splitlines()), 40)
        self.assertIn(
            "from time_tracker.ui.settings_dialog import show_settings_dialog_async",
            wrapper,
        )


class TestSectionTitles(unittest.TestCase):
    def test_data_section_is_translated(self) -> None:
        for lang in ("en", "ar"):
            self.assertIn("sec_data", TRANSLATIONS[lang], f"missing sec_data for {lang}")


if __name__ == "__main__":
    unittest.main()
