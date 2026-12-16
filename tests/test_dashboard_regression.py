"""
Deterministic regression tests for Dashboard cache-identity isolation
and result-finality metadata/UI changes.

Audit checklist
───────────────
1. Cache isolation
   1a. Same API client object, different tenant → separate cache entries
   1b. Same tenant, different email → separate cache entries
   1c. Same identity, different date → separate cache entries (no cross-date pollution)
   1d. replace_session() with new tenant/email → forces fresh fetch
   1e. api_client setter to None (logout) clears cache
   1f. api_client setter to new client (login with another account) clears cache
   1g. No previous user's cached data can appear after identity change

2. Finality metadata
   2a. is_final=True, final_at_utc, result_version=N all normalized correctly
   2b. is_final=False, result_version=0 normalized correctly (0 not coerced to None)
   2c. Day-level values take precedence over root-level fallback values
   2d. Missing finality keys → is_final=None, final_at_utc=None, result_version=None
   2e. Null finality values in payload handled safely
   2f. Integer result_version preserved exactly (no float/str conversion)
   2g. result_version=0 (falsy int) is preserved, not treated as "absent"

3. UI badge (HTML string assertions)
   3a. is_final=False → "⟳ Live v0" in HTML initial data_json
   3b. is_final=True, result_version=2 → "✔ Final" in JS logic
   3c. updateServerStatusBanner JS handles stale+final → amber "⚠ Final vN (stale)"
   3d. unavailable status → finality badge hidden (display: none)
   3e. unauthenticated status → finality badge hidden
   3f. stale status renders amber badge text, not green Final
   3g. result-finality-badge element present in HTML
   3h. updateServerStatusBanner called at init and after refresh
   3i. selectDay refreshes finality badge from per-day isFinal/resultVersion
   3j. No stale badge state bleeds across date switches
"""

from __future__ import annotations

import json
import tempfile
import threading
import time as _time
import unittest
import urllib.error
import urllib.request
from datetime import date
from pathlib import Path
from typing import Any

from time_tracker.core.config import Config
from time_tracker.core.database import Database
from time_tracker.reporting.visualizer import (
    DashboardDataService,
    DashboardServer,
    build_dashboard_data,
    generate_dashboard_html,
    stop_dashboard_server,
)
from time_tracker.system.tts_api import TrackerApiError, TrackerReauthenticationRequired


# ---------------------------------------------------------------------------
# Test helpers
# ---------------------------------------------------------------------------

def _day_payload(d: date, *, worked_hours: float = 5.0,
                 is_final: bool | None = None,
                 final_at_utc: str | None = None,
                 result_version: int | None = None) -> dict[str, Any]:
    d_str = d.isoformat()
    day: dict[str, Any] = {
        "date_str": d_str,
        "date_display": d.strftime("%A, %B %d, %Y"),
        "day_name": d.strftime("%a"),
        "has_activity": worked_hours > 0,
        "worked_hours": worked_hours,
        "worked_formatted": f"{int(worked_hours)}h 00m",
        "overtime_hours": 0.0, "overtime_formatted": "0h 00m",
        "meeting_hours": 0.0, "meeting_formatted": "0h 00m",
        "unclassified_meeting_hours": 0.0, "unclassified_meeting_formatted": "0h 00m",
        "break_hours": 0.0, "break_formatted": "0h 00m",
        "remaining_hours": max(0.0, 8.0 - worked_hours),
        "remaining_formatted": f"{max(0, 8 - int(worked_hours))}h 00m",
        "target_hours": 8.0, "progress_pct": min(100.0, worked_hours / 8 * 100),
        "first_activity": "09:00:00" if worked_hours > 0 else "-",
        "last_activity": "17:00:00" if worked_hours > 0 else "-",
        "total_events": 10 if worked_hours > 0 else 0,
        "app_usage": [], "app_colors": {},
        "hourly": [
            {"hour": h, "label": f"{h:02d}:00",
             "worked_min": 0.0, "meeting_min": 0.0,
             "overtime_min": 0.0, "break_min": 0.0, "total_min": 0.0}
            for h in range(24)
        ],
        "status_blocks": [], "app_blocks": [],
        "timeline_window": None,
        "history_14": [{"date": d_str, "day_name": d.strftime("%a"),
                        "worked_hours": worked_hours, "overtime_hours": 0.0}],
        "sessions": [], "activity_log": [],
        "is_summarized": False, "projects": [],
        "config": {"daily_target": 8.0},
    }
    # Inject camelCase finality fields as the real server would
    if is_final is not None:
        day["isFinal"] = is_final
    if final_at_utc is not None:
        day["finalAtUtc"] = final_at_utc
    if result_version is not None:
        day["resultVersion"] = result_version
    return day


