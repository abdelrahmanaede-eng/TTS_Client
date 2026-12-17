"""Unit tests for the Server-driven TimeTracker visual dashboard."""

from __future__ import annotations

import json
import tempfile
import unittest
import urllib.error
import urllib.request
from datetime import date, datetime, time
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from time_tracker.core.config import Config
from time_tracker.core.database import Database
from time_tracker.reporting.visualizer import (
    DashboardDataService,
    DashboardServer,
    build_dashboard_data,
    generate_dashboard_html,
    open_dashboard,
    stop_dashboard_server,
)
from time_tracker.system.tts_api import TrackerApiError, TrackerReauthenticationRequired


def _sample_server_payload(
    d: date,
    *,
    worked_hours: float = 5.5,
    worked_formatted: str = "5h 30m",
    target_hours: float = 8.0,
    progress_pct: float = 68.75,
    remaining_hours: float = 2.5,
    remaining_formatted: str = "2h 30m",
    extra_days: dict[str, Any] | None = None,
) -> dict[str, Any]:
    d_str = d.isoformat()
    day_payload = {
        "date_str": d_str,
        "date_display": "Monday, November 09, 2026",
        "day_name": "Mon",
        "has_activity": True,
        "worked_hours": worked_hours,
        "worked_formatted": worked_formatted,
        "overtime_hours": 1.0,
        "overtime_formatted": "1h 00m",
        "meeting_hours": 0.5,
        "meeting_formatted": "0h 30m",
        "unclassified_meeting_hours": 0.0,
        "unclassified_meeting_formatted": "0h 00m",
        "break_hours": 0.25,
        "break_formatted": "0h 15m",
        "remaining_hours": remaining_hours,
        "remaining_formatted": remaining_formatted,
        "target_hours": target_hours,
        "progress_pct": progress_pct,
        "first_activity": "09:00:00",
        "last_activity": "15:30:00",
        "total_events": 120,
        "app_usage": [
            {
                "app_name": "Code.exe",
                "active_seconds": 14400,
                "active_hours": 4.0,
                "formatted": "4h 00m",
                "percentage": 72.7,
            }
        ],
        "app_colors": {"Code.exe": "#00bcd4"},
        "hourly": [
            {
                "hour": h,
                "label": f"{h:02d}:00",
                "worked_min": 60.0 if h == 9 else 0.0,
                "meeting_min": 30.0 if h == 11 else 0.0,
                "overtime_min": 0.0,
                "break_min": 0.0,
                "total_min": 60.0 if h == 9 else 0.0,
            }
            for h in range(24)
        ],
        "status_blocks": [
            {
                "type": "worked",
                "label": "Worked",
                "start_time": "09:00",
                "end_time": "10:00",
                "duration_sec": 3600,
                "start_pct": 10.0,
                "width_pct": 25.0,
            }
        ],
        "app_blocks": [
            {
                "app": "Code.exe",
                "start_time": "09:00",
                "end_time": "10:00",
                "duration_sec": 3600,
                "start_pct": 10.0,
                "width_pct": 25.0,
                "color": "#00bcd4",
            }
        ],
        "timeline_window": {
            "start_ts": 1762678800,
            "end_ts": 1762704000,
            "start_label": "09:00",
            "end_label": "16:00",
        },
        "history_14": [
            {
                "date": d_str,
                "day_name": "Mon",
                "worked_hours": worked_hours,
                "overtime_hours": 1.0,
            }
        ],
        "sessions": [
            {
                "type": "Meeting",
                "source": "Desktop",
                "start": "11:00:00",
                "end": "11:30:00",
                "duration_min": 30.0,
                "note": "Daily Sync",
                "reason": "Standup",
                "claim_status": "confirmed",
                "counted": True,
            }
        ],
        "activity_log": [],
        "is_summarized": False,
        "projects": [
            {
                "project_id": 42,
                "name": "ERP Core",
                "worked_sec": 19800,
                "worked_formatted": "5h 30m",
                "percentage": 100.0,
            }
        ],
        "config": {"daily_target": target_hours},
    }
    days = {d_str: day_payload}
    if extra_days:
        days.update(extra_days)
    return {
        "selected_date": d_str,
        "available_dates": sorted(days.keys(), reverse=True),
        "days": days,
        "comparison": {
            "week": {
                "current": {"worked_formatted": "22h 00m", "start": "2026-11-08", "end": "2026-11-14"},
                "previous": {"worked_formatted": "20h 00m", "start": "2026-11-01", "end": "2026-11-07"},
                "delta": {"worked_pct": 10.0},
                "top_app": "Code.exe",
                "previous_top_app": "chrome.exe",
            }
        },
        "time_zone_id": "Africa/Cairo",
    }


