"""Tests for the live overlay of the still-open meeting on the dashboard."""

from __future__ import annotations

import json
import tempfile
import time
import unittest
import urllib.request
from datetime import date, datetime, time as dtime
from pathlib import Path

from time_tracker.core.config import Config
from time_tracker.core.database import Database
from time_tracker.reporting.visualizer import (
    DashboardServer,
    _overlay_meeting_blocks,
    _overlay_open_meeting_on_payload,
)


def _ts(d: date, hour: int, minute: int = 0) -> int:
    return int(datetime.combine(d, dtime(hour, minute)).timestamp())


class TestOverlayMeetingBlocks(unittest.TestCase):
    def test_trims_overlapping_work_block_and_adds_meeting(self) -> None:
        day = date(2026, 12, 15)
        work = {
            "type": "worked",
            "start_ts": _ts(day, 13, 50),
            "end_ts": _ts(day, 14, 10),
            "duration_sec": 1200,
        }
        blocks = _overlay_meeting_blocks(
            [work],
            start_ts=_ts(day, 13, 58),
            end_ts=_ts(day, 14, 15),
            note="اجتماع · Google Meet على chrome.exe",
            context="Google Meet",
        )
        self.assertEqual([b["type"] for b in blocks], ["worked", "meeting"])
        self.assertEqual(blocks[0]["start_ts"], _ts(day, 13, 50))
        self.assertEqual(blocks[0]["end_ts"], _ts(day, 13, 58))
        self.assertEqual(blocks[0]["duration_sec"], 8 * 60)
        self.assertEqual(blocks[1]["start_ts"], _ts(day, 13, 58))
        self.assertEqual(blocks[1]["end_ts"], _ts(day, 14, 15))
        self.assertEqual(blocks[1]["duration_sec"], 17 * 60)
        self.assertEqual(blocks[1]["context"], "Google Meet")
        self.assertTrue(blocks[1]["in_progress"])

    def test_block_fully_inside_meeting_is_dropped(self) -> None:
        day = date(2026, 12, 15)
        inner = {
            "type": "worked",
            "start_ts": _ts(day, 14, 0),
            "end_ts": _ts(day, 14, 5),
            "duration_sec": 300,
        }
        blocks = _overlay_meeting_blocks(
            [inner],
            start_ts=_ts(day, 13, 58),
            end_ts=_ts(day, 14, 15),
        )
        self.assertEqual([b["type"] for b in blocks], ["meeting"])

    def test_existing_server_meeting_is_not_duplicated(self) -> None:
        day = date(2026, 12, 15)
        existing = {
            "type": "meeting",
            "start_ts": _ts(day, 13, 40),
            "end_ts": _ts(day, 13, 50),
            "duration_sec": 600,
        }
        blocks = [existing]
        merged = _overlay_meeting_blocks(
            blocks,
            start_ts=_ts(day, 13, 45),
            end_ts=_ts(day, 13, 55),
        )
        self.assertIs(merged, blocks)

    def test_overlay_only_applies_to_the_matching_day(self) -> None:
        class _Db:
            def get_open_session(self, session_type: str):
                return {
                    "id": 1,
                    "start_ts": _ts(date(2026, 12, 14), 10, 0),
                    "note": "اجتماع · Google Meet على chrome.exe",
                    "reason": "auto_detected",
                }

        today = date(2026, 12, 15)
        payload = {
            "selected_date": today.isoformat(),
            "date_str": today.isoformat(),
            "days": {today.isoformat(): {"date_str": today.isoformat(), "status_blocks": []}},
        }
        _overlay_open_meeting_on_payload(payload, today, _Db(), now_ts=_ts(today, 12, 0))
        self.assertEqual(payload["days"][today.isoformat()]["status_blocks"], [])