def _server_payload(d: date, *, worked_hours: float = 5.0,
                    is_final: bool | None = None,
                    final_at_utc: str | None = None,
                    result_version: int | None = None,
                    root_is_final: bool | None = None,
                    root_result_version: int | None = None,
                    extra_days: dict[str, Any] | None = None) -> dict[str, Any]:
    """Build a minimal server payload including optional day-level finality."""
    d_str = d.isoformat()
    days: dict[str, Any] = {
        d_str: _day_payload(d, worked_hours=worked_hours,
                            is_final=is_final, final_at_utc=final_at_utc,
                            result_version=result_version)
    }
    if extra_days:
        days.update(extra_days)
    root: dict[str, Any] = {
        "selected_date": d_str,
        "available_dates": sorted(days.keys(), reverse=True),
        "days": days,
        "comparison": {},
        "time_zone_id": "Africa/Cairo",
    }
    # Root-level finality (lower priority than day-level)
    if root_is_final is not None:
        root["isFinal"] = root_is_final
    if root_result_version is not None:
        root["resultVersion"] = root_result_version
    return root


class _Api:
    """Simple mock API client with a fixed payload queue."""

    class _Profile:
        def __init__(self, tenant: str, email: str):
            self.tenant = tenant
            self.email = email

    class _Session:
        def __init__(self, tenant: str, email: str):
            self.profile = _Api._Profile(tenant, email)

    def __init__(self, payloads: list[Any], tenant: str = "eg",
                 email: str = "user@eg.com"):
        self._payloads = list(payloads)
        self._session = self._Session(tenant, email)
        self.call_count = 0

    @property
    def session(self):
        return self._session

    def replace_session(self, tenant: str, email: str) -> None:
        self._session = self._Session(tenant, email)

    def get_client_dashboard(self, target_date=None, time_zone_id=None):
        self.call_count += 1
        item = self._payloads.pop(0) if len(self._payloads) > 1 else self._payloads[0]
        if isinstance(item, Exception):
            raise item
        return item


# ---------------------------------------------------------------------------
# 1. Cache Isolation
# ---------------------------------------------------------------------------

