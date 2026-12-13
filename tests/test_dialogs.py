"""Tests for the dialogs module watchdog against a stuck dialog flag."""
from __future__ import annotations

import re
import time
import unittest
from pathlib import Path

import time_tracker.ui.dialogs as dialogs


#: A Tk font tuple takes an integer point size. ``("Segoe UI", 9.5)`` is not a
#: style preference — Tk raises ``expected integer but got "9.5"`` while the
#: widget is being created, so the dialog stops drawing at that line and the
#: employee sees an empty window with only its title. That is exactly what the
#: remote meeting prompt did in v1.7.4 (log: ``dialogs:4001 - expected integer
#: but got "9.5"``), leaving a blank "Meeting Detected" box on screen.
_FLOAT_FONT_RE = re.compile(r"font\s*=\s*\(\s*[\"'][^\"']*[\"']\s*,\s*(-?\d+\.\d+)")


class TestTkFontSizes(unittest.TestCase):
    def test_every_font_size_is_an_integer(self) -> None:
        ui_dir = Path(dialogs.__file__).resolve().parent
        offenders: list[str] = []
        for path in sorted(ui_dir.glob("*.py")):
            for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
                match = _FLOAT_FONT_RE.search(line)
                if match:
                    offenders.append(f"{path.name}:{lineno} → {match.group(1)}")
        self.assertEqual(offenders, [], "Tk font sizes must be integers: " + ", ".join(offenders))


class TestDialogFlagWatchdog(unittest.TestCase):
    def tearDown(self) -> None:
        with dialogs._dialog_lock:
            dialogs._is_dialog_active = False

    def _set(self, active: bool, heartbeat_age: float) -> None:
        with dialogs._dialog_lock:
            dialogs._is_dialog_active = active
            dialogs._dialog_heartbeat_ts = time.monotonic() - heartbeat_age

    def test_fresh_heartbeat_reports_showing(self) -> None:
        self._set(True, heartbeat_age=0.0)
        self.assertTrue(dialogs.is_dialog_showing())
        # Flag must remain set for a healthy dialog.
        self.assertTrue(dialogs._is_dialog_active)

    def test_stale_flag_auto_clears(self) -> None:
        """A dialog that died without cleanup must not block future popups forever."""
        self._set(True, heartbeat_age=dialogs._DIALOG_STALE_SECONDS + 30.0)
        self.assertFalse(dialogs.is_dialog_showing())
        self.assertFalse(dialogs._is_dialog_active)

        # Once cleared, a new popup is allowed again.
        self.assertFalse(dialogs.is_dialog_showing())

    def test_clear_flag_reports_not_showing(self) -> None:
        self._set(False, heartbeat_age=0.0)
        self.assertFalse(dialogs.is_dialog_showing())

    def test_heartbeat_helper_updates_timestamp(self) -> None:
        with dialogs._dialog_lock:
            dialogs._dialog_heartbeat_ts = time.monotonic() - 500.0
        dialogs._touch_dialog_heartbeat()
        with dialogs._dialog_lock:
            self.assertGreaterEqual(
                dialogs._dialog_heartbeat_ts, time.monotonic() - 1.0
            )


    def test_retired_export_dialogs_are_not_exposed(self) -> None:
        """Export UI was retired: no helper may open a real dialog during tests."""
        self.assertFalse(hasattr(dialogs, "show_date_range_picker_dialog_async"))
        self.assertFalse(hasattr(dialogs, "show_directory_picker_async"))


if __name__ == "__main__":
    unittest.main()