class TestDashboardRoutesLiveMeeting(unittest.TestCase):
    @staticmethod
    def _payload_for(d: date, start_ts: int, end_ts: int) -> dict:
        d_str = d.isoformat()
        return {
            "selected_date": d_str,
            "available_dates": [d_str],
            "days": {
                d_str: {
                    "date_str": d_str,
                    "date_display": d_str,
                    "day_name": "Tue",
                    "has_activity": True,
                    "worked_hours": 1.0,
                    "worked_formatted": "1h 00m",
                    "overtime_hours": 0.0,
                    "overtime_formatted": "0h 00m",
                    "meeting_hours": 0.0,
                    "meeting_formatted": "0h 00m",
                    "break_hours": 0.0,
                    "break_formatted": "0h 00m",
                    "app_usage": [],
                    "hourly": [],
                    "status_blocks": [
                        {
                            "type": "worked",
                            "label": "Worked",
                            "start_ts": start_ts - 300,
                            "end_ts": end_ts,
                            "duration_sec": (end_ts - start_ts) + 300,
                        }
                    ],
                    "app_blocks": [],
                    "history_14": [],
                    "sessions": [],
                    "activity_log": [],
                    "projects": [],
                    "timeline_window": {
                        "start_ts": start_ts - 300,
                        "end_ts": end_ts,
                        "start_label": "09:00",
                        "end_label": "10:00",
                    },
                }
            },
            "comparison": {},
            "time_zone_id": "Africa/Cairo",
        }

    def _server_with_open_meeting(self, tmp: str):
        today = date.today()
        now = int(time.time())
        start = now - 600
        db = Database(Path(tmp) / "srv.db")
        db.start_session(
            "meeting",
            "auto",
            start,
            note="اجتماع · Google Meet على chrome.exe",
            reason="auto_detected",
        )
        payload = self._payload_for(today, start, now)

        class FakeApi:
            def get_client_dashboard(self, target_date=None, time_zone_id=None):
                return payload

            def get_tracker_employee_dashboard(self, from_date, to_date):
                return type("Dash", (), {"payload": {
                    "employeeId": "employee-1",
                    "from": from_date.isoformat(),
                    "to": to_date.isoformat(),
                    "kpis": {},
                    "days": [],
                    "projects": [],
                    "apps": [],
                }})()

            def get_tracker_timeline(self, work_date):
                return type("Timeline", (), {
                    "payload": {"employeeId": "employee-1", "date": work_date.isoformat()},
                    "is_final": False,
                    "final_at_utc": None,
                    "result_version": 1,
                    "segments": (),
                    "meetings": (),
                })()

        srv = DashboardServer(db, Config(), port=0, api_client=FakeApi())
        return srv, today, start, now

    def test_api_data_paints_the_open_meeting(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            srv, today, start, now = self._server_with_open_meeting(tmp)
            try:
                req = urllib.request.Request(
                    f"http://127.0.0.1:{srv.port}/api/data?date={today.isoformat()}&refresh=1",
                    headers={"Authorization": f"Bearer {srv.token}"},
                )
                with urllib.request.urlopen(req, timeout=5) as resp:
                    body = json.loads(resp.read().decode("utf-8"))
                day = body["data"]["days"][today.isoformat()]
                meetings = [b for b in day["status_blocks"] if b["type"] == "meeting"]
                self.assertEqual(len(meetings), 1)
                self.assertEqual(meetings[0]["start_ts"], start)
                self.assertGreaterEqual(meetings[0]["end_ts"], now)
                self.assertEqual(meetings[0]["context"], "Google Meet")
                # The worked block must stop where the meeting starts.
                works = [b for b in day["status_blocks"] if b["type"] == "worked"]
                self.assertTrue(all(w["end_ts"] <= start for w in works))
            finally:
                srv.shutdown()

    def test_official_route_paints_the_open_meeting(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            srv, today, start, now = self._server_with_open_meeting(tmp)
            try:
                req = urllib.request.Request(
                    f"http://127.0.0.1:{srv.port}/api/official?date={today.isoformat()}",
                    headers={"Authorization": f"Bearer {srv.token}"},
                )
                with urllib.request.urlopen(req, timeout=5) as resp:
                    body = json.loads(resp.read().decode("utf-8"))
                meetings = [b for b in body["status_blocks"] if b["type"] == "meeting"]
                self.assertEqual(len(meetings), 1)
                self.assertEqual(meetings[0]["start_ts"], start)
                self.assertGreaterEqual(meetings[0]["end_ts"], now)
            finally:
                srv.shutdown()


if __name__ == "__main__":
    unittest.main()
