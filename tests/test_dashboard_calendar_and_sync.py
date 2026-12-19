"""Regression tests for dashboard calendar comparison and day navigation.

Covers:
* Period comparison uses calendar periods anchored on the selected day:
  current period = calendar start → selected day, previous = the whole
  previous calendar period (week Sunday→Saturday, month 1st→last day).
* Days the payload already knows are empty are not fetched from the Server
  (the page used to hang on "Syncing…" for them).
* Live responses merge `days` instead of replacing the map, and a response
  for another date never repaints the current day.
* Local tab labels backfill Server rows that carry no `context`.
"""

from __future__ import annotations

import datetime as dt
import json
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from time_tracker.core.database import Database
from time_tracker.reporting.dashboard_template import DASHBOARD_TEMPLATE
from time_tracker.reporting.visualizer import _attach_local_app_contexts


class TestCalendarPeriodComparison(unittest.TestCase):
    def _run_node(self, script: str) -> dict:
        node = shutil.which("node")
        if not node:
            self.skipTest("node is not installed")
        proc = subprocess.run([node, "-e", script], capture_output=True, text=True, check=True)
        return json.loads(proc.stdout.strip())

    def _comparison_functions(self) -> str:
        start = DASHBOARD_TEMPLATE.index("function parseIsoDateLocal(str)")
        end = DASHBOARD_TEMPLATE.index("function periodTotalsFromDays(startDate, endDate)")
        return DASHBOARD_TEMPLATE[start:end]

    def test_week_runs_sunday_to_anchor_and_previous_week_is_full(self) -> None:
        js = (
            "function pad2(n){return String(n).padStart(2,'0');}\n"
            + self._comparison_functions()
            + """
            function r(anchor) {
              const x = calendarPeriodRange('week', parseIsoDateLocal(anchor));
              return [isoDateLocal(x.curStart), isoDateLocal(x.curEnd),
                      isoDateLocal(x.prevStart), isoDateLocal(x.prevEnd)];
            }
            console.log(JSON.stringify({sun: r('2026-12-13'), sat: r('2026-12-19')}));
            """
        )
        out = self._run_node(js)
        # Sunday: today only, compared with the full previous Sun→Sat week.
        self.assertEqual(out["sun"], ["2026-12-13", "2026-12-13", "2026-12-06", "2026-12-12"])
        # Saturday: the whole Sunday→Saturday week, compared with the one before.
        self.assertEqual(out["sat"], ["2026-12-13", "2026-12-19", "2026-12-06", "2026-12-12"])

    def test_month_runs_first_to_anchor_and_previous_month_is_whole(self) -> None:
        js = (
            "function pad2(n){return String(n).padStart(2,'0');}\n"
            + self._comparison_functions()
            + """
            const x = calendarPeriodRange('month', parseIsoDateLocal('2026-12-03'));
            console.log(JSON.stringify([isoDateLocal(x.curStart), isoDateLocal(x.curEnd),
                                        isoDateLocal(x.prevStart), isoDateLocal(x.prevEnd)]));
            """
        )
        out = self._run_node(js)
        self.assertEqual(out, ["2026-12-01", "2026-12-03", "2026-11-01", "2026-11-30"])

    def test_month_crosses_year_boundary(self) -> None:
        js = (
            "function pad2(n){return String(n).padStart(2,'0');}\n"
            + self._comparison_functions()
            + """
            const x = calendarPeriodRange('month', parseIsoDateLocal('2026-01-05'));
            console.log(JSON.stringify([isoDateLocal(x.curStart), isoDateLocal(x.curEnd),
                                        isoDateLocal(x.prevStart), isoDateLocal(x.prevEnd)]));
            """
        )
        out = self._run_node(js)
        self.assertEqual(out, ["2026-01-01", "2026-01-05", "2025-12-01", "2025-12-31"])


