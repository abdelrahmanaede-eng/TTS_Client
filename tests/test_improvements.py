"""Unit tests for selected system improvements:
1. Window Polling Optimization (HWND caching)
2. Interactive Dashboard Local Server & Live JSON Sync
3. Official PDF Timesheet Export with Bussma Seal
4. Tkinter Exception Handling & Win32 MessageBoxW Fallback
"""

from __future__ import annotations

import json
import logging
import tempfile
import time
import unittest
import urllib.request
from datetime import date, datetime, timedelta
from pathlib import Path
from unittest import mock

import time_tracker.ui.dialogs as dialogs
from time_tracker.core.config import Config
from time_tracker.core.database import Database
from time_tracker.core.tracker import (
    ActivityTracker,
    get_active_application_name,
    reset_active_app_cache,
)
from time_tracker.reporting.visualizer import (
    DashboardServer,
    build_dashboard_data,
    generate_dashboard_html,
    get_or_start_dashboard_server,
    stop_dashboard_server,
)


class TestProposal1WindowPollingOptimization(unittest.TestCase):
    """Proposal 1: Optimize Window Polling by caching active HWND."""

    def setUp(self) -> None:
        reset_active_app_cache()
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Database(Path(self.tmp.name) / "test.db")
        self.config = Config()

    def tearDown(self) -> None:
        reset_active_app_cache()
        self.tmp.cleanup()

    def test_activity_tracker_hwnd_caching(self) -> None:
        """Same HWND: the app name stays cached, the window title is re-read.

        Audit F2: the title used to be cached by HWND too, so a browser tab
        switch (same window, new title) reported the first tab's title for as
        long as that window stayed in front.
        """
        mock_get_app = mock.MagicMock(return_value="Code.exe")
        mock_get_hwnd = mock.MagicMock(return_value=12345)
        mock_get_title = mock.MagicMock(return_value="Project - Visual Studio Code")

        tracker = ActivityTracker(
            db=self.db,
            config=self.config,
            get_active_app_fn=mock_get_app,
            get_foreground_hwnd_fn=mock_get_hwnd,
            get_window_title_fn=mock_get_title,
        )

        # First call: queries app and title
        app1, title1 = tracker.get_current_active_window_info()
        self.assertEqual(app1, "Code.exe")
        self.assertEqual(title1, "Project - Visual Studio Code")
        self.assertEqual(mock_get_app.call_count, 1)
        self.assertEqual(mock_get_title.call_count, 1)

        # Second call with the same HWND (12345) and the same title: the app
        # name is NOT re-queried, the title is read again.
        app2, title2 = tracker.get_current_active_window_info()
        self.assertEqual(app2, "Code.exe")
        self.assertEqual(title2, "Project - Visual Studio Code")
        self.assertEqual(mock_get_app.call_count, 1, "Expected cached app name, not a second query")
        self.assertEqual(mock_get_title.call_count, 2, "Expected the title to be re-read")

        # A tab switch in the same window: same HWND, new title -> detected at
        # once while the app name lookup stays cached.
        mock_get_title.return_value = "Inbox (3) - Gmail - Google Chrome"
        app_tab, title_tab = tracker.get_current_active_window_info()
        self.assertEqual(app_tab, "Code.exe")
        self.assertEqual(title_tab, "Inbox (3) - Gmail - Google Chrome")
        self.assertEqual(mock_get_app.call_count, 1)
        self.assertEqual(mock_get_title.call_count, 3)

        # Third call: HWND changes to 99999 -> must query new app name
        mock_get_hwnd.return_value = 99999
        mock_get_app.return_value = "msedge.exe"
        mock_get_title.return_value = "Bussma Portal - Microsoft Edge"

        app3, title3 = tracker.get_current_active_window_info()
        self.assertEqual(app3, "msedge.exe")
        self.assertEqual(title3, "Bussma Portal - Microsoft Edge")
        self.assertEqual(mock_get_app.call_count, 2)
        self.assertEqual(mock_get_title.call_count, 4)

    def test_tracker_reset_window_cache(self) -> None:
        """reset_window_cache clears HWND cache so next call queries anew."""
        mock_get_app = mock.MagicMock(return_value="slack.exe")
        mock_get_hwnd = mock.MagicMock(return_value=555)

        tracker = ActivityTracker(
            db=self.db,
            config=self.config,
            get_active_app_fn=mock_get_app,
            get_foreground_hwnd_fn=mock_get_hwnd,
        )

        tracker.get_current_active_window_info()
        self.assertEqual(mock_get_app.call_count, 1)

        tracker.reset_window_cache()
        self.assertIsNone(tracker._last_hwnd)
        self.assertEqual(tracker._last_app_name, "Unknown")

        tracker.get_current_active_window_info()
        self.assertEqual(mock_get_app.call_count, 2)