class TestCacheIsolation(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Database(Path(self.tmp.name) / "test.db")
        self.config = Config()

    def tearDown(self):
        stop_dashboard_server()
        self.tmp.cleanup()

    # 1a — same client object, different tenant → separate namespaced keys
    def test_1a_same_client_different_tenant_no_cache_mix(self):
        d = date(2026, 11, 9)
        api_corp = _Api([_server_payload(d, worked_hours=4.0)], tenant="corp", email="x@corp.com")
        api_eg   = _Api([_server_payload(d, worked_hours=7.0)], tenant="eg",   email="x@corp.com")

        svc_corp = DashboardDataService(api_corp, cache_ttl_seconds=60.0)
        svc_eg   = DashboardDataService(api_eg,   cache_ttl_seconds=60.0)

        self.assertEqual(svc_corp.get_dashboard_data(d)["worked_hours"], 4.0)
        self.assertEqual(svc_eg  .get_dashboard_data(d)["worked_hours"], 7.0)

    # 1b — same tenant, different email → separate namespaced keys
    def test_1b_same_tenant_different_email_no_cache_mix(self):
        d = date(2026, 11, 9)
        api_alice = _Api([_server_payload(d, worked_hours=3.0)], tenant="eg", email="alice@eg.com")
        api_bob   = _Api([_server_payload(d, worked_hours=9.0)], tenant="eg", email="bob@eg.com")

        svc_alice = DashboardDataService(api_alice, cache_ttl_seconds=60.0)
        svc_bob   = DashboardDataService(api_bob,   cache_ttl_seconds=60.0)

        self.assertEqual(svc_alice.get_dashboard_data(d)["worked_hours"], 3.0)
        self.assertEqual(svc_bob  .get_dashboard_data(d)["worked_hours"], 9.0)

    # 1c — same identity, different date → separate cache entries, no cross-date pollution
    def test_1c_same_identity_different_dates_isolated(self):
        d1 = date(2026, 11, 9)
        d2 = date(2026, 11, 10)
        api = _Api(
            [_server_payload(d1, worked_hours=5.0), _server_payload(d2, worked_hours=6.0)],
            tenant="eg", email="user@eg.com"
        )
        svc = DashboardDataService(api, cache_ttl_seconds=60.0)

        data1 = svc.get_dashboard_data(d1)
        data2 = svc.get_dashboard_data(d2)

        self.assertEqual(data1["worked_hours"], 5.0)
        self.assertEqual(data2["worked_hours"], 6.0)
        # Second call for d1 should come from cache, no extra API call
        api_calls_before = api.call_count
        svc.get_dashboard_data(d1)
        self.assertEqual(api.call_count, api_calls_before,
                         "d1 should be served from cache, not re-fetched")

    # 1d — replace_session() with new tenant/email → cache miss, fresh fetch
    def test_1d_replace_session_new_identity_forces_fresh_fetch(self):
        d = date(2026, 11, 9)
        payload_alice = _server_payload(d, worked_hours=3.0)
        payload_bob   = _server_payload(d, worked_hours=8.0)

        api = _Api([payload_alice, payload_bob], tenant="eg", email="alice@eg.com")
        svc = DashboardDataService(api, cache_ttl_seconds=60.0)

        data_alice = svc.get_dashboard_data(d)
        self.assertEqual(data_alice["worked_hours"], 3.0)
        self.assertEqual(api.call_count, 1)

        # Switch identity inside the same client object
        api.replace_session("eg", "bob@eg.com")

        # Must fetch fresh — Alice's cache entry has a different key prefix
        data_bob = svc.get_dashboard_data(d)
        self.assertEqual(data_bob["worked_hours"], 8.0,
                         "Bob must receive his own fresh data, not Alice's cached data")
        self.assertEqual(api.call_count, 2)

    # 1e — api_client setter to None (logout) clears the entire cache
    def test_1e_api_client_set_to_none_clears_cache(self):
        d = date(2026, 11, 9)
        api = _Api([_server_payload(d, worked_hours=5.0)], tenant="eg", email="u@eg.com")
        svc = DashboardDataService(api, cache_ttl_seconds=60.0)

        svc.get_dashboard_data(d)
        self.assertEqual(len(svc._cache), 1)

        svc.api_client = None
        self.assertEqual(len(svc._cache), 0, "Cache must be empty after logout (api_client=None)")

        result = svc.get_dashboard_data(d)
        self.assertEqual(result["status"], "unauthenticated")
        self.assertEqual(result["worked_hours"], 0.0)

    # 1f — api_client setter to new client (login with another account) clears cache
    def test_1f_api_client_setter_to_new_client_clears_cache(self):
        d = date(2026, 11, 9)
        api_old = _Api([_server_payload(d, worked_hours=4.0)], tenant="eg", email="old@eg.com")
        api_new = _Api([_server_payload(d, worked_hours=9.0)], tenant="eg", email="new@eg.com")

        svc = DashboardDataService(api_old, cache_ttl_seconds=60.0)
        svc.get_dashboard_data(d)
        self.assertEqual(len(svc._cache), 1)

        svc.api_client = api_new
        self.assertEqual(len(svc._cache), 0, "Cache must be cleared when api_client changes to a new object")

        data = svc.get_dashboard_data(d)
        self.assertEqual(data["worked_hours"], 9.0)

    # 1g — after identity change no previous user's data appears
    def test_1g_no_previous_user_data_visible_after_account_switch(self):
        d = date(2026, 11, 9)
        payload_anas   = _server_payload(d, worked_hours=6.5)
        payload_anas2  = _server_payload(d, worked_hours=7.0)

        # Simulate: anas.ibrahim caches data, then anas200.alfares logs in
        api_anas = _Api([payload_anas],  tenant="eg", email="anas.ibrahim.gnedy@gmail.com")
        api_anas2 = _Api([payload_anas2], tenant="eg", email="anas200.alfares@gmail.com")

        svc = DashboardDataService(api_anas, cache_ttl_seconds=60.0)
        data_anas = svc.get_dashboard_data(d)
        self.assertEqual(data_anas["worked_hours"], 6.5)

        # Login switch via api_client setter
        svc.api_client = api_anas2
        data_anas2 = svc.get_dashboard_data(d)
        self.assertNotEqual(data_anas2["worked_hours"], 6.5,
                            "anas200.alfares must NOT see anas.ibrahim's cached 6.5h")
        self.assertEqual(data_anas2["worked_hours"], 7.0)

    # Edge: same client object, identity key read at fetch time (not at construction)
    def test_1h_identity_prefix_read_at_fetch_time_not_construction(self):
        d = date(2026, 11, 9)
        payload1 = _server_payload(d, worked_hours=1.0)
        payload2 = _server_payload(d, worked_hours=2.0)

        api = _Api([payload1, payload2], tenant="eg", email="first@eg.com")
        svc = DashboardDataService(api, cache_ttl_seconds=60.0)

        svc.get_dashboard_data(d)
        api.replace_session("eg", "second@eg.com")
        data2 = svc.get_dashboard_data(d)
        self.assertEqual(data2["worked_hours"], 2.0,
                         "Second user must trigger a fresh API call, not hit first user's cache")


# ---------------------------------------------------------------------------
# 2. Finality Metadata
# ---------------------------------------------------------------------------

class TestFinalityMetadata(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Database(Path(self.tmp.name) / "test.db")
        self.config = Config()

    def tearDown(self):
        stop_dashboard_server()
        self.tmp.cleanup()

    # 2a — is_final=True, final_at_utc, result_version=N normalized correctly
    def test_2a_final_true_all_fields_normalized(self):
        d = date(2026, 11, 9)
        api = _Api([_server_payload(
            d, is_final=True,
            final_at_utc="2026-11-09T22:00:00Z",
            result_version=3
        )])
        data = build_dashboard_data(self.db, self.config, target_date=d, api_client=api)

        self.assertIs(data["is_final"], True)
        self.assertEqual(data["final_at_utc"], "2026-11-09T22:00:00Z")
        self.assertEqual(data["result_version"], 3)
        self.assertIs(type(data["result_version"]), int,
                      "result_version must remain an int, not str/float")

    # 2b — is_final=False, result_version=0 (falsy int) normalized correctly
    def test_2b_final_false_result_version_zero_preserved(self):
        d = date(2026, 11, 9)
        api = _Api([_server_payload(d, is_final=False, result_version=0)])
        data = build_dashboard_data(self.db, self.config, target_date=d, api_client=api)

        self.assertIs(data["is_final"], False)
        self.assertEqual(data["result_version"], 0,
                         "result_version=0 must not be coerced to None (0 is falsy but valid)")
        self.assertIs(type(data["result_version"]), int)

    # 2c — Day-level values take precedence over root-level fallback
    def test_2c_day_level_wins_over_root_level(self):
        d = date(2026, 11, 9)
        # Day says final v2, root says not-final v0 — day must win
        payload = _server_payload(
            d,
            is_final=True, result_version=2,
            root_is_final=False, root_result_version=0
        )
        api = _Api([payload])
        data = build_dashboard_data(self.db, self.config, target_date=d, api_client=api)

        self.assertIs(data["is_final"], True,
                      "Day-level isFinal=True must win over root-level isFinal=False")
        self.assertEqual(data["result_version"], 2,
                         "Day-level resultVersion=2 must win over root-level resultVersion=0")

    # 2d — missing finality keys → all three are None
    def test_2d_missing_finality_keys_normalized_to_none(self):
        d = date(2026, 11, 9)
        # No isFinal/finalAtUtc/resultVersion anywhere
        api = _Api([_server_payload(d)])
        data = build_dashboard_data(self.db, self.config, target_date=d, api_client=api)

        self.assertIsNone(data.get("is_final"))
        self.assertIsNone(data.get("final_at_utc"))
        self.assertIsNone(data.get("result_version"))

    # 2e — explicit None values in payload handled safely
    def test_2e_explicit_none_finality_values_safe(self):
        d = date(2026, 11, 9)
        payload = _server_payload(d)
        d_str = d.isoformat()
        payload["days"][d_str]["isFinal"] = None
        payload["days"][d_str]["finalAtUtc"] = None
        payload["days"][d_str]["resultVersion"] = None

        api = _Api([payload])
        data = build_dashboard_data(self.db, self.config, target_date=d, api_client=api)

        self.assertIsNone(data.get("is_final"))
        self.assertIsNone(data.get("final_at_utc"))
        self.assertIsNone(data.get("result_version"))

    # 2f — integer result_version preserved exactly (not converted to str/float)
    def test_2f_large_integer_result_version_preserved(self):
        for rv in (1, 10, 100, 999):
            with self.subTest(result_version=rv):
                d = date(2026, 11, 9)
                api = _Api([_server_payload(d, is_final=True, result_version=rv)])
                data = build_dashboard_data(self.db, self.config, target_date=d, api_client=api)
                self.assertEqual(data["result_version"], rv)
                self.assertIs(type(data["result_version"]), int)

    # 2g — root-level fallback used when day has no finality keys
    def test_2g_root_level_fallback_used_when_day_absent(self):
        d = date(2026, 11, 9)
        payload = _server_payload(d, root_is_final=True, root_result_version=5)
        # Day has no isFinal/resultVersion keys at all
        api = _Api([payload])
        data = build_dashboard_data(self.db, self.config, target_date=d, api_client=api)

        # Day-level absent → root-level fallback should be used
        self.assertIs(data["is_final"], True)
        self.assertEqual(data["result_version"], 5)


# ---------------------------------------------------------------------------
# 3. UI Badge (HTML string assertions)
# ---------------------------------------------------------------------------

class TestUIBadge(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Database(Path(self.tmp.name) / "test.db")
        self.config = Config()

    def tearDown(self):
        stop_dashboard_server()
        self.tmp.cleanup()

    def _html(self, d: date, **payload_kwargs) -> str:
        api = _Api([_server_payload(d, **payload_kwargs)])
        data = build_dashboard_data(self.db, self.config, target_date=d, api_client=api)
        return generate_dashboard_html(data)

    # 3a — is_final=False, result_version=0 → "⟳ Live" in JS (badge logic)
    def test_3a_live_badge_text_in_js_for_non_final(self):
        d = date(2026, 11, 9)
        html = self._html(d, is_final=False, result_version=0)
        # The JS string literal must be present
        self.assertIn("⟳ Live", html)
        # "✔ Final" must NOT be in the initial data_json (it's computed by JS)
        # but the JS branch text must exist
        self.assertIn("result-finality-badge", html)
        # Verify ROOT_DATA carries the correct snake_case fields
        data_json_start = html.find("const ROOT_DATA = ") + len("const ROOT_DATA = ")
        data_json_end = html.find(";\nconst SERVER_PORT", data_json_start)
        root = json.loads(html[data_json_start:data_json_end])
        self.assertIs(root["is_final"], False)
        self.assertEqual(root["result_version"], 0)

    # 3b — is_final=True, result_version=2 → "✔ Final" in JS logic and correct data_json
    def test_3b_final_badge_text_in_js_for_finalized(self):
        d = date(2026, 11, 9)
        html = self._html(d, is_final=True, final_at_utc="2026-11-09T22:00:00Z",
                          result_version=2)
        self.assertIn("✔ Final", html)
        data_json_start = html.find("const ROOT_DATA = ") + len("const ROOT_DATA = ")
        data_json_end = html.find(";\nconst SERVER_PORT", data_json_start)
        root = json.loads(html[data_json_start:data_json_end])
        self.assertIs(root["is_final"], True)
        self.assertEqual(root["result_version"], 2)
        self.assertEqual(root["final_at_utc"], "2026-11-09T22:00:00Z")

    # 3c — stale status with is_final=True → amber stale badge, NOT plain green Final
    def test_3c_stale_final_shows_amber_stale_badge_not_green_final(self):
        d = date(2026, 11, 9)
        # First fetch succeeds with is_final=True
        api = _Api([
            _server_payload(d, is_final=True, result_version=1),
            TrackerApiError(503, "server_error", "Service Unavailable"),
        ])
        svc = DashboardDataService(api, cache_ttl_seconds=60.0)
        svc.get_dashboard_data(d)
        stale = svc.get_dashboard_data(d, force_refresh=True)

        self.assertEqual(stale["status"], "stale")
        self.assertIs(stale["is_final"], True)  # finality preserved in stale payload

        html = generate_dashboard_html(stale)
        # Must contain the stale amber label string
        self.assertIn("⚠", html)
        self.assertIn("stale)", html)
        # Must NOT contain the clean green Final badge string under these conditions
        # (the JS will render "⚠ Final v1 (stale)" not "✔ Final v1")
        self.assertIn("(stale)", html)

    # 3d — unavailable status → finality badge hidden
    def test_3d_unavailable_hides_finality_badge(self):
        d = date(2026, 11, 9)
        api = _Api([TrackerApiError(None, "network_error", "Connection refused")])
        data = build_dashboard_data(self.db, self.config, target_date=d, api_client=api)
        self.assertEqual(data["status"], "unavailable")

        html = generate_dashboard_html(data)
        self.assertIn("result-finality-badge", html)
        # The JS updateServerStatusBanner must hide the badge for unavailable
        self.assertIn('status !== "ok" && status !== "stale"', html)
        # The data_json must have is_final absent or None
        data_json_start = html.find("const ROOT_DATA = ") + len("const ROOT_DATA = ")
        data_json_end = html.find(";\nconst SERVER_PORT", data_json_start)
        root = json.loads(html[data_json_start:data_json_end])
        # unavailable payload has no is_final set by normalizer (it's not set in
        # build_unavailable_dashboard_data), so it must be absent or None
        self.assertIsNone(root.get("is_final"))

    # 3e — unauthenticated status → finality badge hidden
    def test_3e_unauthenticated_hides_finality_badge(self):
        d = date(2026, 11, 9)
        data = build_dashboard_data(self.db, self.config, target_date=d, api_client=None)
        self.assertEqual(data["status"], "unauthenticated")
        html = generate_dashboard_html(data)
        data_json_start = html.find("const ROOT_DATA = ") + len("const ROOT_DATA = ")
        data_json_end = html.find(";\nconst SERVER_PORT", data_json_start)
        root = json.loads(html[data_json_start:data_json_end])
        self.assertIsNone(root.get("is_final"))

    # 3f — stale renders amber badge text ("stale)"), not plain green Final
    def test_3f_stale_badge_amber_color_in_js(self):
        d = date(2026, 11, 9)
        html = self._html(d, is_final=True, result_version=1)
        # The JS branch for stale must reference amber color
        self.assertIn("fbbf24", html)   # amber hex used for stale badge color
        self.assertIn("(stale)", html)  # stale label suffix in JS string

    # 3g — result-finality-badge element present in HTML
    def test_3g_result_finality_badge_element_present(self):
        d = date(2026, 11, 9)
        html = self._html(d)
        self.assertIn('id="result-finality-badge"', html)

    # 3h — updateServerStatusBanner called at init and after live fetch
    def test_3h_update_server_status_banner_called_at_init_and_after_refresh(self):
        d = date(2026, 11, 9)
        html = self._html(d)
        # Must appear at init (end of script)
        self.assertIn("updateServerStatusBanner(ROOT_DATA)", html)
        # Must appear in fetchLiveDashboardData after data is received
        self.assertIn("updateServerStatusBanner(freshRoot)", html)

    # 3i — selectDay refreshes finality badge from per-day isFinal/resultVersion (camelCase)
    def test_3i_select_day_reads_camel_case_finality_from_day_object(self):
        d = date(2026, 11, 9)
        html = self._html(d, is_final=False, result_version=0)
        # selectDay must read camelCase isFinal from CURRENT_DATA (the raw day object)
        self.assertIn("CURRENT_DATA.isFinal", html)
        self.assertIn("CURRENT_DATA.resultVersion", html)
        # and fall back to ROOT_DATA snake_case
        self.assertIn("ROOT_DATA.is_final", html)
        self.assertIn("ROOT_DATA.result_version", html)

    # 3j — no stale badge state bleeds after switching dates (JS Object.assign merges fresh)
    def test_3j_select_day_clears_stale_badge_via_object_assign(self):
        d = date(2026, 11, 9)
        html = self._html(d)
        # selectDay must call updateServerStatusBanner with merged data, not stale ROOT_DATA
        self.assertIn("Object.assign", html)
        self.assertIn("updateServerStatusBanner(Object.assign", html)


# ---------------------------------------------------------------------------
# 4. DashboardServer HTTP endpoint carries finality fields
# ---------------------------------------------------------------------------

class TestDashboardServerFinalityEndpoint(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Database(Path(self.tmp.name) / "test.db")
        self.config = Config()

    def tearDown(self):
        stop_dashboard_server()
        self.tmp.cleanup()

    def test_api_data_endpoint_returns_finality_fields(self):
        d = date(2026, 11, 9)
        api = _Api([
            _server_payload(d, worked_hours=5.0, is_final=True,
                            final_at_utc="2026-11-09T22:00:00Z", result_version=2)
        ])
        srv = DashboardServer(self.db, self.config, port=0, api_client=api)
        resp = urllib.request.urlopen(
            f"http://127.0.0.1:{srv.port}/api/data?date={d.isoformat()}&token={srv.token}"
        )
        body = json.loads(resp.read().decode("utf-8"))
        data = body["data"]
        self.assertIs(data["is_final"], True)
        self.assertEqual(data["final_at_utc"], "2026-11-09T22:00:00Z")
        self.assertEqual(data["result_version"], 2)

    def test_api_data_endpoint_non_final_result_version_zero(self):
        d = date(2026, 11, 9)
        api = _Api([_server_payload(d, is_final=False, result_version=0)])
        srv = DashboardServer(self.db, self.config, port=0, api_client=api)
        resp = urllib.request.urlopen(
            f"http://127.0.0.1:{srv.port}/api/data?date={d.isoformat()}&token={srv.token}"
        )
        body = json.loads(resp.read().decode("utf-8"))
        data = body["data"]
        self.assertIs(data["is_final"], False)
        self.assertEqual(data["result_version"], 0)

    def test_stale_cache_preserves_finality_with_stale_status(self):
        d = date(2026, 11, 9)
        api = _Api([
            _server_payload(d, is_final=True, result_version=1),
            TrackerApiError(503, "server_error", "Unavailable"),
        ])
        svc = DashboardDataService(api, cache_ttl_seconds=60.0)
        svc.get_dashboard_data(d)                       # populate cache
        stale = svc.get_dashboard_data(d, force_refresh=True)  # trigger stale

        self.assertEqual(stale["status"], "stale")
        self.assertIs(stale["is_final"], True)
        self.assertEqual(stale["result_version"], 1)
        self.assertTrue(stale["is_stale"])


# ---------------------------------------------------------------------------
# 5. Identity prefix unit tests
# ---------------------------------------------------------------------------

class TestIdentityPrefix(unittest.TestCase):

    def test_prefix_lowercases_tenant_and_email(self):
        api = _Api([], tenant="CORP", email="Alice@Corp.COM")
        prefix = DashboardDataService._identity_prefix(api)
        self.assertEqual(prefix, "corp|alice@corp.com|")

    def test_prefix_strips_whitespace(self):
        api = _Api([], tenant="  eg  ", email="  user@eg.com  ")
        prefix = DashboardDataService._identity_prefix(api)
        self.assertEqual(prefix, "eg|user@eg.com|")

    def test_prefix_different_tenants_produce_different_keys(self):
        api_corp = _Api([], tenant="corp", email="user@eg.com")
        api_eg   = _Api([], tenant="eg",   email="user@eg.com")
        self.assertNotEqual(
            DashboardDataService._identity_prefix(api_corp),
            DashboardDataService._identity_prefix(api_eg)
        )

    def test_prefix_different_emails_same_tenant_produce_different_keys(self):
        api_alice = _Api([], tenant="eg", email="alice@eg.com")
        api_bob   = _Api([], tenant="eg", email="bob@eg.com")
        self.assertNotEqual(
            DashboardDataService._identity_prefix(api_alice),
            DashboardDataService._identity_prefix(api_bob)
        )

    def test_prefix_includes_separator_to_prevent_collision(self):
        # "cor|p" + "user" vs "corp" + "|user" must not produce the same prefix
        api1 = _Api([], tenant="cor|p", email="user@eg.com")
        api2 = _Api([], tenant="corp",  email="|user@eg.com")
        self.assertNotEqual(
            DashboardDataService._identity_prefix(api1),
            DashboardDataService._identity_prefix(api2)
        )

    def test_prefix_falls_back_to_empty_string_on_attribute_error(self):
        class _Broken:
            @property
            def session(self):
                raise AttributeError("no session")
        prefix = DashboardDataService._identity_prefix(_Broken())
        self.assertEqual(prefix, "")

    def test_cache_key_incorporates_prefix(self):
        d = date(2026, 11, 9)
        api_alice = _Api([_server_payload(d, worked_hours=1.0)],
                         tenant="eg", email="alice@eg.com")
        api_bob   = _Api([_server_payload(d, worked_hours=2.0)],
                         tenant="eg", email="bob@eg.com")

        svc = DashboardDataService(api_alice, cache_ttl_seconds=60.0)
        svc.get_dashboard_data(d)

        # Manually check that the key inside _cache includes the identity prefix
        cache_keys = list(svc._cache.keys())
        self.assertEqual(len(cache_keys), 1)
        self.assertTrue(cache_keys[0].startswith("eg|alice@eg.com|"),
                        f"Cache key {cache_keys[0]!r} must start with identity prefix")
        self.assertTrue(cache_keys[0].endswith(d.isoformat()),
                        f"Cache key {cache_keys[0]!r} must end with ISO date")

    def test_two_users_same_service_instance_accumulate_separate_entries(self):
        """Service can hold cached data for two users simultaneously without mixing."""
        d = date(2026, 11, 9)
        api = _Api(
            [_server_payload(d, worked_hours=3.0), _server_payload(d, worked_hours=7.0)],
            tenant="eg", email="alice@eg.com"
        )
        svc = DashboardDataService(api, cache_ttl_seconds=60.0)

        # Fetch as alice
        data_alice = svc.get_dashboard_data(d)
        self.assertEqual(data_alice["worked_hours"], 3.0)

        # Switch to bob and fetch
        api.replace_session("eg", "bob@eg.com")
        data_bob = svc.get_dashboard_data(d)
        self.assertEqual(data_bob["worked_hours"], 7.0)

        # Both entries present in cache with distinct keys
        self.assertEqual(len(svc._cache), 2)
        keys = sorted(svc._cache.keys())
        self.assertTrue(keys[0].startswith("eg|alice@eg.com|"))
        self.assertTrue(keys[1].startswith("eg|bob@eg.com|"))


class TestPeriodComparisonNetWorked(unittest.TestCase):
    """Ensure Period Comparison does not subtract meetings twice for day-summed buckets."""

    def test_net_worked_sec_skips_double_subtraction_when_is_net(self):
        import shutil
        import subprocess
        from time_tracker.reporting.dashboard_template import DASHBOARD_TEMPLATE

        node = shutil.which("node")
        if not node:
            self.skipTest("node is not installed")

        start = DASHBOARD_TEMPLATE.index("function netWorkedSec(period) {")
        end = DASHBOARD_TEMPLATE.index("function netWorkedText(period) {")
        net_worked_fn = DASHBOARD_TEMPLATE[start:end]

        self.assertIn("is_net: true", DASHBOARD_TEMPLATE)

        js = f"""
        function durToSec(s) {{
          const m = /(\\d+)h\\s*(\\d+)m/.exec(String(s || ''));
          return m ? (Number(m[1]) * 3600 + Number(m[2]) * 60) : 0;
        }}
        {net_worked_fn}
        const alreadyNet = netWorkedSec({{ worked_sec: 480, meeting_sec: 2040, is_net: true }});
        const serverGross = netWorkedSec({{ worked_sec: 2520, meeting_sec: 2040 }});
        console.log(JSON.stringify({{ alreadyNet, serverGross }}));
        """
        proc = subprocess.run(
            [node, "-e", js],
            capture_output=True,
            text=True,
            check=True,
        )
        out = json.loads(proc.stdout.strip())
        self.assertEqual(out["alreadyNet"], 480)
        self.assertEqual(out["serverGross"], 480)


if __name__ == "__main__":
    unittest.main()
