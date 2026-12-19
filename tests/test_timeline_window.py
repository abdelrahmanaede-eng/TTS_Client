"""Tests for the Server-driven timeline HTML rendering and /api/official route."""

from __future__ import annotations

import tempfile
import threading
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
    _build_blocks_from_timeline,
    _timeline_window_from_segments,
    build_dashboard_data,
    generate_dashboard_html,
)
from time_tracker.system.tts_api import TimelineMeeting, TimelineSegment

WORK_DAY = date(2026, 11, 9)  # Monday


def _ts(d: date, hour: int, minute: int = 0) -> int:
    return int(datetime.combine(d, time(hour, minute)).timestamp())


class TestTimelineWindow(unittest.TestCase):
    def test_html_exposes_server_window_and_dynamic_ruler(self) -> None:
        class FakeApi:
            def get_client_dashboard(self, target_date=None, time_zone_id=None):
                d_str = (target_date or WORK_DAY).isoformat()
                return {
                    "selected_date": d_str,
                    "available_dates": [d_str],
                    "days": {
                        d_str: {
                            "date_str": d_str,
                            "date_display": "Monday, November 09, 2026",
                            "day_name": "Mon",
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
                            "status_blocks": [],
                            "app_blocks": [],
                            "history_14": [],
                            "sessions": [],
                            "activity_log": [],
                            "projects": [],
                            "timeline_window": {
                                "start_ts": 1762680600,
                                "end_ts": 1762684200,
                                "start_label": "09:30",
                                "end_label": "10:30",
                            },
                        }
                    },
                    "comparison": {},
                    "time_zone_id": "Africa/Cairo",
                }

        data = build_dashboard_data(None, Config(), WORK_DAY, api_client=FakeApi())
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


class TestPr212AttendanceMeetings(unittest.TestCase):
    def _meeting(self, start_hour: int, end_minute: int) -> TimelineMeeting:
        started = _ts(WORK_DAY, start_hour)
        ended = _ts(WORK_DAY, start_hour, end_minute)
        return TimelineMeeting(
            attendance_id="91",
            project_id="25",
            started_at_utc="2026-12-13T09:00:00.000Z",
            ended_at_utc="2026-12-13T09:30:00.000Z",
            started_ts=started,
            ended_ts=ended,
            raw={"attendanceId": 91},
        )

    def test_a_meeting_only_day_gets_a_ruler_and_a_meeting_block(self) -> None:
        meeting = self._meeting(9, 30)

        window = _timeline_window_from_segments((), WORK_DAY, (meeting,))
        blocks, apps = _build_blocks_from_timeline((), window, (meeting,))

        self.assertEqual(window["start_ts"], meeting.started_ts)
        self.assertEqual(window["end_ts"], meeting.ended_ts)
        self.assertEqual(len(blocks), 1)
        self.assertEqual(blocks[0]["type"], "meeting")
        self.assertEqual(blocks[0]["duration_sec"], 1800)
        self.assertEqual(blocks[0]["source"], "attendance")
        self.assertEqual(apps, [])

    def test_meeting_time_already_painted_by_a_segment_is_not_counted_twice(self) -> None:
        meeting = self._meeting(9, 30)
        segment = TimelineSegment(
            segment_type="meeting",
            started_at_utc="2026-12-13T09:00:00.000Z",
            ended_at_utc="2026-12-13T09:20:00.000Z",
            started_ts=meeting.started_ts,
            ended_ts=meeting.started_ts + 1200,
            application=None,
            note=None,
            raw={},
            context=None,
        )
        window = _timeline_window_from_segments((segment,), WORK_DAY, (meeting,))
        blocks, _apps = _build_blocks_from_timeline((segment,), window, (meeting,))

        self.assertEqual(len(blocks), 2)
        self.assertEqual(sum(b["duration_sec"] for b in blocks if b["type"] == "meeting"), 1800)
        remainder = [b for b in blocks if b.get("source") == "attendance"]
        self.assertEqual(len(remainder), 1)
        self.assertEqual(remainder[0]["start_ts"], meeting.started_ts + 1200)
        self.assertEqual(remainder[0]["end_ts"], meeting.ended_ts)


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
                    # The official route builds timeline blocks from segments.
                    "segments": (),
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
                    "segments": (),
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


