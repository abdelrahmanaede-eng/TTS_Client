"""Unit tests for the internationalization (i18n) module."""

import re
import unittest
from time_tracker.localization.i18n import TRANSLATIONS, t


class TestI18n(unittest.TestCase):
    def test_translations_dict_structure(self):
        """Both 'en' and 'ar' language sets must exist."""
        self.assertIn("en", TRANSLATIONS)
        self.assertIn("ar", TRANSLATIONS)
        self.assertGreater(len(TRANSLATIONS["en"]), 40)
        self.assertGreater(len(TRANSLATIONS["ar"]), 40)

    def test_translation_symmetry(self):
        """All keys in 'en' must also be translated into 'ar'."""
        en_keys = set(TRANSLATIONS["en"].keys())
        ar_keys = set(TRANSLATIONS["ar"].keys())
        missing_in_ar = en_keys - ar_keys
        missing_in_en = ar_keys - en_keys
        self.assertEqual(missing_in_ar, set(), f"Keys missing in Arabic: {missing_in_ar}")
        self.assertEqual(missing_in_en, set(), f"Keys missing in English: {missing_in_en}")

    def test_basic_translation(self):
        """Translate basic strings without placeholders."""
        self.assertEqual(t("action_quit", "en"), "Quit")
        self.assertEqual(t("action_quit", "ar"), "خروج")
        self.assertEqual(t("ot_yes", "ar"), "نعم، سجّل كوقت إضافي")
        self.assertEqual(t("btn_save_settings", "en"), "Save Settings")
        self.assertEqual(t("btn_save_settings", "ar"), "حفظ الإعدادات")

    def test_formatting_placeholders(self):
        """Translate strings containing formatting placeholders."""
        en_res = t("menu_today_worked", "en", worked="5h 20m")
        self.assertEqual(en_res, "Today: 5h 20m worked")

        ar_res = t("menu_today_worked", "ar", worked="5h 20m")
        self.assertEqual(ar_res, "اليوم: 5h 20m عمل")

        self.assertEqual(
            t("notif_remote_clockout", "en"),
            "The TTS Server confirmed your mobile clock-out. Activity recording has stopped.",
        )
        self.assertEqual(
            t("notif_remote_clockout", "ar"),
            "أكد خادم TTS تسجيل خروجك من الهاتف. تم إيقاف تسجيل النشاط.",
        )

    def test_fallback_behavior(self):
        """Fallback to English if key missing or language unrecognized."""
        # Non-existent language code falls back to 'en'
        self.assertEqual(t("action_quit", "fr"), "Quit")
        # Non-existent key returns key itself
        self.assertEqual(t("non_existent_key_xyz", "en"), "non_existent_key_xyz")
        self.assertEqual(t("non_existent_key_xyz", "ar"), "non_existent_key_xyz")

    def test_menu_labels_escape_the_ampersand(self):
        """A single ``&`` in a tray menu label is an accelerator, not a character.

        pystray hands the text to a native Win32 menu, which drops the ``&`` and
        underlines the next character: "Today & totals" rendered as "Today
        _totals" (bug F1, E2E 2026-12-11). A literal ampersand must be written
        ``&&``. Only the tray strings need this — a Tk label keeps a bare ``&``.
        """
        menu_prefixes = ("menu_", "action_", "erp_")
        for key, text in TRANSLATIONS["en"].items():
            if not key.startswith(menu_prefixes):
                continue
            single = re.findall(r"(?<!&)&(?!&)", text)
            self.assertEqual(single, [], f"{key} has an unescaped &: {text!r}")


if __name__ == "__main__":
    unittest.main()