class _MockDashboardApi:
    def __init__(self, payloads: list[dict[str, Any] | Exception]) -> None:
        self._payloads = list(payloads)
        self.calls: list[tuple[date | None, str | None]] = []

    def get_client_dashboard(self, target_date: date | None = None, time_zone_id: str | None = None) -> dict[str, Any]:
        self.calls.append((target_date, time_zone_id))
        item = self._payloads.pop(0) if len(self._payloads) > 1 else self._payloads[0]
        if isinstance(item, Exception):
            raise item
        return item


class _MockApiClientWithSession:
    """Minimal TrackerApiClient stand-in that supports replace_session() and exposes session.profile."""

    class _Profile:
        def __init__(self, tenant: str, email: str) -> None:
            self.tenant = tenant
            self.email = email

    class _Session:
        def __init__(self, tenant: str, email: str) -> None:
            self.profile = _MockApiClientWithSession._Profile(tenant, email)

    def __init__(self, payloads: list[dict[str, Any] | Exception], tenant: str, email: str) -> None:
        self._payloads = list(payloads)
        self._session = self._Session(tenant, email)

    @property
    def session(self):
        return self._session

    def replace_session(self, tenant: str, email: str) -> None:
        self._session = self._Session(tenant, email)

    def get_client_dashboard(self, target_date=None, time_zone_id=None) -> dict[str, Any]:
        item = self._payloads.pop(0) if len(self._payloads) > 1 else self._payloads[0]
        if isinstance(item, Exception):
            raise item
        return item