class TestDashboardConcurrency(unittest.TestCase):
    """A slow Server call must not make the rest of the dashboard look dead."""

    def test_ping_answers_while_a_slow_official_call_is_in_flight(self) -> None:
        entered = threading.Event()
        release = threading.Event()

        class SlowApi:
            def get_tracker_employee_dashboard(self, from_date: date, to_date: date):
                if not entered.is_set():
                    entered.set()
                    # Block the handler thread until the test says otherwise.
                    release.wait(timeout=10)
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
                    "is_final": False,
                    "final_at_utc": None,
                    "result_version": 1,
                    "segments": (),
                })()

        with tempfile.TemporaryDirectory() as tmp:
            srv = DashboardServer(Database(Path(tmp) / "srv.db"), Config(), port=0, api_client=SlowApi())
            try:
                slow_result: dict[str, object] = {}

                def call_official() -> None:
                    req = urllib.request.Request(
                        f"http://127.0.0.1:{srv.port}/api/official?date=2026-11-09",
                        headers={"Authorization": f"Bearer {srv.token}"},
                    )
                    try:
                        with urllib.request.urlopen(req, timeout=10) as resp:
                            slow_result["status"] = resp.status
                    except Exception as exc:  # pragma: no cover - surfaced below
                        slow_result["error"] = exc

                slow_thread = threading.Thread(target=call_official, daemon=True)
                slow_thread.start()
                self.assertTrue(entered.wait(timeout=10), "the official call never reached the API")

                # While that call is blocked, an unrelated request must still be served.
                ping_req = urllib.request.Request(
                    f"http://127.0.0.1:{srv.port}/api/ping",
                    headers={"Authorization": f"Bearer {srv.token}"},
                )
                with urllib.request.urlopen(ping_req, timeout=5) as resp:
                    self.assertEqual(resp.status, 200)
                    self.assertEqual(json.loads(resp.read().decode("utf-8"))["status"], "ok")

                release.set()
                slow_thread.join(timeout=10)
                self.assertEqual(slow_result.get("status"), 200)
            finally:
                release.set()
                srv.shutdown()


