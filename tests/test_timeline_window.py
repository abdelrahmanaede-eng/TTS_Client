"""Tests for the activity-based timeline with no local work calendar."""

from __future__ import annotations

import tempfile
import unittest
import json
import urllib.error
import urllib.request
from datetime import date, datetime, time
from pathlib import Path

from time_tracker.core.config import Config
from time_tracker.core.database import Database
from time_tracker.reporting.visualizer import (
    DashboardServer,
    _get_app_timeline_blocks,
    _get_status_timeline_blocks,
    _timeline_window,
    build_dashboard_data,
    generate_dashboard_html,
)

WORK_DAY = date(2026, 11, 9)  # Monday


def _ts(d: date, hour: int, minute: int = 0) -> int:
    return int(datetime.combine(d, time(hour, minute)).timestamp())


class TestTimelineWindow(unittest.TestCase):
    def test_empty_day_uses_full_calendar_day(self) -> None:
        cfg = Config()
        start, end = _timeline_window(WORK_DAY, [], [], [], cfg)
        self.assertEqual(datetime.fromtimestamp(start).strftime("%H:%M"), "00:00")
        self.assertEqual(datetime.fromtimestamp(end).strftime("%H:%M"), "00:00")

    def test_window_centers_on_observed_activity(self) -> None:
        cfg = Config()
        events = [_ts(WORK_DAY, 20)]
        start, end = _timeline_window(WORK_DAY, events, [], [], cfg)
        self.assertEqual(datetime.fromtimestamp(start).strftime("%H:%M"), "19:30")
        self.assertEqual(datetime.fromtimestamp(end).strftime("%H:%M"), "20:30")

    def test_blocks_use_observed_activity_window_not_24h(self) -> None:
        cfg = Config()
        events = [_ts(WORK_DAY, 10), _ts(WORK_DAY, 11)]
        window = _timeline_window(WORK_DAY, events, [], [], cfg)
        status = _get_status_timeline_blocks(WORK_DAY, events, [], cfg, window=window)
        self.assertTrue(status)
        worked = [b for b in status if b["type"] == "worked"]
        self.assertTrue(worked)

        # Same data on the old fixed 24h ruler, for a direct comparison.
        from time_tracker.reporting.visualizer import get_day_boundaries

        day_start, day_end = get_day_boundaries(WORK_DAY)
        old = _get_status_timeline_blocks(WORK_DAY, events, [], cfg, window=(day_start, day_end))
        old_worked = [b for b in old if b["type"] == "worked"]
        self.assertTrue(old_worked)
        self.assertGreater(
            worked[0]["width_pct"], old_worked[0]["width_pct"] * 2,
            "the activity-window view should make the same block at least twice as wide",
        )
        self.assertLessEqual(worked[0]["start_pct"] + worked[0]["width_pct"], 100.0)

        apps = [(t, "chrome.exe") for t in events]
        app_blocks = _get_app_timeline_blocks(apps, window[0], window[1], 180, window=window)
        self.assertTrue(app_blocks)
        self.assertGreater(app_blocks[0]["width_pct"], 0)

    def test_html_exposes_window_and_dynamic_ruler(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = Database(Path(tmp) / "t.db")
            db.record_input_event(_ts(WORK_DAY, 10), app_name="chrome.exe")
            data = build_dashboard_data(db, Config(), WORK_DAY)
            win = data.get("timeline_window") or {}
            self.assertEqual(win.get("start_label"), "09:30")
            self.assertEqual(win.get("end_label"), "10:30")

            html = generate_dashboard_html(data)
            self.assertIn("Interactive Activity Timeline", html)
            self.assertIn("timeline_window", html)
            self.assertIn("CURRENT_DATA.timeline_window", html)
            self.assertNotIn("Interactive 24-Hour Timeline Stream", html)
            # CSP script-src-attr 'none': no inline HTML event handlers.
            self.assertNotIn("onclick=", html)
            self.assertNotIn("onchange=", html)
            self.assertIn("bindInlineHandlers()", html)
            self.assertIn("tt_dash_token", html)
            self.assertIn("sessionStorage.getItem", html)
            self.assertNotIn("window.location.reload()", html)


class TestOfficialDashboardRoute(unittest.TestCase):
    def test_official_route_returns_server_dashboard_and_finality(self) -> None:
        class FakeApi:
            def get_tracker_employee_dashboard(self, from_date: date, to_date: date):
                return type("Dashboard", (), {"payload": {
                    "employeeId": "employee-1",
                    "from": from_date.isoformat(),
                    "to": to_date.isoformat(),
                    "kpis": {"activeMinutes": 420, "idleMinutes": 30, "shiftMinutes": 480},
                    "days": [{"date": from_date.isoformat(), "activeMinutes": 420, "idleMinutes": 30}],
                    "projects": [],
                    "apps": [],
                }})()

            def get_tracker_timeline(self, work_date: date):
                return type("Timeline", (), {
                    "payload": {"employeeId": "employee-1", "date": work_date.isoformat()},
                    "is_final": True,
                    "final_at_utc": "2026-11-10T08:00:00Z",
                    "result_version": 7,
                })()

        with tempfile.TemporaryDirectory() as tmp:
            srv = DashboardServer(
                Database(Path(tmp) / "srv.db"),
                Config(),
                port=0,
                api_client=FakeApi(),
            )
            try:
                req = urllib.request.Request(
                    f"http://127.0.0.1:{srv.port}/api/official?date=2026-11-09",
                    headers={"Authorization": f"Bearer {srv.token}"},
                )
                with urllib.request.urlopen(req, timeout=5) as resp:
                    body = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(body["success"])
                self.assertEqual(body["source"], "tts-server")
                self.assertEqual(body["dashboard"]["kpis"]["activeMinutes"], 420)
                self.assertTrue(body["isFinal"])
                self.assertEqual(body["resultVersion"], 7)
            finally:
                srv.shutdown()

    def test_official_route_returns_result_version_changes_on_refresh(self) -> None:
        class VersionedApi:
            def __init__(self) -> None:
                self.version = 7

            def get_tracker_employee_dashboard(self, from_date: date, to_date: date):
                return type("Dashboard", (), {"payload": {
                    "employeeId": "employee-1",
                    "from": from_date.isoformat(),
                    "to": to_date.isoformat(),
                    "kpis": {},
                    "days": [],
                    "projects": [],
                    "apps": [],
                }})()

            def get_tracker_timeline(self, work_date: date):
                return type("Timeline", (), {
                    "payload": {"employeeId": "employee-1", "date": work_date.isoformat()},
                    "is_final": True,
                    "final_at_utc": "2026-11-10T08:00:00Z",
                    "result_version": self.version,
                })()

        with tempfile.TemporaryDirectory() as tmp:
            api = VersionedApi()
            srv = DashboardServer(Database(Path(tmp) / "srv.db"), Config(), port=0, api_client=api)
            try:
                def fetch() -> dict:
                    req = urllib.request.Request(
                        f"http://127.0.0.1:{srv.port}/api/official?date=2026-11-09",
                        headers={"Authorization": f"Bearer {srv.token}"},
                    )
                    with urllib.request.urlopen(req, timeout=5) as resp:
                        return json.loads(resp.read().decode("utf-8"))

                first = fetch()
                api.version = 8
                second = fetch()
                self.assertEqual(first["resultVersion"], 7)
                self.assertEqual(second["resultVersion"], 8)
            finally:
                srv.shutdown()

    def test_official_route_reports_reauthentication_required(self) -> None:
        from time_tracker.system.tts_api import TrackerReauthenticationRequired

        class ReauthApi:
            def get_tracker_employee_dashboard(self, from_date: date, to_date: date):
                raise TrackerReauthenticationRequired(401, "tracker.relogin_required", "Sign in again.")

        with tempfile.TemporaryDirectory() as tmp:
            srv = DashboardServer(
                Database(Path(tmp) / "srv.db"),
                Config(),
                port=0,
                api_client=ReauthApi(),
            )
            try:
                req = urllib.request.Request(
                    f"http://127.0.0.1:{srv.port}/api/official?date=2026-11-09",
                    headers={"Authorization": f"Bearer {srv.token}"},
                )
                with urllib.request.urlopen(req, timeout=5) as resp:
                    resp.read()
                self.fail("Expected reauthentication required.")
            except urllib.error.HTTPError as exc:
                self.assertEqual(exc.code, 401)
                body = json.loads(exc.read().decode("utf-8"))
                self.assertEqual(body["error"], "reauthentication_required")
            finally:
                srv.shutdown()

    def test_official_route_maps_server_unavailable_without_local_fallback(self) -> None:
        from time_tracker.system.tts_api import TrackerApiError

        class OfflineApi:
            def get_tracker_employee_dashboard(self, from_date: date, to_date: date):
                raise TrackerApiError(None, "network_error", "offline")

        with tempfile.TemporaryDirectory() as tmp:
            db = Database(Path(tmp) / "srv.db")
            db.record_input_event(_ts(WORK_DAY, 10), app_name="local.exe")
            srv = DashboardServer(db, Config(), port=0, api_client=OfflineApi())
            try:
                req = urllib.request.Request(
                    f"http://127.0.0.1:{srv.port}/api/official?date=2026-11-09",
                    headers={"Authorization": f"Bearer {srv.token}"},
                )
                with urllib.request.urlopen(req, timeout=5) as resp:
                    resp.read()
                self.fail("Expected offline server state.")
            except urllib.error.HTTPError as exc:
                self.assertEqual(exc.code, 503)
                body = json.loads(exc.read().decode("utf-8"))
                self.assertFalse(body["success"])
                self.assertEqual(body["error"], "network_error")
            finally:
                srv.shutdown()

    def test_official_route_never_returns_local_fallback_data(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = Database(Path(tmp) / "srv.db")
            db.record_input_event(_ts(WORK_DAY, 10), app_name="local.exe")
            srv = DashboardServer(db, Config(), port=0, api_client=None)
            try:
                req = urllib.request.Request(
                    f"http://127.0.0.1:{srv.port}/api/official?date=2026-11-09",
                    headers={"Authorization": f"Bearer {srv.token}"},
                )
                with urllib.request.urlopen(req, timeout=5) as resp:
                    resp.read()
                self.fail("Expected official dashboard to be unavailable.")
            except urllib.error.HTTPError as exc:
                self.assertEqual(exc.code, 503)
                body = json.loads(exc.read().decode("utf-8"))
                self.assertFalse(body["success"])
                self.assertEqual(body["error"], "official_dashboard_unavailable")
            finally:
                srv.shutdown()


class TestDashboardReloadAuth(unittest.TestCase):
    def test_cookie_authenticates_page_reload(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = Database(Path(tmp) / "srv.db")
            db.record_input_event(_ts(WORK_DAY, 10), app_name="chrome.exe")
            srv = DashboardServer(db, Config(), port=0)
            try:
                base = f"http://127.0.0.1:{srv.port}/"
                # First load with token in the query (what get_url() returns).
                with urllib.request.urlopen(f"{base}?token={srv.token}", timeout=5) as resp:
                    self.assertIn("BUSSMA_TTS", resp.read().decode("utf-8"))

                # Reload after replaceState: no query token, but the Strict
                # cookie set by the page keeps the navigation authenticated.
                req = urllib.request.Request(
                    base, headers={"Cookie": f"tt_dash_token={srv.token}"}
                )
                with urllib.request.urlopen(req, timeout=5) as resp:
                    self.assertIn("BUSSMA_TTS", resp.read().decode("utf-8"))

                # No token at all is still rejected.
                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    urllib.request.urlopen(base, timeout=5)
                self.assertEqual(ctx.exception.code, 401)
            finally:
                srv.shutdown()


if __name__ == "__main__":
    unittest.main()