class TestVisualizer(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "test.db"
        self.db = Database(self.db_path)
        self.config = Config()

    def tearDown(self):
        stop_dashboard_server()
        self.tmp.cleanup()

    def test_server_values_win_without_local_recalculation(self):
        d = date(2026, 11, 9)
        base_ts = int(datetime.combine(d, time(10, 0)).timestamp())
        # Seed local DB with conflicting events/sessions that must be ignored.
        self.db.record_input_events_batch([(base_ts, "notepad.exe"), (base_ts + 60, "notepad.exe")])
        self.db.add_past_session("meeting", base_ts + 300, base_ts + 600, note="Local Only")

        api = _MockDashboardApi([_sample_server_payload(d, worked_hours=7.25, worked_formatted="7h 15m")])
        data = build_dashboard_data(self.db, self.config, target_date=d, api_client=api)

        self.assertEqual(data["status"], "ok")
        self.assertEqual(data["source"], "tts-server")
        self.assertFalse(data["is_stale"])
        self.assertEqual(data["worked_hours"], 7.25)
        self.assertEqual(data["worked_formatted"], "7h 15m")
        self.assertEqual(data["target_hours"], 8.0)
        self.assertEqual(data["progress_pct"], 68.75)
        self.assertEqual(data["remaining_formatted"], "2h 30m")
        self.assertEqual(data["projects"][0]["name"], "ERP Core")
        self.assertEqual(data["comparison"]["week"]["current"]["worked_formatted"], "22h 00m")
        self.assertEqual(data["sessions"][0]["note"], "Daily Sync")

    def test_no_local_fallback_when_server_unavailable(self):
        d = date(2026, 11, 9)
        base_ts = int(datetime.combine(d, time(10, 0)).timestamp())
        # Even with local DB activity, unavailable server must never fall back to local numbers.
        self.db.record_input_events_batch([(base_ts, "chrome.exe"), (base_ts + 60, "chrome.exe")])
        self.db.add_past_session("meeting", base_ts + 300, base_ts + 600, note="Local Meeting")

        api = _MockDashboardApi([TrackerApiError(None, "network_error", "Connection refused")])
        data = build_dashboard_data(self.db, self.config, target_date=d, api_client=api)

        self.assertEqual(data["status"], "unavailable")
        self.assertEqual(data["source"], "none")
        self.assertFalse(data["is_stale"])
        self.assertEqual(data["worked_hours"], 0.0)
        self.assertEqual(data["worked_formatted"], "0h 00m")
        self.assertEqual(data["sessions"], [])
        self.assertEqual(data["projects"], [])

    def test_refresh_replaces_totals_and_never_accumulates(self):
        d = date(2026, 11, 9)
        stale_day = "2026-11-01"
        first = _sample_server_payload(
            d,
            worked_hours=4.0,
            worked_formatted="4h 00m",
            extra_days={stale_day: {"date_str": stale_day, "worked_hours": 3.0}},
        )
        second = _sample_server_payload(d, worked_hours=6.0, worked_formatted="6h 00m")
        api = _MockDashboardApi([first, second])
        service = DashboardDataService(api, cache_ttl_seconds=60.0)

        snap1 = service.get_dashboard_data(d)
        self.assertEqual(snap1["worked_hours"], 4.0)
        self.assertIn(stale_day, snap1["days"])

        snap2 = service.get_dashboard_data(d, force_refresh=True)
        self.assertEqual(snap2["worked_hours"], 6.0)
        self.assertEqual(snap2["worked_formatted"], "6h 00m")
        self.assertNotIn(stale_day, snap2["days"])

    def test_stale_cache_is_explicitly_marked_when_server_fails_after_success(self):
        d = date(2026, 11, 9)
        api = _MockDashboardApi([
            _sample_server_payload(d, worked_hours=5.5, worked_formatted="5h 30m"),
            TrackerApiError(503, "server_error", "Service Unavailable"),
        ])
        service = DashboardDataService(api, cache_ttl_seconds=60.0)

        fresh = service.get_dashboard_data(d)
        self.assertEqual(fresh["status"], "ok")
        self.assertFalse(fresh["is_stale"])

        stale = service.get_dashboard_data(d, force_refresh=True)
        self.assertEqual(stale["status"], "stale")
        self.assertEqual(stale["source"], "tts-server-cache")
        self.assertTrue(stale["is_stale"])
        self.assertEqual(stale["worked_hours"], 5.5)
        self.assertIn("Service Unavailable", stale["error_message"])

    def test_reauthentication_error_does_not_serve_stale_cache(self):
        d = date(2026, 11, 9)
        api = _MockDashboardApi([
            _sample_server_payload(d),
            TrackerReauthenticationRequired(401, "tracker.relogin_required", "Sign in again."),
        ])
        service = DashboardDataService(api, cache_ttl_seconds=60.0)
        service.get_dashboard_data(d)

        result = service.get_dashboard_data(d, force_refresh=True)
        self.assertEqual(result["status"], "unauthenticated")
        self.assertEqual(result["error_code"], "reauthentication_required")
        self.assertEqual(result["worked_hours"], 0.0)

    def test_empty_server_response_is_handled_safely(self):
        d = date(2026, 11, 9)
        api = _MockDashboardApi([
            {
                "selected_date": d.isoformat(),
                "available_dates": [],
                "days": {},
                "comparison": {},
                "time_zone_id": "UTC",
            }
        ])
        data = build_dashboard_data(self.db, self.config, target_date=d, api_client=api)
        self.assertEqual(data["status"], "ok")
        self.assertEqual(data["worked_hours"], 0.0)
        self.assertEqual(data["projects"], [])
        self.assertEqual(data["hourly"].__len__(), 24)

    def test_dashboard_server_api_data_refresh_and_unavailable_status(self):
        d = date(2026, 11, 9)
        api = _MockDashboardApi([
            _sample_server_payload(d, worked_hours=3.0, worked_formatted="3h 00m"),
            _sample_server_payload(d, worked_hours=4.5, worked_formatted="4h 30m"),
        ])
        srv = DashboardServer(self.db, self.config, port=0, api_client=api)

        resp1 = urllib.request.urlopen(
            f"http://127.0.0.1:{srv.port}/api/data?date={d.isoformat()}&token={srv.token}"
        )
        body1 = json.loads(resp1.read().decode("utf-8"))
        self.assertTrue(body1["success"])
        self.assertEqual(body1["data"]["worked_hours"], 3.0)

        resp2 = urllib.request.urlopen(
            f"http://127.0.0.1:{srv.port}/api/data?date={d.isoformat()}&refresh=1&token={srv.token}"
        )
        body2 = json.loads(resp2.read().decode("utf-8"))
        self.assertTrue(body2["success"])
        self.assertEqual(body2["data"]["worked_hours"], 4.5)

        # Unauthenticated server returns 401 without falling back to local DB.
        srv.api_client = None
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            urllib.request.urlopen(
                f"http://127.0.0.1:{srv.port}/api/data?date={d.isoformat()}&token={srv.token}"
            )
        self.assertEqual(ctx.exception.code, 401)

    def test_generate_dashboard_html_contents(self):
        d = date(2026, 11, 9)
        api = _MockDashboardApi([_sample_server_payload(d)])
        data = build_dashboard_data(self.db, self.config, target_date=d, api_client=api)
        html = generate_dashboard_html(data)

        self.assertIn("<!DOCTYPE html>", html)
        self.assertIn("BUSSMA_TTS — Time Tracking System", html)
        self.assertIn("Official TTS Server Dashboard (Authoritative)", html)
        self.assertIn("server-status-banner", html)
        self.assertIn("Interactive Activity Timeline", html)
        self.assertIn("Top Applications", html)
        self.assertIn("Hourly Activity Breakdown", html)
        self.assertIn("Recorded Sessions Log", html)
        self.assertIn("day-filter-bar", html)
        self.assertIn("date-picker-input", html)
        self.assertIn("date-dropdown", html)
        self.assertNotIn("Locally captured while clocked in", html)

    def test_open_dashboard_writes_file(self):
        d = date(2026, 11, 9)
        api = _MockDashboardApi([_sample_server_payload(d)])
        out_file = open_dashboard(
            self.db,
            self.config,
            target_date=d,
            open_browser=False,
            api_client=api,
        )
        self.assertTrue(out_file.exists())
        self.assertGreater(out_file.stat().st_size, 1000)

    def test_cache_key_includes_tenant_and_user_identity(self):
        """Cache entries for different tenant/user combos must never mix."""
        d = date(2026, 11, 9)
        payload_a = _sample_server_payload(d, worked_hours=4.0, worked_formatted="4h 00m")
        payload_b = _sample_server_payload(d, worked_hours=7.0, worked_formatted="7h 00m")

        api_a = _MockApiClientWithSession([payload_a], tenant="tenant-a", email="user@a.com")
        api_b = _MockApiClientWithSession([payload_b], tenant="tenant-b", email="user@b.com")

        service_a = DashboardDataService(api_a, cache_ttl_seconds=60.0)
        service_b = DashboardDataService(api_b, cache_ttl_seconds=60.0)

        data_a = service_a.get_dashboard_data(d)
        data_b = service_b.get_dashboard_data(d)

        # Different identities must yield the correct per-user figures.
        self.assertEqual(data_a["worked_hours"], 4.0)
        self.assertEqual(data_b["worked_hours"], 7.0)

    def test_replace_session_with_new_identity_bypasses_old_cache(self):
        """Switching tenant/email via replace_session must not serve previous user's cached data."""
        d = date(2026, 11, 9)
        payload_user1 = _sample_server_payload(d, worked_hours=3.0, worked_formatted="3h 00m")
        payload_user2 = _sample_server_payload(d, worked_hours=8.0, worked_formatted="8h 00m")

        api = _MockApiClientWithSession(
            [payload_user1, payload_user2],
            tenant="corp",
            email="alice@corp.com",
        )
        service = DashboardDataService(api, cache_ttl_seconds=60.0)

        # First fetch caches under alice's identity key.
        data1 = service.get_dashboard_data(d)
        self.assertEqual(data1["worked_hours"], 3.0)

        # Now switch to a different user inside the same client object.
        api.replace_session("corp", "bob@corp.com")

        # Bob must get a fresh fetch, not Alice's cached result.
        data2 = service.get_dashboard_data(d)
        self.assertEqual(data2["worked_hours"], 8.0)

    def test_is_final_and_result_version_exposed_in_normalized_payload(self):
        """Finality fields from the server payload must be present in the normalized data."""
        d = date(2026, 11, 9)
        payload = _sample_server_payload(d)
        # Inject finality fields into the selected day's payload as the server would.
        d_str = d.isoformat()
        payload["days"][d_str]["isFinal"] = True
        payload["days"][d_str]["finalAtUtc"] = "2026-11-09T22:00:00Z"
        payload["days"][d_str]["resultVersion"] = 2

        api = _MockDashboardApi([payload])
        data = build_dashboard_data(self.db, self.config, target_date=d, api_client=api)

        self.assertIs(data["is_final"], True)
        self.assertEqual(data["final_at_utc"], "2026-11-09T22:00:00Z")
        self.assertEqual(data["result_version"], 2)

    def test_is_final_false_exposed_when_not_yet_finalized(self):
        """is_final=False must pass through so the UI can show the live-result badge."""
        d = date(2026, 11, 9)
        payload = _sample_server_payload(d)
        d_str = d.isoformat()
        payload["days"][d_str]["isFinal"] = False
        payload["days"][d_str]["resultVersion"] = 0

        api = _MockDashboardApi([payload])
        data = build_dashboard_data(self.db, self.config, target_date=d, api_client=api)

        self.assertIs(data["is_final"], False)
        self.assertEqual(data["result_version"], 0)

    def test_snake_case_finality_is_not_overwritten_by_the_camel_case_read(self):
        """INT-036: the Server sends ``is_final``; the "final" badge never showed.

        Normalisation read only ``isFinal``/``finalAtUtc``/``resultVersion`` and
        wrote ``None`` over the snake_case keys the payload already carried.
        """
        d = date(2026, 11, 9)
        payload = _sample_server_payload(d)
        d_str = d.isoformat()
        payload["is_final"] = True
        payload["final_at_utc"] = "2026-11-09T22:00:00Z"
        payload["result_version"] = 3
        payload["days"][d_str]["is_final"] = True
        payload["days"][d_str]["final_at_utc"] = "2026-11-09T22:00:00Z"
        payload["days"][d_str]["result_version"] = 3

        api = _MockDashboardApi([payload])
        data = build_dashboard_data(self.db, self.config, target_date=d, api_client=api)

        self.assertIs(data["is_final"], True)
        self.assertEqual(data["final_at_utc"], "2026-11-09T22:00:00Z")
        self.assertEqual(data["result_version"], 3)

    def test_result_finality_badge_in_html(self):
        """The HTML output must contain the result-finality-badge element."""
        d = date(2026, 11, 9)
        api = _MockDashboardApi([_sample_server_payload(d)])
        data = build_dashboard_data(self.db, self.config, target_date=d, api_client=api)
        html = generate_dashboard_html(data)
        self.assertIn("result-finality-badge", html)
        self.assertIn("updateServerStatusBanner", html)


class TestTimelineBlockStyling(unittest.TestCase):
    """INT-001: every server segment type must map to a styled CSS class.

    The Server's ``TrackerSegmentTypes`` sends ``remote`` (its default),
    ``overtime`` and ``meeting``. ``remote`` used to normalise to ``unknown``,
    which no ``.block-*`` rule matched, so tracked remote time rendered as
    white text on a white track with no tooltip label.
    """

    @staticmethod
    def _segment(segment_type: str, *, application: str | None = None,
                 context: str | None = None):
        from time_tracker.system.tts_api import TimelineSegment

        return TimelineSegment(
            segment_type=segment_type,
            started_at_utc="2026-11-28T09:00:00Z",
            ended_at_utc="2026-11-28T10:00:00Z",
            started_ts=1_764_320_400,
            ended_ts=1_764_324_000,
            application=application,
            note=None,
            raw={},
            context=context,
        )

    def _blocks(self, segments: tuple[Any, ...]):
        from time_tracker.reporting.visualizer import _build_blocks_from_timeline

        return _build_blocks_from_timeline(segments, None)[0]

    def test_server_remote_type_renders_as_work(self):
        blocks = self._blocks((self._segment("work", application="VS Code"),))
        self.assertEqual(blocks[0]["type"], "work")

    def test_overtime_and_meeting_types_are_unchanged(self):
        blocks = self._blocks(
            (self._segment("overtime"), self._segment("meeting", application="Zoom"))
        )
        self.assertEqual([b["type"] for b in blocks], ["overtime", "meeting"])

    def test_unknown_type_still_produces_a_block(self):
        blocks = self._blocks((self._segment("xyz"),))
        self.assertEqual(len(blocks), 1)
        self.assertEqual(blocks[0]["type"], "xyz")

    def test_idle_and_break_blocks_are_dropped_entirely(self):
        """Idle/break are not part of the product any more.

        This build records and uploads active work only, so an idle or break
        Segment must not reach either track: the time it covered is drawn as a
        hatched "No activity" gap instead of a colour the product no longer
        reports.
        """
        from time_tracker.reporting.visualizer import _build_blocks_from_timeline

        status, apps = _build_blocks_from_timeline(
            (
                self._segment("inactive", application="LockScreen"),
                self._segment("break", application="chrome.exe"),
            ),
            None,
        )
        self.assertEqual(status, [])
        self.assertEqual(apps, [])

    def test_context_label_travels_with_the_block(self):
        """A browser block must name its tab, not just the executable."""
        from time_tracker.reporting.visualizer import _build_blocks_from_timeline

        status, apps = _build_blocks_from_timeline(
            (self._segment("work", application="chrome.exe", context="YouTube"),), None
        )
        self.assertEqual(status[0]["context"], "YouTube")
        self.assertEqual(status[0]["label"], "Work — chrome.exe — YouTube")
        self.assertEqual(apps[0]["app"], "chrome.exe")
        self.assertEqual(apps[0]["context"], "YouTube")

    def test_blocks_keep_real_timestamps_for_overlap_maths(self):
        """The dashboard lists the apps inside a block by overlapping spans, so
        the block needs the same clock the app blocks carry."""
        from time_tracker.reporting.visualizer import _build_blocks_from_timeline

        status, apps = _build_blocks_from_timeline(
            (self._segment("work", application="chrome.exe", context="YouTube"),), None
        )
        self.assertEqual(status[0]["start_ts"], apps[0]["start_ts"])
        self.assertEqual(status[0]["end_ts"], apps[0]["end_ts"])

    def test_every_emitted_type_has_a_css_rule_and_label(self):
        """Guard: a future type must not render invisible or unlabelled.

        Overtime is parsed only so the Server's overtime blocks stay hidden in
        the Summary/Timeline tabs (it is shown in the Official TTS Server tab),
        so it is deliberately not drawn or labelled here.
        """
        from time_tracker.reporting.dashboard_template import DASHBOARD_TEMPLATE

        emitted = ("work", "meeting", "unknown")
        for segment_type in emitted:
            self.assertIn(
                f".block-{segment_type} ",
                DASHBOARD_TEMPLATE,
                f"missing CSS rule for block-{segment_type}",
            )
        for segment_type in ("work", "meeting"):
            self.assertIn(
                f"{segment_type}: 'tip.",
                DASHBOARD_TEMPLATE,
                f"missing tooltip label for {segment_type}",
            )
        # Overtime blocks are hidden, never painted in the first two tabs.
        self.assertIn("overtime: true", DASHBOARD_TEMPLATE)


class TestTimelineLabelsOnTabSwitch(unittest.TestCase):
    """Block labels are measured, so they need a visible panel to be fitted.

    ``renderTimeline()`` runs at boot while ``#view-timeline`` is still
    ``display:none``; ``fitBlockLabel()`` then compares ``scrollWidth`` with a
    zero ``clientWidth`` and keeps no text. Opening the tab has to repaint.
    """

    def test_switching_to_the_timeline_repaints_it(self):
        from time_tracker.reporting.dashboard_template import DASHBOARD_TEMPLATE

        start = DASHBOARD_TEMPLATE.index("function switchView(viewName)")
        body = DASHBOARD_TEMPLATE[start:start + 1600]
        self.assertIn("if (viewName === 'timeline') renderTimeline();", body)


class TestArabicDurationBidi(unittest.TestCase):
    """Arabic durations must keep the hour on the right of its own unit.

    The formatter used to wrap "2 س 35 د" in a LEFT-to-right isolate (U+2066),
    which gives the run an LTR base: the two Arabic units were then reordered
    around the digits and the card read "2 د 35 س" (minutes next to the hour).
    The Arabic form must use a RIGHT-to-left isolate (U+2067).
    """

    def setUp(self):
        from time_tracker.reporting.dashboard_template import DASHBOARD_TEMPLATE

        self.template = DASHBOARD_TEMPLATE

    def test_arabic_duration_uses_a_right_to_left_isolate(self):
        self.assertIn("\\u2067", self.template, "Arabic durations need an RLI isolate")
        self.assertNotIn(
            "\\u2066",
            self.template,
            "an LTR isolate scrambles the Arabic hour/minute units",
        )

    def test_official_minutes_reuse_the_shared_formatter(self):
        """Still the shared formatter — now via fmtShortDur, which rounds a
        fractional minute up instead of printing 40 seconds as zero."""
        self.assertIn("return fmtShortDur(value * 60, hoursToHM(value / 60));", self.template)

    def test_arabic_units_follow_their_own_numbers(self):
        """The logical string is hour, then its unit, then minutes, then unit."""
        start = self.template.index("function fmtDur(value)")
        body = self.template[start:start + 900]
        self.assertIn(
            "m[1] + ' ' + t('unit.hShort') + ' ' + m[2] + ' ' + t('unit.mShort')",
            body,
        )

    def test_missing_value_is_localised_not_hardcoded_english(self):
        start = self.template.index("function fmtDur(value)")
        body = self.template[start:start + 900]
        self.assertNotIn("return '0h 00m';", body)


class TestServerDayBoundary(unittest.TestCase):
    """The Server's zone defines "today", not the device clock."""

    ZONE = "Pacific/Kiritimati"  # UTC+14, far enough to expose a device-zone bug

    def _service(self) -> tuple[DashboardDataService, _MockDashboardApi]:
        payload = _sample_server_payload(date(2026, 11, 28))
        payload["time_zone_id"] = self.ZONE
        api = _MockDashboardApi([payload])
        return DashboardDataService(api), api

    def test_today_follows_the_server_zone(self):
        service, _api = self._service()
        service.get_dashboard_data(target_date=date(2026, 11, 28))
        expected = datetime.now(ZoneInfo(self.ZONE)).date()
        self.assertEqual(service.today(), expected)

    def test_no_date_asks_for_the_server_day(self):
        service, api = self._service()
        service.get_dashboard_data(target_date=date(2026, 11, 28))
        api.calls.clear()
        service.get_dashboard_data()
        expected = datetime.now(ZoneInfo(self.ZONE)).date()
        self.assertEqual(api.calls[0][0], expected)

    def test_unusable_server_zone_falls_back_to_the_device_date(self):
        payload = _sample_server_payload(date(2026, 11, 28))
        payload["time_zone_id"] = "Egypt Standard Time"  # Windows id, not IANA
        service = DashboardDataService(_MockDashboardApi([payload]))
        service.get_dashboard_data(target_date=date(2026, 11, 28))
        self.assertEqual(service.today(), date.today())

    def test_switching_account_forgets_the_learned_zone(self):
        service, _api = self._service()
        service.get_dashboard_data(target_date=date(2026, 11, 28))
        service.api_client = _MockApiClientWithSession([], "t2", "b@example.com")
        self.assertEqual(service.today(), date.today())


class TestTimelineNoTabLabelTooltip(unittest.TestCase):
    """'noTabLabel' must only appear for browser blocks without context."""

    def test_no_tab_label_is_gated_on_is_browser_app(self):
        from time_tracker.core.meeting_detect import BROWSER_EXECUTABLES
        from time_tracker.reporting.dashboard_template import DASHBOARD_TEMPLATE

        self.assertIn("function isBrowserApp(app)", DASHBOARD_TEMPLATE)
        self.assertIn(
            "(b.context || !isBrowserApp(b.app)) ? '' :",
            DASHBOARD_TEMPLATE,
        )
        for exe in BROWSER_EXECUTABLES:
            self.assertIn(f"'{exe}'", DASHBOARD_TEMPLATE)


if __name__ == "__main__":
    unittest.main()
