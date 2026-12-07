"""Regression tests for the foreground-window title read and the tray label.

The freeze this guards against: the tracker command bus asked the foreground
window for its text with ``GetWindowTextW``. When that window was one of our own
(Tk) windows, the send waited for a UI thread that was itself waiting for the
bus — the whole application stopped responding ("Python is not responding"),
because the tray rebuilt its menu on that UI thread and called the bus for the
"current app" label.
"""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from time_tracker.core import tracker as tracker_module
from time_tracker.core.config import Config
from time_tracker.core.database import Database
from time_tracker.core.tracker import (
    ActivityTracker,
    get_active_window_title,
    is_own_process_window,
)


class TestOwnProcessWindowGuard(unittest.TestCase):
    def test_window_of_this_process_is_never_messaged(self) -> None:
        """A window owned by our PID must not receive WM_GETTEXT at all."""
        fake_user32 = mock.MagicMock()

        def _own_pid(_hwnd, pid_ref) -> int:
            pid_ref._obj.value = os.getpid()
            return 1

        fake_user32.GetWindowThreadProcessId.side_effect = _own_pid

        with mock.patch.object(tracker_module, "_user32", fake_user32):
            self.assertTrue(is_own_process_window(4242))
            self.assertEqual(get_active_window_title(4242), "")

        fake_user32.SendMessageTimeoutW.assert_not_called()

    def test_foreign_window_is_read_with_a_timeout(self) -> None:
        """Other processes are read with SendMessageTimeoutW, never GetWindowTextW."""
        fake_user32 = mock.MagicMock()

        def _foreign_pid(_hwnd, pid_ref) -> int:
            pid_ref._obj.value = os.getpid() + 1
            return 1

        def _fill_text(_hwnd, _msg, _wparam, lparam, _flags, timeout_ms, _result) -> int:
            self.assertEqual(timeout_ms, tracker_module.WINDOW_TITLE_TIMEOUT_MS)
            # lParam carries the caller's buffer: write the title into it.
            import ctypes

            buf = ctypes.cast(ctypes.c_void_p(lparam), ctypes.POINTER(ctypes.c_wchar * 64))
            buf.contents.value = "Bussma Portal - Microsoft Edge"
            return 1

        fake_user32.GetWindowThreadProcessId.side_effect = _foreign_pid
        fake_user32.SendMessageTimeoutW.side_effect = _fill_text

        with mock.patch.object(tracker_module, "_user32", fake_user32):
            title = get_active_window_title(4242)

        self.assertEqual(title, "Bussma Portal - Microsoft Edge")
        self.assertTrue(fake_user32.SendMessageTimeoutW.called)


class TestCachedAppLabel(unittest.TestCase):
    """The tray menu is built on the Tk UI thread: it must not touch the bus."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Database(Path(self.tmp.name) / "test.db")
        self.config = Config()

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _tracker(self, **kwargs) -> ActivityTracker:
        return ActivityTracker(db=self.db, config=self.config, **kwargs)

    def test_cached_label_reads_the_last_snapshot_without_the_bus(self) -> None:
        tracker = self._tracker()
        tracker._last_app_name = "chrome.exe"
        tracker._last_window_title = "YouTube - Google Chrome"

        with mock.patch.object(
            tracker, "get_current_active_window_info", side_effect=AssertionError("bus call")
        ):
            label = tracker.cached_app_label

        self.assertTrue(label.startswith("chrome.exe"), label)

    def test_cached_label_is_empty_context_when_switched_off(self) -> None:
        self.config.enable_window_context = False
        tracker = self._tracker()
        tracker._last_app_name = "chrome.exe"
        tracker._last_window_title = "YouTube - Google Chrome"

        self.assertEqual(tracker.cached_app_label, "chrome.exe")

    def test_cached_label_says_disabled_without_app_tracking(self) -> None:
        self.config.enable_app_tracking = False
        tracker = self._tracker()
        tracker._last_app_name = "chrome.exe"

        self.assertEqual(tracker.cached_app_label, "Disabled")


if __name__ == "__main__":
    unittest.main()