class TestProposal2DashboardServerAndApi(unittest.TestCase):
    """Proposal 2: Dashboard Local Server & Live Asynchronous JSON Sync."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Database(Path(self.tmp.name) / "test.db")
        self.config = Config()

    def tearDown(self) -> None:
        stop_dashboard_server()
        self.tmp.cleanup()

    def test_dashboard_server_lifecycle_and_endpoints(self) -> None:
        """DashboardServer binds to 127.0.0.1 on an ephemeral port with token auth."""
        class FakeApi:
            def get_client_dashboard(self, target_date=None, time_zone_id=None):
                d_str = (target_date or date.today()).isoformat()
                return {
                    "selected_date": d_str,
                    "available_dates": [d_str],
                    "days": {
                        d_str: {
                            "date_str": d_str,
                            "worked_hours": 2.0,
                            "worked_formatted": "2h 00m",
                            "history_14": [{"date": d_str, "day_name": "Mon", "worked_hours": 2.0, "overtime_hours": 0.0}],
                        }
                    },
                    "comparison": {},
                    "time_zone_id": "UTC",
                }

        server = get_or_start_dashboard_server(self.db, self.config, api_client=FakeApi())
        self.assertGreater(server.port, 0)
        self.assertTrue(len(server.token) >= 16)

        url = server.get_url()
        self.assertIn(f"http://127.0.0.1:{server.port}/?token={server.token}", url)

        # 1. Ping endpoint with valid token
        req_ping = urllib.request.urlopen(f"http://127.0.0.1:{server.port}/api/ping?token={server.token}")
        self.assertEqual(req_ping.status, 200)
        ping_data = json.loads(req_ping.read().decode("utf-8"))
        self.assertEqual(ping_data.get("status"), "ok")

        # 2. Data endpoint with valid token and mocked Server API
        req_data = urllib.request.urlopen(f"http://127.0.0.1:{server.port}/api/data?token={server.token}")
        self.assertEqual(req_data.status, 200)
        body = json.loads(req_data.read().decode("utf-8"))
        self.assertTrue(body.get("success"))
        self.assertIn("data", body)
        self.assertIn("history_14", body["data"])
        self.assertEqual(body["data"]["source"], "tts-server")

        # 3. Request without token must be rejected with 401 Unauthorized
        try:
            urllib.request.urlopen(f"http://127.0.0.1:{server.port}/api/data")
            self.fail("Expected HTTPError 401")
        except urllib.error.HTTPError as err:
            self.assertEqual(err.code, 401)

    def test_dashboard_html_contains_server_info_and_live_script(self) -> None:
        """generate_dashboard_html embeds server port, token, and fetchLiveDashboardData."""
        data = build_dashboard_data(self.db, self.config)
        html = generate_dashboard_html(data, server_port=8999, server_token="test_secret_tok_123")

        self.assertIn("const SERVER_PORT = 8999;", html)
        self.assertIn('const SERVER_TOKEN = "test_secret_tok_123";', html)
        self.assertIn("fetchLiveDashboardData", html)
        self.assertIn("live-refresh-btn", html)
        self.assertIn("live-status-badge", html)


class TestProposal5TkinterFallbacksAndLogging(unittest.TestCase):
    """Proposal 5: Fallback when Tkinter / Tcl is missing or fails."""

    def setUp(self) -> None:
        dialogs._is_dialog_active = False

    def tearDown(self) -> None:
        dialogs._is_dialog_active = False

    def test_win32_message_box_fallback(self) -> None:
        """win32_message_box returns an integer and logs without raising exceptions."""
        with mock.patch("ctypes.windll.user32.MessageBoxW", return_value=1) as mb_mock:
            res = dialogs.win32_message_box("Test Title", "Test Text")
            self.assertEqual(res, 1)
            self.assertEqual(mb_mock.call_count, 1)

    def test_show_overtime_prompt_fallback_when_tk_unavailable(self) -> None:
        """When _tk_available is False, show_overtime_prompt_async invokes Win32 fallback."""
        with mock.patch.object(dialogs, "_tk_available", False):
            with mock.patch(
                "time_tracker.ui.dialogs.win32_message_box", return_value=dialogs.IDYES
            ) as win_box:
                response_received: list[tuple[bool, str]] = []

                def callback(accepted: bool, reason: str) -> None:
                    response_received.append((accepted, reason))

                dialogs.show_overtime_prompt_async("Outside hours", callback)
                time.sleep(0.1)

                self.assertEqual(win_box.call_count, 1)
                self.assertEqual(len(response_received), 1)
                self.assertTrue(response_received[0][0])


if __name__ == "__main__":
    unittest.main()