class TestKnownEmptyDays(unittest.TestCase):
    def _run_node(self, script: str) -> dict:
        node = shutil.which("node")
        if not node:
            self.skipTest("node is not installed")
        proc = subprocess.run([node, "-e", script], capture_output=True, text=True, check=True)
        return json.loads(proc.stdout.strip())

    def test_missing_day_inside_known_range_is_empty_without_fetching(self) -> None:
        start = DASHBOARD_TEMPLATE.index("function dayIsKnownEmpty(dateStr)")
        end = DASHBOARD_TEMPLATE.index("function getEmptyDay(dateStr)")
        fn = DASHBOARD_TEMPLATE[start:end]
        js = (
            "const DAYS = {'2026-12-16': {}, '2026-12-19': {}};\n"
            "const ROOT_DATA = {available_dates: ['2026-12-19', '2026-12-16']};\n"
            "function serverToday(){return '2026-12-19';}\n"
            + fn
            + """
            console.log(JSON.stringify({
              known: dayIsKnownEmpty('2026-12-16'),
              gap: dayIsKnownEmpty('2026-12-18'),
              todayEmpty: dayIsKnownEmpty('2026-12-19'),
              future: dayIsKnownEmpty('2026-12-20'),
              older: dayIsKnownEmpty('2026-10-01')
            }));
            """
        )
        out = self._run_node(js)
        self.assertFalse(out["known"])
        self.assertTrue(out["gap"])
        self.assertFalse(out["todayEmpty"])
        self.assertTrue(out["future"])
        self.assertFalse(out["older"])

    def test_live_sync_merges_days_and_guards_the_visible_day(self) -> None:
        self.assertIn("Object.assign({}, DAYS, freshDays)", DASHBOARD_TEMPLATE)
        self.assertIn("requestedDate === ACTIVE_DATE", DASHBOARD_TEMPLATE)
        self.assertIn("!dayIsKnownEmpty(dateStr)", DASHBOARD_TEMPLATE)
        # The old early return left LIVE_LOADING_DATE set forever.
        self.assertNotIn("if (LIVE_FETCH_IN_FLIGHT && !userTriggered) return;", DASHBOARD_TEMPLATE)


class TestLocalAppContextFallback(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Database(Path(self.tmp.name) / "test.db")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _record(self, day: dt.date, offset_sec: int, context: str, app: str = "chrome.exe") -> None:
        base = int(dt.datetime.combine(day, dt.time(10, 0)).timestamp())
        self.db.record_input_event(base + offset_sec, app_name=app, source="input", context=context)

    def test_backfills_only_apps_without_server_contexts(self) -> None:
        day = dt.date(2026, 12, 7)
        for i in range(6):
            self._record(day, i * 5, "Telegram Web")
        for i in range(3):
            self._record(day, 100 + i * 5, "Bussma ERP")
        self._record(day, 200, "Tab on another app", app="notepad.exe")

        day_payload = {
            "date_str": day.isoformat(),
            "app_usage": [
                {"app_name": "chrome.exe", "active_seconds": 499, "percentage": 100.0},
            ],
        }
        payload = {
            "selected_date": day.isoformat(),
            "days": {day.isoformat(): day_payload},
        }
        _attach_local_app_contexts(payload, self.db)

        local = day_payload["app_contexts"]
        self.assertIn("chrome.exe", local)
        self.assertNotIn("notepad.exe", local)
        contexts = [row["context"] for row in local["chrome.exe"]]
        self.assertEqual(contexts[0], "Telegram Web")
        self.assertEqual(set(contexts), {"Telegram Web", "Bussma ERP"})
        # The Server's total is untouched; weights are only local sample counts.
        self.assertEqual(day_payload["app_usage"][0]["active_seconds"], 499)
        self.assertNotIn("context", day_payload["app_usage"][0])
        self.assertIn("chrome.exe", payload["app_contexts"])

    def test_server_contexts_win_when_present(self) -> None:
        day = dt.date(2026, 12, 8)
        self._record(day, 0, "Local label")
        day_payload = {
            "date_str": day.isoformat(),
            "app_usage": [
                {"app_name": "chrome.exe", "context": "Server label", "active_seconds": 120},
            ],
        }
        payload = {"selected_date": day.isoformat(), "days": {day.isoformat(): day_payload}}
        _attach_local_app_contexts(payload, self.db)
        self.assertNotIn("app_contexts", day_payload)
        self.assertNotIn("app_contexts", payload)


if __name__ == "__main__":
    unittest.main()