class TestDashboardReloadAuth(unittest.TestCase):
    def test_path_token_authenticates_page_reload_without_a_cookie(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = Database(Path(tmp) / "srv.db")
            db.record_input_event(_ts(WORK_DAY, 10), app_name="chrome.exe")
            srv = DashboardServer(db, Config(), port=0)
            try:
                base = f"http://127.0.0.1:{srv.port}/"
                # First load with token in the query (what get_url() returns).
                with urllib.request.urlopen(f"{base}?token={srv.token}", timeout=5) as resp:
                    self.assertIn("BUSSMA_TTS", resp.read().decode("utf-8"))

                # The page moves the token into its own path on load; a reload
                # navigates to /s/<token>/ and is authenticated there.  A
                # 127.0.0.1 cookie is deliberately NOT used: it would be sent
                # to every local port.
                with urllib.request.urlopen(f"{base}s/{srv.token}/", timeout=5) as resp:
                    self.assertIn("BUSSMA_TTS", resp.read().decode("utf-8"))

                # A cookie with a valid token must not authenticate (removed).
                req = urllib.request.Request(
                    base, headers={"Cookie": f"tt_dash_token={srv.token}"}
                )
                with self.assertRaises(urllib.error.HTTPError) as cookie_ctx:
                    urllib.request.urlopen(req, timeout=5)
                self.assertEqual(cookie_ctx.exception.code, 401)

                # No token at all is still rejected.
                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    urllib.request.urlopen(base, timeout=5)
                self.assertEqual(ctx.exception.code, 401)
            finally:
                srv.shutdown()


class TestSegmentDrivenKpis(unittest.TestCase):
    """The KPI cards must never contradict the timeline printed under them.

    The Meetings card used to print the Server's day total while the timeline
    was drawn from the Server's segments, so a day whose meetings only existed
    as segments read "0h 00m" above a track full of meeting blocks. Break/Idle
    was removed outright (2026-12-12): the product reports active work only.
    """

    @staticmethod
    def _html() -> str:
        from time_tracker.reporting.dashboard_template import DASHBOARD_TEMPLATE

        return DASHBOARD_TEMPLATE

    def test_kpis_are_derived_from_the_segments(self) -> None:
        template = self._html()
        self.assertIn("function applySegmentKpis", template)
        self.assertIn("function segmentMeetingSeconds", template)
        # Wired into the day render and into the /api/official merge.
        self.assertGreaterEqual(template.count("applySegmentKpis();"), 2)

    def test_break_and_idle_are_gone_from_every_surface(self) -> None:
        """Owner rule (2026-12-12): "عايز أشيل الجزء بتاع ال idle, break".

        Remote work is recorded as active only, so the card, the comparison row,
        the timeline legend and the official idle card were all removed rather
        than printed as a permanent zero.
        """
        template = self._html()
        for gone in (
            "kpi-val-break",
            '"kpi.break"',
            '"metric.break"',
            '"legend.break"',
            '"legend.idle"',
            '"filter.break"',
            '"filter.inactive"',
            '"badge.break"',
            '"tip.break"',
            '"official.idle"',
            '"official.legendIdle"',
            'id="official-idle"',
            "segmentTotals",
            "bar-idle",
            "shift-seg-idle",
        ):
            self.assertNotIn(gone, template, f"break/idle surface survived: {gone}")
        # A Server that still sends idle/break/overtime blocks cannot paint
        # them back (overtime is shown only in the Official TTS Server tab).
        self.assertIn(
            "const HIDDEN_BLOCK_TYPES = { break: true, inactive: true, overtime: true };",
            template,
        )
        self.assertIn("function isHiddenBlock", template)
        self.assertIn("const HIDDEN_LOG_CATEGORIES", template)

    def test_shift_card_is_gone_from_the_official_tab(self) -> None:
        """Owner rule (2026-12-16): "شيل الوردية دي".

        The Shift KPI card and the Shift composition card were removed from
        the Official tab: the Server's shift target is a schedule figure that
        read "7h 30m" with 0% covered on a day still awaiting finality. The
        Active and Overtime cards stay.
        """
        template = self._html()
        for gone in (
            'id="official-shift"',
            'id="official-shift-sub"',
            'id="official-title-shift"',
            'id="official-active-sub"',
            '"official.shift"',
            "kpi-shift",
            'id="official-comp-bar"',
            'id="official-comp-legend"',
            '"official.composition"',
            '"official.covered"',
            '"official.ofShift"',
            '"official.uncovered"',
            '"official.noComposition"',
            '"official.meetingNote"',
            "renderOfficialComposition",
            "shift-bar",
            "shift-legend",
            "shift-seg-active",
        ):
            self.assertNotIn(gone, template, f"shift surface survived: {gone}")
        self.assertIn('id="official-active"', template)
        self.assertIn('id="official-overtime"', template)

    def test_meeting_track_is_gone_because_it_duplicated_row_one(self) -> None:
        template = self._html()
        self.assertNotIn('id="track-meetings"', template)
        self.assertNotIn("track-meetings-title", template)

    def test_worked_time_is_net_of_meetings(self) -> None:
        """Owner rule (2026-12-12): a meeting is not worked time.

        The Server's ``worked_hours`` is the union of activity and meetings, so
        printing it as-is counted the same minutes twice (Worked + Meetings) and
        disagreed with the Official tab, whose active minutes never hold a
        meeting session.
        """
        template = self._html()
        self.assertIn("function workedNetOfMeetings", template)
        self.assertIn("function durToSec", template)
        self.assertIn("function meetingSecondsForWorked", template)
        # Meetings come off using the same figure the Meetings card prints
        # (timeline blocks, including a live meeting), not a stale day total.
        self.assertIn("const fromSegments = segmentMeetingSeconds();", template)
        # The card is written from the net figure, last, after the day's meeting
        # total is known — otherwise the subtraction runs on a stale meeting.
        self.assertIn("updateWorkedKpi();\n}", template)
        self.assertIn("unclassified_meeting_formatted", template)
        # The target/remaining sub-line and its progress bar are gone.
        self.assertNotIn("kpi-sub-worked", template)
        self.assertNotIn("kpi-worked-progress", template)
        self.assertNotIn('"kpi.target"', template)
        # The meeting card no longer claims to be inside Worked.
        self.assertNotIn("Meetings (in Worked)", template)
        self.assertNotIn("اجتماعات (ضمن العمل)", template)

    def test_overtime_lives_only_in_the_official_tab(self) -> None:
        """Owner rule (2026-12-17): overtime is mobile/Server-owned.

        The first two tabs (Summary, Timeline) no longer show overtime at all;
        if the Server still sends it, the figure is displayed only in the last
        tab (Official TTS Server).
        """
        template = self._html()
        # Summary/Timeline overtime surfaces are gone.
        for gone in (
            'id="kpi-val-ot"',
            'id="kpi-sub-ot"',
            'id="kpi-title-ot"',
            "function overtimeSplit",
            "function officialOvertimeSeconds",
            '"kpi.overtime"',
            '"kpi.overtime.sub.pending"',
            '"legend.overtime"',
            '"filter.overtime"',
            '"metric.overtime"',
            '"tip.overtime"',
            '"segment-ot"',
            ".bar-ot",
            "overtime_sec",
        ):
            self.assertNotIn(gone, template, f"overtime surface survived: {gone}")
        # The Official TTS Server tab keeps the Server's Overtime KPI.
        self.assertIn('id="official-overtime"', template)
        self.assertIn('"official.overtime"', template)
        self.assertIn('"official.overtimeSub"', template)
        self.assertIn("kpis.overtimeMinutes", template)
        official_at = template.index('id="view-official"')
        self.assertGreater(template.index('id="official-overtime"'), official_at)

    def test_the_day_says_what_is_awaiting_approval(self) -> None:
        """Owner report: "مش عارف إيه اللي لسه مستني الاعتماد وإيه اللي تمت الموافقة عليه".

        A day whose time waits on an overtime decision reads 0h 00m everywhere,
        so the page has to name the request, print its own data and say which
        state it is in.
        """
        template = self._html()
        self.assertIn('id="pending-card"', template)
        self.assertIn("function renderPendingApprovals", template)
        self.assertIn("function approvalRows", template)
        # Every status gets its own badge.
        for key in ('"pending.status.pending"', '"pending.status.approved"', '"pending.status.rejected"'):
            self.assertIn(key, template)
        # The remote sessions the project lead has not reviewed are listed.
        self.assertIn("session.remoteApproval", template)
        # The card is pinned inside the Official panel: its rows come from
        # /api/official, so it renders beside the Server's figures the moment
        # that fetch lands — no tab switch needed. It must not sit in Summary.
        summary_at = template.index('id="view-summary"')
        timeline_at = template.index('id="view-timeline"')
        official_at = template.index('id="view-official"')
        pending_at = template.index('id="pending-card"')
        self.assertLess(timeline_at, official_at)
        self.assertLess(official_at, pending_at)
        self.assertNotIn('id="pending-card"', template[summary_at:timeline_at])
        self.assertNotIn('id="pending-card"', template[timeline_at:official_at])
        # The Official fetch renders it after the payload lands.
        self.assertIn("renderOfficial(json);", template)
        official_fetch = template[template.index("async function fetchOfficialDashboardData"):]
        self.assertIn("renderPendingApprovals();", official_fetch)

    def test_trend_strip_follows_the_language_direction(self) -> None:
        template = self._html()
        # No hard-coded direction on the strip: it is pinned per language.
        self.assertNotIn("height: 142px;\n    direction: ltr;", template)
        self.assertIn("container.setAttribute('dir', LANG === 'ar' ? 'rtl' : 'ltr')", template)
        # Newest first: today must sit at the edge the language starts from,
        # so English puts it on the left and Arabic on the right.
        self.assertIn("windowDates.slice().reverse().forEach", template)

    def test_block_labels_are_never_cut_mid_word(self) -> None:
        template = self._html()
        self.assertIn("function fitBlockLabel", template)
        # The old width-percentage threshold printed "Meeting · Goo|".
        self.assertNotIn("b.width_pct > 3.5 ? label", template)

    def test_period_comparison_uses_calendar_weeks_and_months(self) -> None:
        """Owner rule: week = Sunday → selected day, month = day 1 → selected
        day, compared with the whole previous calendar week/month — never
        trailing 7 / 30-day windows. On a Sunday the current week is that day
        only; on the 3rd of a month it is day 1→3 against the whole month before."""
        template = self._html()
        self.assertIn("function comparisonPeriod", template)
        self.assertIn("function calendarPeriodRange", template)
        self.assertIn("function periodTotalsFromDays", template)
        self.assertIn("const period = comparisonPeriod(ACTIVE_PERIOD);", template)
        # Week starts on Sunday (getDay() === 0) and the current side stops at
        # the selected day; the previous side is the full Sunday→Saturday week.
        self.assertIn("-anchorDate.getDay()", template)
        self.assertIn("const curEnd = anchorDate;", template)
        self.assertIn("addDaysLocal(prevStart, 6)", template)
        # Month starts on day 1; the previous month ends on its last day
        # (day 0 of the following month).
        self.assertIn("new Date(anchorDate.getFullYear(), anchorDate.getMonth() - 1, 1)", template)
        self.assertIn("new Date(anchorDate.getFullYear(), anchorDate.getMonth(), 0)", template)
        # The Server comparison still backs the year view (payload is ~90 days).
        self.assertIn("if (kind !== 'week' && kind !== 'month') return serverData[kind] || null;", template)
        # Period comparison uses dayNetSplit so meetings & overtime are split identically to the KPI cards and trend.
        self.assertIn("const days = DAYS || ROOT_DATA.days || {};", template)
        self.assertIn("workedSec += split.workedSec;", template)
        self.assertIn("meetingSec += split.meetingSec;", template)

    def test_trend_excludes_meetings_and_overtime_from_worked(self) -> None:
        """14-day trend Worked must exclude meetings and overtime, with Meeting shown underneath."""
        template = self._html()
        self.assertIn("function dayNetSplit", template)
        self.assertIn("const split = dayNetSplit(day);", template)
        self.assertIn(".bar-meeting { background: var(--meeting); }", template)
        self.assertIn('data-i18n="legend.meeting"', template)
        self.assertIn("barMeeting.className = 'bar-meeting';", template)
        self.assertIn("esc(t('tip.meeting')) + ': '", template)
        # Official overtime arrival refreshes the 14-day trend alongside the KPI cards.
        self.assertIn("applySegmentKpis();\n    renderHistory();", template)

    def test_pending_meeting_shows_without_approval_and_stays_out_of_worked(self) -> None:
        """Owner rule (2026-12-16): "مش لازم يعتمد، عايز الرقم يبقى 3 دقايق".

        An auto-detected meeting arrives as a day block with ``counted: false``
        / ``claim_status: pending``. It must show on the Meetings card at once,
        and the Official timeline replacing ``status_blocks`` must not wipe it;
        because the Server never put those minutes inside ``worked``, they must
        not be subtracted from Worked either.
        """
        template = self._html()
        self.assertIn("function displayedMeetingSeconds", template)
        self.assertIn("function mergeMeetingBlocks", template)
        self.assertIn("mergeMeetingBlocks(json.status_blocks, CURRENT_DATA.status_blocks)", template)
        self.assertIn("if (b && b.counted === false) return;", template)
        self.assertIn("const meetingOut = displayedMeetingSeconds(src);", template)
        self.assertIn("const meetingSec = displayedMeetingSeconds();", template)


if __name__ == "__main__":
    unittest.main()
