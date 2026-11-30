"""Interactive Visual Dashboard for TimeTracker.

Provides rich visual representations of official TTS Server-computed metrics:
  1. Summary Dashboard View with:
     - 14-day history volume bar chart
     - Period Comparison (Week / Month / Year)
     - Top Applications horizontal progress bars with durations & percentages
     - Hourly stacked bar chart (hours 0..23: Work vs Meeting vs Break vs Overtime)
     - KPI cards (Worked, Overtime, Meeting, Break) + Server target/progress
     - Project Breakdowns
     - Detailed Sessions & Activity Log
  2. Horizontal Interactive Timeline View (Gantt-style activity & app streams)
  3. Official TTS Server Detail View (/api/official)

All official dashboard metrics, summaries, targets, project statistics, and
historical data are retrieved from the TTS Server as the Single Source of Truth.
"""

from __future__ import annotations

import copy
import http.server
import json
import logging
import os
import secrets
import socketserver
import tempfile
import threading
import time as _time
import urllib.parse
import webbrowser
from dataclasses import dataclass
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from time_tracker.system.tts_api import TrackerApiClient

from time_tracker.core.config import Config, get_app_dir, resolve_writable_dir
from time_tracker.core.database import Database
from time_tracker.system.tts_api import (
    TimelineSegment,
    TrackerApiError,
    TrackerClientDashboard,
    TrackerReauthenticationRequired,
    parse_tracker_client_dashboard,
)

logger = logging.getLogger(__name__)


def get_dashboard_html_path() -> Path:
    """Return path for the local visual dashboard HTML file.

    Checks user Documents first, but falls back gracefully to AppData or Temp
    if Documents is restricted by enterprise Group Policy, offline network redirection,
    or insufficient write permissions.
    """
    candidates = [
        Path.home() / "Documents" / "TimeTracker",
        get_app_dir() / "Dashboard",
        Path(tempfile.gettempdir()) / "TimeTracker",
    ]
    fallback = Path(tempfile.gettempdir()) / "TimeTracker"
    directory = resolve_writable_dir(candidates, fallback)
    return directory / "Dashboard.html"


# ---------------------------------------------------------------------------
# Server-Driven Dashboard Data Layer
# ---------------------------------------------------------------------------

# Colours for the app-track blocks (cycle through for distinct applications).
_APP_COLOURS = [
    "#6366f1", "#ec4899", "#14b8a6", "#f97316", "#8b5cf6",
    "#06b6d4", "#84cc16", "#f59e0b", "#ef4444", "#10b981",
]


def _timeline_window_from_segments(
    segments: tuple[TimelineSegment, ...],
    target_date: date,
) -> dict[str, Any] | None:
    """Derive a timeline_window dict from the segment bounds.

    Pads 30 minutes before the first and after the last segment so the ruler
    has breathing room. Falls back to None when there are no segments.
    """
    if not segments:
        return None

    all_starts = [s.started_ts for s in segments if s.started_ts > 0]
    all_ends = [s.ended_ts for s in segments if s.ended_ts > 0]
    if not all_starts or not all_ends:
        return None

    PAD = 1800  # 30 minutes padding
    win_start = min(all_starts) - PAD
    win_end = max(all_ends) + PAD

    def _fmt_hm(ts: int) -> str:
        try:
            return datetime.fromtimestamp(ts).strftime("%H:%M")
        except (OSError, OverflowError, ValueError):
            return ""

    return {
        "start_ts": win_start,
        "end_ts": win_end,
        "start_label": _fmt_hm(win_start),
        "end_label": _fmt_hm(win_end),
        "date": target_date.isoformat(),
    }


def _build_blocks_from_timeline(
    segments: tuple[TimelineSegment, ...],
    timeline_window: dict[str, Any] | None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Convert server TimelineSegments into ``status_blocks`` and ``app_blocks``.

    Returns ``(status_blocks, app_blocks)``.  Both lists contain dicts that
    the JS ``renderTimeline()`` function already knows how to render:

    ``status_blocks``  — one entry per segment, type drives CSS class
        ``block-worked | block-idle | block-meeting | block-overtime | block-break | block-unknown``

    ``app_blocks``     — one entry per segment that carries an application
        name, coloured by application so the same app always gets the same
        colour within a day.

    ``timeline_window`` is used to compute ``start_pct`` / ``width_pct``
    (percentages across the ruler).  When it is absent every segment is still
    included but positioned at 0 % with a placeholder width so they are not
    silently lost.
    """
    if not segments:
        return [], []

    win_start: int = int((timeline_window or {}).get("start_ts") or 0)
    win_end: int = int((timeline_window or {}).get("end_ts") or 0)
    win_span: int = max(1, win_end - win_start)

    def _pct(ts: int) -> float:
        if win_start == 0:
            return 0.0
        return max(0.0, min(100.0, (ts - win_start) / win_span * 100.0))

    def _fmt(ts: int) -> str:
        try:
            return datetime.fromtimestamp(ts).strftime("%H:%M")
        except (OSError, OverflowError, ValueError):
            return "--:--"

    status_blocks: list[dict[str, Any]] = []
    app_blocks: list[dict[str, Any]] = []
    app_colour_index: dict[str, str] = {}

    for seg in sorted(segments, key=lambda s: s.started_ts):
        start_pct = _pct(seg.started_ts)
        end_pct = _pct(seg.ended_ts)
        width_pct = max(0.2, end_pct - start_pct)   # min 0.2 % so the block is visible
        duration_sec = max(0, seg.ended_ts - seg.started_ts)

        # Human label for the tooltip (type + optional app name)
        type_label = seg.segment_type.capitalize()
        if seg.application:
            label = f"{type_label} — {seg.application}"
        else:
            label = type_label

        status_blocks.append({
            "type": seg.segment_type,          # drives CSS class block-{type}
            "start_pct": round(start_pct, 3),
            "width_pct": round(width_pct, 3),
            "start_time": _fmt(seg.started_ts),
            "end_time": _fmt(seg.ended_ts),
            "duration_sec": duration_sec,
            "label": label,
            "note": seg.note or "",
            "app": seg.application or "",
        })

        if seg.application and seg.segment_type not in ("idle",):
            app_name = seg.application
            if app_name not in app_colour_index:
                idx = len(app_colour_index) % len(_APP_COLOURS)
                app_colour_index[app_name] = _APP_COLOURS[idx]
            app_blocks.append({
                "app": app_name,
                "color": app_colour_index[app_name],
                "start_pct": round(start_pct, 3),
                "width_pct": round(width_pct, 3),
                "start_time": _fmt(seg.started_ts),
                "end_time": _fmt(seg.ended_ts),
                "duration_sec": duration_sec,
            })

    return status_blocks, app_blocks


def _empty_day_payload(target_date: date) -> dict[str, Any]:
    """Return an empty, non-authoritative placeholder day structure."""
    date_str = target_date.strftime("%Y-%m-%d")
    return {
        "date_str": date_str,
        "date_display": target_date.strftime("%A, %B %d, %Y"),
        "day_name": target_date.strftime("%a"),
        "has_activity": False,
        "worked_hours": 0.0,
        "worked_formatted": "0h 00m",
        "overtime_hours": 0.0,
        "overtime_formatted": "0h 00m",
        "meeting_hours": 0.0,
        "meeting_formatted": "0h 00m",
        "unclassified_meeting_hours": 0.0,
        "unclassified_meeting_formatted": "0h 00m",
        "break_hours": 0.0,
        "break_formatted": "0h 00m",
        "remaining_hours": 0.0,
        "remaining_formatted": "0h 00m",
        "target_hours": 0.0,
        "progress_pct": 0.0,
        "first_activity": "-",
        "last_activity": "-",
        "total_events": 0,
        "app_usage": [],
        "app_colors": {},
        "hourly": [
            {
                "hour": h,
                "label": f"{h:02d}:00",
                "worked_min": 0.0,
                "meeting_min": 0.0,
                "overtime_min": 0.0,
                "break_min": 0.0,
                "total_min": 0.0,
            }
            for h in range(24)
        ],
        "status_blocks": [],
        "app_blocks": [],
        "timeline_window": None,
        "history_14": [],
        "sessions": [],
        "activity_log": [],
        "is_summarized": False,
        "projects": [],
        "config": {},
    }


def build_unavailable_dashboard_data(
    target_date: date | None = None,
    *,
    status: str = "unavailable",
    error_code: str = "official_dashboard_unavailable",
    error_message: str = "TTS Server dashboard data is unavailable.",
) -> dict[str, Any]:
    """Build an explicit unavailable/error dashboard state without local DB fallback."""
    d = target_date or date.today()
    day = _empty_day_payload(d)
    key = day["date_str"]
    payload = dict(day)
    payload["selected_date"] = key
    payload["available_dates"] = [key]
    payload["days"] = {key: day}
    payload["comparison"] = {}
    payload["time_zone_id"] = None
    payload["status"] = status
    payload["source"] = "none"
    payload["is_stale"] = False
    payload["fetched_at_utc"] = None
    payload["error_code"] = error_code
    payload["error_message"] = error_message
    return payload


def _optional_bool_from_payload(value: object) -> bool | None:
    """Coerce a raw payload value to bool | None, discarding non-boolean types."""
    if value is None:
        return None
    if isinstance(value, bool):
        return value
    return None


def _normalize_server_dashboard_payload(
    dto: TrackerClientDashboard,
    *,
    fetched_at_utc: str,
) -> dict[str, Any]:
    """Map a validated TrackerClientDashboard DTO into the unified Dashboard model."""
    raw = copy.deepcopy(dto.payload)
    selected_date = dto.selected_date
    days = raw.get("days") if isinstance(raw.get("days"), dict) else {}
    current_day = days.get(selected_date) if isinstance(days.get(selected_date), dict) else {}

    parsed_selected = date.fromisoformat(selected_date)
    fallback_shape = _empty_day_payload(parsed_selected)
    for k, v in fallback_shape.items():
        if k not in raw:
            raw[k] = current_day.get(k, v) if current_day else v

    raw["selected_date"] = selected_date
    raw["available_dates"] = list(dto.available_dates) if dto.available_dates else sorted(days.keys(), reverse=True)
    raw["days"] = days
    raw["comparison"] = dto.comparison
    raw["time_zone_id"] = dto.time_zone_id
    raw["status"] = "ok"
    raw["source"] = "tts-server"
    raw["is_stale"] = False
    raw["fetched_at_utc"] = fetched_at_utc
    raw["error_code"] = None
    raw["error_message"] = None

    # Expose finality fields from the selected day's payload so the main
    # Dashboard UI can show the result state without an extra /api/official call.
    selected_day = days.get(selected_date, {}) or {}
    raw["is_final"] = _optional_bool_from_payload(selected_day.get("isFinal") if "isFinal" in selected_day else raw.get("isFinal"))
    raw["final_at_utc"] = selected_day.get("finalAtUtc") or raw.get("finalAtUtc")
    raw["result_version"] = selected_day.get("resultVersion") if selected_day.get("resultVersion") is not None else raw.get("resultVersion")

    return raw


@dataclass
class _CachedDashboardSnapshot:
    payload: dict[str, Any]
    fetched_monotonic: float
    fetched_at_utc: str


class DashboardDataService:
    """Server-driven Dashboard data service with explicit stale-cache handling.

    Retrieves official dashboard metrics exclusively from the TTS Server
    (``GET /api/Attendance/tracker/dashboard/client``). Never calculates or
    reconstructs official metrics from the client's local SQLite database.
    """

    def __init__(
        self,
        api_client: TrackerApiClient | None = None,
        *,
        cache_ttl_seconds: float = 15.0,
    ) -> None:
        self._api_client = api_client
        self.cache_ttl_seconds = float(cache_ttl_seconds)
        self._cache: dict[str, _CachedDashboardSnapshot] = {}
        self._cache_lock = threading.Lock()
        self._fetch_lock = threading.Lock()

    @property
    def api_client(self) -> TrackerApiClient | None:
        return self._api_client

    @api_client.setter
    def api_client(self, value: TrackerApiClient | None) -> None:
        with self._cache_lock:
            if value is not self._api_client:
                self._cache.clear()
            self._api_client = value

    def clear_cache(self) -> None:
        with self._cache_lock:
            self._cache.clear()

    @staticmethod
    def _identity_prefix(client: "TrackerApiClient") -> str:
        """Return a stable tenant+user key to namespace per-identity cache entries.

        Uses ``tenant`` and ``email`` from the client's current session profile
        so that switching the active account or tenant always produces a different
        key, even when the same ``TrackerApiClient`` object is reused.
        """
        try:
            profile = client.session.profile
            return f"{profile.tenant.strip().lower()}|{profile.email.strip().lower()}|"
        except Exception:
            return ""

    def get_dashboard_data(
        self,
        target_date: date | None = None,
        *,
        force_refresh: bool = False,
        time_zone_id: str | None = None,
    ) -> dict[str, Any]:
        d = target_date or date.today()

        client = self._api_client
        if client is None:
            return build_unavailable_dashboard_data(
                d,
                status="unauthenticated",
                error_code="official_dashboard_unavailable",
                error_message="TTS Server authentication is unavailable. Sign in to view dashboard metrics.",
            )

        # Include tenant+user identity in the cache key so that switching the
        # active account or tenant never surfaces a previous user's cached data,
        # even if the same TrackerApiClient object is reused with replace_session().
        key = self._identity_prefix(client) + d.isoformat()

        now_mono = _time.monotonic()
        if not force_refresh:
            with self._cache_lock:
                cached = self._cache.get(key)
                if cached is not None and (now_mono - cached.fetched_monotonic) < self.cache_ttl_seconds:
                    return copy.deepcopy(cached.payload)

        with self._fetch_lock:
            now_mono = _time.monotonic()
            if not force_refresh:
                with self._cache_lock:
                    cached = self._cache.get(key)
                    if cached is not None and (now_mono - cached.fetched_monotonic) < self.cache_ttl_seconds:
                        return copy.deepcopy(cached.payload)

            try:
                raw_result = client.get_client_dashboard(
                    target_date=d,
                    time_zone_id=time_zone_id,
                )
                dto = (
                    raw_result
                    if isinstance(raw_result, TrackerClientDashboard)
                    else parse_tracker_client_dashboard(raw_result)
                )
                fetched_at_utc = (
                    datetime.now(timezone.utc)
                    .isoformat(timespec="seconds")
                    .replace("+00:00", "Z")
                )
                normalized = _normalize_server_dashboard_payload(
                    dto,
                    fetched_at_utc=fetched_at_utc,
                )
                with self._cache_lock:
                    self._cache[key] = _CachedDashboardSnapshot(
                        payload=copy.deepcopy(normalized),
                        fetched_monotonic=_time.monotonic(),
                        fetched_at_utc=fetched_at_utc,
                    )
                return normalized
            except Exception as exc:
                if isinstance(exc, TrackerReauthenticationRequired):
                    status = "unauthenticated"
                    code = "reauthentication_required"
                elif isinstance(exc, TrackerApiError):
                    status = "unauthenticated" if exc.status_code == 401 else "unavailable"
                    code = exc.code
                else:
                    status = "unavailable"
                    code = "official_dashboard_error"

                logger.warning("TTS Server dashboard fetch failed (%s): %s", code, exc)

                with self._cache_lock:
                    cached = self._cache.get(key)
                    if cached is not None and not isinstance(exc, TrackerReauthenticationRequired):
                        stale_payload = copy.deepcopy(cached.payload)
                        stale_payload["status"] = "stale"
                        stale_payload["source"] = "tts-server-cache"
                        stale_payload["is_stale"] = True
                        stale_payload["error_code"] = code
                        stale_payload["error_message"] = str(exc)
                        return stale_payload

                return build_unavailable_dashboard_data(
                    d,
                    status=status,
                    error_code=code,
                    error_message=str(exc),
                )


def build_dashboard_data(
    db: Database | None = None,
    config: Config | None = None,
    target_date: date | None = None,
    *,
    api_client: TrackerApiClient | None = None,
    time_zone_id: str | None = None,
) -> dict[str, Any]:
    """Retrieve the Server-authoritative dashboard payload via DashboardDataService.

    ``db`` and ``config`` are accepted for call-site compatibility only and are
    never used to compute or reconstruct official dashboard metrics.
    """
    _ = (db, config)
    return DashboardDataService(api_client).get_dashboard_data(
        target_date=target_date,
        force_refresh=True,
        time_zone_id=time_zone_id,
    )


def generate_dashboard_html(
    data: dict[str, Any],
    server_port: int | None = None,
    server_token: str | None = None,
) -> str:
    """Generate the complete self-contained HTML page string."""
    # Escape "</" so a note or project name containing "</script>" cannot close
    # the payload script block (B22). User text is rendered with textContent.
    data_json = json.dumps(data).replace("</", "<\\/")
    server_port_js = server_port if server_port is not None else "null"
    server_token_js = server_token or ""

    html = f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<meta http-equiv="Referrer-Policy" content="no-referrer">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; script-src 'unsafe-inline'; script-src-elem 'unsafe-inline'; script-src-attr 'none'; style-src 'unsafe-inline'; img-src data:; connect-src http://127.0.0.1:* http://localhost:*; font-src data:">
<title>BUSSMA_TTS — Time Tracking System | Bussma</title>
<style>
  :root {{
    --bg-primary: #0f172a;
    --bg-secondary: #1e293b;
    --bg-card: #1e293b;
    --bg-card-hover: #334155;
    --border-color: #334155;
    --text-primary: #f8fafc;
    --text-secondary: #94a3b8;
    --accent-work: #10b981;
    --accent-meeting: #ef4444;
    --accent-overtime: #3b82f6;
    --accent-break: #f59e0b;
    --accent-idle: #64748b;
    --accent-blue: #0284c7;
    --radius: 10px;
    --font: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Helvetica, Arial, sans-serif;
  }}

  * {{ box-sizing: border-box; margin: 0; padding: 0; }}
  body {{
    background-color: var(--bg-primary);
    color: var(--text-primary);
    font-family: var(--font);
    line-height: 1.5;
    padding: 24px;
  }}

  .container {{
    max-width: 1400px;
    margin: 0 auto;
  }}

  /* Top Navigation Bar */
  header {{
    display: flex;
    justify-content: space-between;
    align-items: center;
    background: var(--bg-secondary);
    padding: 16px 24px;
    border-radius: var(--radius);
    border: 1px solid var(--border-color);
    margin-bottom: 20px;
    flex-wrap: wrap;
    gap: 16px;
  }}

  .logo-title {{
    display: flex;
    align-items: center;
    gap: 12px;
  }}
  .logo-badge {{
    width: 38px;
    height: 38px;
    background: linear-gradient(135deg, #10b981, #3b82f6);
    border-radius: 8px;
    display: flex;
    align-items: center;
    justify-content: center;
    font-size: 20px;
    font-weight: bold;
    color: white;
  }}
  .title-group h1 {{
    font-size: 20px;
    font-weight: 700;
  }}
  .title-group p {{
    font-size: 13px;
    color: var(--text-secondary);
  }}

  .nav-controls {{
    display: flex;
    align-items: center;
    gap: 12px;
  }}
  .btn {{
    background: #334155;
    color: var(--text-primary);
    border: 1px solid #475569;
    padding: 8px 14px;
    border-radius: 6px;
    cursor: pointer;
    font-size: 13px;
    font-weight: 500;
    transition: all 0.2s;
    text-decoration: none;
    display: inline-flex;
    align-items: center;
    gap: 6px;
  }}
  .btn:hover {{
    background: #475569;
    color: white;
  }}
  .btn-primary {{
    background: var(--accent-blue);
    border-color: var(--accent-blue);
  }}
  .btn-primary:hover {{
    background: #0369a1;
  }}
  .current-date-badge {{
    background: #0f172a;
    padding: 8px 16px;
    border-radius: 6px;
    font-weight: 600;
    font-size: 14px;
    border: 1px solid var(--border-color);
  }}

  /* Day Filter Controls */
  .day-filter-bar {{
    display: inline-flex;
    align-items: center;
    background: #0f172a;
    padding: 4px 8px;
    border-radius: 8px;
    border: 1px solid var(--border-color);
    gap: 8px;
    flex-wrap: wrap;
  }}
  .day-filter-label {{
    font-size: 13px;
    font-weight: 600;
    color: var(--text-secondary);
    display: flex;
    align-items: center;
    gap: 4px;
    padding-left: 4px;
  }}
  .filter-arrow-btn {{
    background: #334155;
    color: #f8fafc;
    border: 1px solid #475569;
    border-radius: 4px;
    padding: 6px 10px;
    cursor: pointer;
    font-size: 12px;
    line-height: 1;
    transition: all 0.2s;
  }}
  .filter-arrow-btn:hover {{
    background: var(--accent-blue);
    border-color: var(--accent-blue);
  }}
  .date-picker-input {{
    background: #1e293b;
    border: 1px solid #475569;
    color: #f8fafc;
    padding: 6px 10px;
    border-radius: 6px;
    font-size: 13px;
    font-family: inherit;
    outline: none;
    cursor: pointer;
  }}
  .date-picker-input:focus {{
    border-color: var(--accent-blue);
  }}
  .date-dropdown {{
    background: #1e293b;
    border: 1px solid #475569;
    color: #f8fafc;
    padding: 6px 10px;
    border-radius: 6px;
    font-size: 13px;
    font-family: inherit;
    outline: none;
    cursor: pointer;
    max-width: 240px;
  }}
  .date-dropdown:focus {{
    border-color: var(--accent-blue);
  }}
  .btn-today {{
    background: #1e293b;
    border: 1px solid #475569;
    color: #38bdf8;
    font-weight: 600;
  }}
  .btn-today:hover {{
    background: #0284c7;
    color: #ffffff;
  }}
  .history-col {{
    cursor: pointer;
  }}
  .history-col:hover .bar-fill {{
    filter: brightness(1.3);
  }}

  /* View Tabs */
  .view-tabs {{
    display: flex;
    gap: 8px;
    margin-bottom: 20px;
  }}
  .tab-btn {{
    background: var(--bg-secondary);
    border: 1px solid var(--border-color);
    color: var(--text-secondary);
    padding: 10px 20px;
    border-radius: var(--radius);
    cursor: pointer;
    font-size: 14px;
    font-weight: 600;
    transition: all 0.2s;
  }}
  .tab-btn.active {{
    background: var(--accent-blue);
    color: white;
    border-color: var(--accent-blue);
  }}

  /* 14-day history bar */
  .history-card {{
    background: var(--bg-secondary);
    border: 1px solid var(--border-color);
    border-radius: var(--radius);
    padding: 16px 20px;
    margin-bottom: 20px;
  }}
  .history-header {{
    display: flex;
    justify-content: space-between;
    margin-bottom: 12px;
    font-size: 13px;
    color: var(--text-secondary);
  }}
  .history-bars {{
    display: flex;
    align-items: flex-end;
    gap: 8px;
    height: 70px;
  }}
  .history-col {{
    flex: 1;
    display: flex;
    flex-direction: column;
    align-items: center;
    gap: 4px;
    height: 100%;
    justify-content: flex-end;
    position: relative;
  }}
  .bar-fill {{
    width: 100%;
    min-height: 4px;
    border-radius: 4px 4px 0 0;
    background: #475569;
    transition: height 0.3s ease;
  }}
  .history-col.active-day .bar-fill {{
    background: linear-gradient(180deg, #38bdf8, #0284c7);
  }}
  .history-col:hover .bar-fill {{
    background: #94a3b8;
  }}
  .day-label {{
    font-size: 11px;
    color: var(--text-secondary);
  }}

  /* Metric KPI Cards */
  .kpi-grid {{
    display: grid;
    grid-template-columns: repeat(auto-fit, minmax(200px, 1fr));
    gap: 16px;
    margin-bottom: 24px;
  }}
  .kpi-card {{
    background: var(--bg-secondary);
    border: 1px solid var(--border-color);
    border-radius: var(--radius);
    padding: 18px;
    position: relative;
    overflow: hidden;
  }}
  .kpi-card::before {{
    content: '';
    position: absolute;
    top: 0; left: 0; right: 0;
    height: 4px;
  }}
  .kpi-worked::before {{ background: var(--accent-work); }}
  .kpi-ot::before {{ background: var(--accent-overtime); }}
  .kpi-meeting::before {{ background: var(--accent-meeting); }}
  .kpi-break::before {{ background: var(--accent-break); }}

  .kpi-title {{
    font-size: 12px;
    text-transform: uppercase;
    letter-spacing: 0.5px;
    color: var(--text-secondary);
    margin-bottom: 6px;
  }}
  .kpi-val {{
    font-size: 26px;
    font-weight: 700;
    color: var(--text-primary);
  }}
  .kpi-sub {{
    font-size: 12px;
    color: var(--text-secondary);
    margin-top: 4px;
  }}

  /* Main Grid */
  .content-grid {{
    display: grid;
    grid-template-columns: 1fr 1fr;
    gap: 20px;
    margin-bottom: 24px;
  }}
  @media (max-width: 1024px) {{
    .content-grid {{ grid-template-columns: 1fr; }}
  }}

  .card {{
    background: var(--bg-secondary);
    border: 1px solid var(--border-color);
    border-radius: var(--radius);
    padding: 20px;
  }}
  .card-title {{
    font-size: 16px;
    font-weight: 600;
    margin-bottom: 16px;
    display: flex;
    justify-content: space-between;
    align-items: center;
  }}

  /* Applications List (like ActivityWatch) */
  .app-item {{
    display: flex;
    flex-direction: column;
    margin-bottom: 14px;
  }}
  .app-header {{
    display: flex;
    justify-content: space-between;
    font-size: 13px;
    margin-bottom: 6px;
  }}
  .app-name {{
    font-weight: 600;
    display: flex;
    align-items: center;
    gap: 8px;
  }}
  .app-dot {{
    width: 10px;
    height: 10px;
    border-radius: 50%;
    display: inline-block;
  }}
  .app-bar-bg {{
    background: #334155;
    height: 10px;
    border-radius: 5px;
    overflow: hidden;
  }}
  .app-bar-fill {{
    height: 100%;
    border-radius: 5px;
    transition: width 0.5s ease;
  }}

  /* Hourly Stacked Chart */
  .hourly-chart-container {{
    display: flex;
    align-items: flex-end;
    gap: 6px;
    height: 220px;
    padding-top: 20px;
  }}
  .hour-col {{
    flex: 1;
    display: flex;
    flex-direction: column;
    align-items: center;
    height: 100%;
    justify-content: flex-end;
    position: relative;
  }}
  .hour-stack {{
    width: 100%;
    display: flex;
    flex-direction: column-reverse;
    border-radius: 4px 4px 0 0;
    overflow: hidden;
  }}
  .segment-work {{ background: var(--accent-work); }}
  .segment-meeting {{ background: var(--accent-meeting); }}
  .segment-ot {{ background: var(--accent-overtime); }}
  .segment-break {{ background: var(--accent-break); }}
  .hour-label {{
    font-size: 10px;
    color: var(--text-secondary);
    margin-top: 6px;
    text-align: center;
  }}

  /* Timeline View (ActivityWatch style) */
  .timeline-container {{
    background: var(--bg-secondary);
    border: 1px solid var(--border-color);
    border-radius: var(--radius);
    padding: 24px;
    overflow-x: auto;
  }}
  .timeline-ruler {{
    display: flex;
    height: 26px;
    border-bottom: 1px solid #475569;
    padding-bottom: 8px;
    margin-bottom: 14px;
    position: relative;
    font-size: 11px;
    color: var(--text-secondary);
  }}
  .timeline-ruler-hour {{
    position: absolute;
    top: 0;
    white-space: nowrap;
  }}
  .timeline-ruler-hour::after {{
    content: '';
    position: absolute;
    left: 0;
    bottom: -8px;
    width: 1px;
    height: 6px;
    background: #475569;
  }}

  .timeline-track-title {{
    font-size: 13px;
    font-weight: 600;
    color: var(--text-secondary);
    margin-bottom: 8px;
    text-transform: uppercase;
    letter-spacing: 0.5px;
  }}
  .timeline-track {{
    position: relative;
    height: 38px;
    background: #0f172a;
    border-radius: 6px;
    border: 1px solid #334155;
    margin-bottom: 20px;
    overflow: hidden;
  }}
  .timeline-block {{
    position: absolute;
    height: 100%;
    border-radius: 4px;
    cursor: pointer;
    transition: opacity 0.2s;
    display: flex;
    align-items: center;
    padding: 0 6px;
    font-size: 11px;
    font-weight: 600;
    white-space: nowrap;
    overflow: hidden;
    text-overflow: ellipsis;
  }}
  .timeline-block:hover {{
    opacity: 0.85;
    z-index: 10;
    outline: 2px solid white;
  }}
  .block-worked {{ background: var(--accent-work); color: #022c22; }}
  .block-meeting {{ background: var(--accent-meeting); color: white; }}
  .block-overtime {{ background: var(--accent-overtime); color: white; }}
  .block-break {{ background: var(--accent-break); color: #451a03; }}
  .block-idle_activity {{ background: var(--accent-idle); color: white; }}

  /* Sessions Table */
  .sessions-table {{
    width: 100%;
    border-collapse: collapse;
    font-size: 13px;
  }}
  .sessions-table th {{
    text-align: left;
    padding: 10px;
    border-bottom: 1px solid var(--border-color);
    color: var(--text-secondary);
    font-weight: 600;
  }}
  .sessions-table td {{
    padding: 10px;
    border-bottom: 1px solid #334155;
  }}
  .badge {{
    padding: 2px 8px;
    border-radius: 4px;
    font-size: 11px;
    font-weight: 600;
    display: inline-block;
  }}
  .badge-work {{ background: rgba(16, 185, 129, 0.2); color: #6ee7b7; border: 1px solid rgba(16, 185, 129, 0.4); }}
  .badge-meeting {{ background: rgba(139, 92, 246, 0.2); color: #c4b5fd; border: 1px solid rgba(139, 92, 246, 0.4); }}
  .badge-overtime {{ background: rgba(59, 130, 246, 0.2); color: #93c5fd; border: 1px solid rgba(59, 130, 246, 0.4); }}
  .badge-break {{ background: rgba(245, 158, 11, 0.2); color: #fcd34d; border: 1px solid rgba(245, 158, 11, 0.4); }}
  .badge-inactive {{ background: rgba(148, 163, 184, 0.2); color: #cbd5e1; border: 1px solid rgba(148, 163, 184, 0.3); }}

  .log-filters {{
    display: flex;
    gap: 8px;
    align-items: center;
    flex-wrap: wrap;
  }}
  .log-filter-btn {{
    background: #0f172a;
    border: 1px solid #334155;
    color: #94a3b8;
    padding: 5px 12px;
    border-radius: 6px;
    font-size: 11px;
    font-weight: 500;
    cursor: pointer;
    transition: all 0.15s ease-in-out;
  }}
  .log-filter-btn:hover {{
    border-color: #64748b;
    color: #f8fafc;
  }}
  .log-filter-btn.active {{
    background: #0284c7;
    border-color: #38bdf8;
    color: #ffffff;
    font-weight: 600;
  }}

  /* Tooltip */
  #timeline-tooltip {{
    position: fixed;
    background: #020617;
    color: white;
    padding: 8px 12px;
    border-radius: 6px;
    font-size: 12px;
    pointer-events: none;
    display: none;
    z-index: 9999;
    box-shadow: 0 4px 12px rgba(0,0,0,0.5);
    border: 1px solid #475569;
  }}
</style>
</head>
<body>
<script>
// SEC-07: keep the token out of browser history / Referer, but retain it in
// sessionStorage so an F5 / manual reload can re-authenticate the loopback page.
(function () {{
  var params = new URLSearchParams(location.search);
  var qToken = params.get('token');
  if (qToken) {{
    try {{ sessionStorage.setItem('tt_dash_token', qToken); }} catch (e) {{}}
    // The navigation reload sends cookies but cannot send an Authorization
    // header, so keep a loopback-only, Strict cookie for page reloads.
    try {{ document.cookie = 'tt_dash_token=' + encodeURIComponent(qToken) + '; Path=/; SameSite=Strict'; }} catch (e) {{}}
  }}
  if (location.search && location.search.indexOf('token=') !== -1) {{
    try {{ history.replaceState(null, '', location.pathname); }} catch (e) {{}}
  }}
}})();
</script>

<div id="timeline-tooltip"></div>

<div class="container">
  <!-- Top Navigation Header -->
  <header>
    <div class="logo-title">
      <div class="logo-badge">⏱</div>
      <div class="title-group">
        <h1>BUSSMA_TTS — Time Tracking System</h1>
        <p>by Bussma • <a href="https://www.bussma.com" target="_blank" style="color: #38bdf8; text-decoration: none;">www.bussma.com</a> • Official TTS Server Dashboard (Authoritative)</p>
      </div>
    </div>

    <div class="nav-controls">
      <div class="day-filter-bar">
        <span class="day-filter-label">📅 Filter Day / تصفية باليوم:</span>
        <button class="filter-arrow-btn" data-step="-1" title="Previous Day (اليوم السابق)">◀</button>
        <input type="date" id="date-picker-input" class="date-picker-input" title="Choose date / اختر اليوم">
        <select id="date-dropdown" class="date-dropdown" title="Select day / اختر اليوم"></select>
        <button class="filter-arrow-btn" data-step="1" title="Next Day (اليوم التالي)">▶</button>
        <button class="btn btn-today" id="today-btn" title="Jump to Today">Today / اليوم</button>
      </div>
      <div class="current-date-badge" id="date-display">{data['date_display']}</div>
      <button id="live-refresh-btn" class="btn btn-primary" title="تحديث من خادم TTS / Refresh from TTS Server">🔄 Refresh</button>
      <span id="live-status-badge" style="font-size: 11px; color: #4ade80; background: rgba(34, 197, 94, 0.15); border: 1px solid rgba(34, 197, 94, 0.4); padding: 5px 10px; border-radius: 12px; display: inline-flex; align-items: center; gap: 4px;">● TTS Server</span>
      <span id="result-finality-badge" style="font-size: 11px; display: none; padding: 5px 10px; border-radius: 12px; border: 1px solid transparent; align-items: center; gap: 4px;" title="Result finality status from TTS Server"></span>
    </div>
  </header>

  <div id="server-status-banner" style="display:none; margin-bottom: 16px; padding: 12px 16px; border-radius: 10px; font-size: 13px; border: 1px solid rgba(245, 158, 11, 0.45); background: rgba(245, 158, 11, 0.12); color: #fde68a;"></div>

  <!-- View Switcher Tabs -->
  <div class="view-tabs">
    <button class="tab-btn active" id="tab-summary-btn" data-view="summary">📊 Summary Dashboard</button>
    <button class="tab-btn" id="tab-timeline-btn" data-view="timeline">⏱ Work-Window Timeline</button>
    <button class="tab-btn" id="tab-official-btn" data-view="official">🏛 Official TTS Server</button>
  </div>

  <!-- 14-Day History Volume Bar -->
  <div class="history-card">
    <div class="history-header">
      <span>14-Day Activity Trend</span>
      <span id="history-scope-sub">Authoritative TTS Server totals</span>
    </div>
    <div class="history-bars" id="history-bars-container"></div>
  </div>

  <!-- Metric KPI Cards -->
  <div class="kpi-grid">
    <div class="kpi-card kpi-worked">
      <div class="kpi-title">Worked Time</div>
      <div class="kpi-val" id="kpi-val-worked">{data['worked_formatted']}</div>
      <div class="kpi-sub" id="kpi-sub-worked">Authoritative TTS Server total</div>
    </div>
    <div class="kpi-card kpi-ot">
      <div class="kpi-title">Overtime</div>
      <div class="kpi-val" id="kpi-val-ot">{data['overtime_formatted']}</div>
      <div class="kpi-sub" id="kpi-sub-ot">Approved by TTS Server</div>
    </div>
    <div class="kpi-card kpi-meeting">
      <div class="kpi-title">Meetings (in Worked)</div>
      <div class="kpi-val" id="kpi-val-meeting">{data['meeting_formatted']}</div>
      <div class="kpi-sub" id="kpi-sub-meeting">Confirmed meetings (included in Worked)</div>
    </div>
    <div class="kpi-card kpi-break">
      <div class="kpi-title">Break / Idle</div>
      <div class="kpi-val" id="kpi-val-break">{data['break_formatted']}</div>
      <div class="kpi-sub" id="kpi-sub-break">Server-calculated breaks & gaps</div>
    </div>
  </div>

  <!-- VIEW 1: SUMMARY DASHBOARD -->
  <div id="view-summary">
    <!-- Period Comparison (Week / Month / Year vs the previous period) -->
    <div class="card" style="margin-bottom: 20px;">
      <div class="card-title">
        <span>Period Comparison <span style="font-size: 12px; color: var(--text-secondary);">(مقارنة الفترات)</span></span>
        <div class="log-filters">
          <button class="log-filter-btn active" data-period="week">Week / أسبوع</button>
          <button class="log-filter-btn" data-period="month">Month / شهر</button>
          <button class="log-filter-btn" data-period="year">Year / سنة</button>
        </div>
      </div>
      <div id="comparison-container"></div>
    </div>

    <div class="content-grid">
      <!-- Top Applications Card -->
      <div class="card">
        <div class="card-title">
          <span>Top Applications</span>
          <span id="apps-active-count" style="font-size: 12px; color: var(--text-secondary);">{len(data['app_usage'])} apps active</span>
        </div>
        <div id="apps-container"></div>
      </div>

      <!-- Hourly Intensity Barchart -->
      <div class="card">
        <div class="card-title">
          <span>Hourly Activity Breakdown</span>
          <span style="font-size: 12px; color: var(--text-secondary);">Minutes per hour (00..23)</span>
        </div>
        <div class="hourly-chart-container" id="hourly-container"></div>
      </div>

      <!-- Project Breakdown Card -->
      <div class="card">
        <div class="card-title">
          <span>Projects <span style="font-size: 12px; color: var(--text-secondary);">(المشاريع)</span></span>
          <span style="font-size: 12px; color: var(--text-secondary);">Worked time attributed per project</span>
        </div>
        <div id="projects-container"></div>
      </div>
    </div>

    <!-- Activity & Sessions Log Table -->
    <div class="card">
      <div style="display: flex; justify-content: space-between; align-items: center; margin-bottom: 12px; flex-wrap: wrap; gap: 10px;">
        <div class="card-title" style="margin-bottom: 0;">
          <span>Recorded Sessions Log & Activity Timeline</span>
          <span style="font-size: 12px; color: var(--text-secondary); margin-left: 8px;">(سجل النشاط والفترات الزمنيّة)</span>
        </div>
        <div class="log-filters">
          <button class="log-filter-btn active" data-filter="all">All / الكل</button>
          <button class="log-filter-btn" data-filter="work">💻 Work / عمل فعلي</button>
          <button class="log-filter-btn" data-filter="meeting">👥 Meetings / اجتماعات</button>
          <button class="log-filter-btn" data-filter="break">☕ Breaks & Pauses / استراحة</button>
          <button class="log-filter-btn" data-filter="overtime">⚡ Overtime / إضافي</button>
          <button class="log-filter-btn" data-filter="inactive">💤 Inactive / خمول</button>
        </div>
      </div>
      <table class="sessions-table">
        <thead>
          <tr>
            <th>Type (النوع)</th>
            <th>Source / App (المصدر أو التطبيق)</th>
            <th>Start Time (البدء)</th>
            <th>End Time (الانتهاء)</th>
            <th>Duration (المدة)</th>
            <th>Note / Details (التفاصيل والملاحظات)</th>
            <th>Category / Status (الحالة)</th>
          </tr>
        </thead>
        <tbody id="sessions-tbody"></tbody>
      </table>
    </div>
  </div>

  <!-- VIEW 2: TIMELINE VIEW -->
  <div id="view-timeline" style="display: none;">
    <div class="timeline-container">
      <div class="card-title" style="margin-bottom: 20px;">
        <span id="timeline-title">Interactive Activity Timeline</span>
        <span style="font-size: 12px; color: var(--text-secondary);">Hover over any segment to inspect duration and details</span>
      </div>

      <!-- 24h Ruler -->
      <div class="timeline-ruler" id="ruler-container"></div>

      <!-- Track 1: Status & Sessions -->
      <div class="timeline-track-title">Activity Status (Worked / Meeting / Overtime / Break)</div>
      <div class="timeline-track" id="track-status"></div>

      <!-- Track 2: Meetings only (from Server) -->
      <div class="timeline-track-title" id="track-meetings-title" style="display:none;">Meetings (from TTS Server)</div>
      <div class="timeline-track" id="track-meetings" style="display:none;"></div>

      <!-- Track 3: Applications -->
      <div class="timeline-track-title">Active Applications Stream</div>
      <div class="timeline-track" id="track-apps"></div>
    </div>
  </div>

  <!-- VIEW 3: OFFICIAL SERVER DASHBOARD -->
  <div id="view-official" style="display: none;">
    <div style="display:flex;justify-content:space-between;align-items:center;gap:12px;margin-bottom:16px;">
      <div>
        <div class="card-title">Official TTS Server Dashboard</div>
        <div id="official-source-label" style="font-size:12px;color:var(--text-secondary);">Server-authoritative figures</div>
      </div>
      <button id="official-refresh-btn" class="btn btn-primary" type="button">Refresh from Server</button>
    </div>
    <div id="official-state" style="padding:16px;border:1px solid var(--border-color);border-radius:10px;color:var(--text-secondary);">
      Loading official server data...
    </div>
    <div id="official-content" style="display:none;">
      <div style="display:grid;grid-template-columns:repeat(4,minmax(140px,1fr));gap:12px;margin-bottom:16px;">
        <div style="border:1px solid var(--border-color);border-radius:10px;padding:14px;"><div style="font-size:12px;">Active</div><div id="official-active" style="font-size:24px;font-weight:800;">-</div></div>
        <div style="border:1px solid var(--border-color);border-radius:10px;padding:14px;"><div style="font-size:12px;">Idle</div><div id="official-idle" style="font-size:24px;font-weight:800;">-</div></div>
        <div style="border:1px solid var(--border-color);border-radius:10px;padding:14px;"><div style="font-size:12px;">Shift</div><div id="official-shift" style="font-size:24px;font-weight:800;">-</div></div>
        <div style="border:1px solid var(--border-color);border-radius:10px;padding:14px;"><div style="font-size:12px;">Overtime</div><div id="official-overtime" style="font-size:24px;font-weight:800;">-</div></div>
      </div>
      <div style="display:grid;grid-template-columns:2fr 1fr;gap:12px;">
        <div style="border:1px solid var(--border-color);border-radius:10px;padding:14px;">
          <div class="card-title">Official daily results</div>
          <div id="official-days" style="margin-top:10px;font-size:13px;"></div>
        </div>
        <div style="border:1px solid var(--border-color);border-radius:10px;padding:14px;">
          <div class="card-title">Finality</div>
          <div id="official-finality" style="margin-top:10px;font-size:13px;"></div>
        </div>
      </div>
    </div>
  </div>
</div>

<script>
const ROOT_DATA = {data_json};
const SERVER_PORT = {server_port_js};
const SERVER_TOKEN = "{server_token_js}";
let DAYS = ROOT_DATA.days || {{}};
let ACTIVE_DATE = ROOT_DATA.selected_date || ROOT_DATA.date_str;
let CURRENT_DATA = DAYS[ACTIVE_DATE] || ROOT_DATA;

function getEmptyDay(dateStr) {{
  const dt = new Date(dateStr + "T00:00:00");
  const dayNames = ["Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat"];
  const dName = isNaN(dt.getTime()) ? "" : dayNames[dt.getDay()];
  const display = isNaN(dt.getTime()) ? dateStr : dt.toLocaleDateString("en-US", {{ weekday: 'long', year: 'numeric', month: 'long', day: 'numeric' }});

  return {{
    date_str: dateStr,
    date_display: display,
    day_name: dName,
    has_activity: false,
    worked_hours: 0.0,
    worked_formatted: "00h 00m",
    overtime_hours: 0.0,
    overtime_formatted: "00h 00m",
    meeting_hours: 0.0,
    meeting_formatted: "00h 00m",
    break_hours: 0.0,
    break_formatted: "00h 00m",
    first_activity: "—",
    last_activity: "—",
    total_events: 0,
    app_usage: [],
    app_colors: {{}},
    hourly: Array.from({{length: 24}}, (_, i) => ({{
      hour: i,
      label: (i < 10 ? '0' + i : '' + i) + ':00',
      worked_min: 0, meeting_min: 0, overtime_min: 0, break_min: 0, total_active_min: 0
    }})),
    status_blocks: [],
    app_blocks: [],
    history_14: ROOT_DATA.history_14 || [],
    sessions: [],
    activity_log: [],
    config: ROOT_DATA.config || {{}}
  }};
}}

// Switch between Summary and Timeline views
function switchView(viewName) {{
  const summaryView = document.getElementById("view-summary");
  const timelineView = document.getElementById("view-timeline");
  const officialView = document.getElementById("view-official");
  const summaryBtn = document.getElementById("tab-summary-btn");
  const timelineBtn = document.getElementById("tab-timeline-btn");
  const officialBtn = document.getElementById("tab-official-btn");

  if (viewName === 'summary') {{
    summaryView.style.display = 'block';
    timelineView.style.display = 'none';
    officialView.style.display = 'none';
    summaryBtn.classList.add('active');
    timelineBtn.classList.remove('active');
    officialBtn.classList.remove('active');
  }} else if (viewName === 'timeline') {{
    summaryView.style.display = 'none';
    timelineView.style.display = 'block';
    officialView.style.display = 'none';
    summaryBtn.classList.remove('active');
    timelineBtn.classList.add('active');
    officialBtn.classList.remove('active');
  }} else {{
    summaryView.style.display = 'none';
    timelineView.style.display = 'none';
    officialView.style.display = 'block';
    summaryBtn.classList.remove('active');
    timelineBtn.classList.remove('active');
    officialBtn.classList.add('active');
    fetchOfficialDashboardData(true);
  }}
}}

// Escape user-controlled text before it reaches innerHTML (B22).
function esc(value) {{
  return String(value == null ? '' : value)
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#39;');
}}

// Tooltip helpers
const tooltip = document.getElementById("timeline-tooltip");
function showTooltip(e, text) {{
  tooltip.innerHTML = text;
  tooltip.style.display = 'block';
  tooltip.style.left = (e.clientX + 14) + 'px';
  tooltip.style.top = (e.clientY + 14) + 'px';
}}
function hideTooltip() {{
  tooltip.style.display = 'none';
}}

// 1. Render 14-day history volume bars
function renderHistory() {{
  const container = document.getElementById("history-bars-container");
  if (!container) return;
  container.innerHTML = "";
  const historyList = CURRENT_DATA.history_14 || ROOT_DATA.history_14 || [];
  const maxHours = Math.max(8.0, ...historyList.map(d => (d.worked_hours || 0) + (d.overtime_hours || 0)));

  historyList.forEach(d => {{
    const isSelected = (d.date === ACTIVE_DATE);
    const col = document.createElement("div");
    col.className = "history-col" + (isSelected ? " active-day" : "");
    col.style.cursor = "pointer";
    col.title = `Click to view data for ${{d.date}} (${{d.day_name}})`;
    col.onclick = () => selectDay(d.date);

    const totalH = (d.worked_hours || 0) + (d.overtime_hours || 0);
    const heightPct = Math.min(100, Math.round((totalH / maxHours) * 100));

    col.innerHTML = `
      <div class="bar-fill" style="height: ${{Math.max(4, heightPct)}}%;"></div>
      <div class="day-label">${{d.day_name}}</div>
    `;
    col.onmouseenter = (e) => showTooltip(e, `<strong>${{d.date}} (${{d.day_name}})</strong><br>Worked: ${{d.worked_hours}}h<br>Overtime: ${{d.overtime_hours}}h<br><span style="color: #38bdf8; font-size: 11px;">👉 Click to filter this day</span>`);
    col.onmouseleave = hideTooltip;
    container.appendChild(col);
  }});
}}

// 2. Render Applications List
function renderApps() {{
  const container = document.getElementById("apps-container");
  if (!container) return;
  container.innerHTML = "";

  const appUsage = CURRENT_DATA.app_usage || [];
  const appColors = CURRENT_DATA.app_colors || {{}};

  if (appUsage.length === 0) {{
    container.innerHTML = `<div style="color: var(--text-secondary); padding: 20px 0; text-align: center;">No active application input recorded for this day (${{ACTIVE_DATE}}).</div>`;
    return;
  }}

  appUsage.slice(0, 8).forEach(item => {{
    const color = appColors[item.app_name] || "#00bcd4";
    const div = document.createElement("div");
    div.className = "app-item";
    div.innerHTML = `
      <div class="app-header">
        <span class="app-name">
          <span class="app-dot" style="background: ${{color}};"></span>
          ${{esc(item.app_name)}}
        </span>
        <span style="color: var(--text-secondary);">${{item.formatted}} (${{item.percentage}}%)</span>
      </div>
      <div class="app-bar-bg">
        <div class="app-bar-fill" style="width: ${{item.percentage}}%; background: ${{color}};"></div>
      </div>
    `;
    container.appendChild(div);
  }});
}}

// 3. Render Hourly Chart
function renderHourly() {{
  const container = document.getElementById("hourly-container");
  if (!container) return;
  container.innerHTML = "";

  const hourly = CURRENT_DATA.hourly || [];
  hourly.forEach(h => {{
    const col = document.createElement("div");
    col.className = "hour-col";

    const totalMin = Math.min(60, (h.worked_min || 0) + (h.overtime_min || 0) + (h.meeting_min || 0) + (h.break_min || 0));
    const heightPct = Math.round((totalMin / 60) * 100);

    const wH = Math.round(((h.worked_min || 0) / 60) * 100);
    const mH = Math.round(((h.meeting_min || 0) / 60) * 100);
    const otH = Math.round(((h.overtime_min || 0) / 60) * 100);
    const bH = Math.round(((h.break_min || 0) / 60) * 100);

    col.innerHTML = `
      <div class="hour-stack" style="height: ${{heightPct}}%;">
        ${{wH > 0 ? `<div class="segment-work" style="height: ${{wH}}%;"></div>` : ''}}
        ${{mH > 0 ? `<div class="segment-meeting" style="height: ${{mH}}%;"></div>` : ''}}
        ${{otH > 0 ? `<div class="segment-ot" style="height: ${{otH}}%;"></div>` : ''}}
        ${{bH > 0 ? `<div class="segment-break" style="height: ${{bH}}%;"></div>` : ''}}
      </div>
      <div class="hour-label">${{h.hour % 2 === 0 ? h.label : ''}}</div>
    `;

    col.onmouseenter = (e) => showTooltip(e, `
      <strong>Hour ${{h.label}}</strong><br>
      Worked: ${{h.worked_min}}m<br>
      Meeting: ${{h.meeting_min}}m<br>
      Overtime: ${{h.overtime_min}}m<br>
      Break: ${{h.break_min}}m
    `);
    col.onmouseleave = hideTooltip;

    container.appendChild(col);
  }});
}}

let currentLogFilter = 'all';

function setLogFilter(filterType) {{
  currentLogFilter = filterType;
  document.querySelectorAll('.log-filter-btn').forEach(btn => {{
    btn.classList.toggle('active', btn.getAttribute('data-filter') === filterType);
  }});
  renderSessions();
}}

// 4. Render Activity & Sessions Table
function renderSessions() {{
  const tbody = document.getElementById("sessions-tbody");
  if (!tbody) return;
  tbody.innerHTML = "";

  const fullList = (CURRENT_DATA.activity_log && CURRENT_DATA.activity_log.length > 0)
    ? CURRENT_DATA.activity_log
    : (CURRENT_DATA.sessions || []);

  let filtered = fullList;
  if (currentLogFilter !== 'all') {{
    filtered = fullList.filter(item => {{
      const cat = (item.category || item.type || '').toLowerCase();
      return cat.includes(currentLogFilter);
    }});
  }}

  if (filtered.length === 0) {{
    tbody.innerHTML = `<tr><td colspan="7" style="color: var(--text-secondary); text-align: center; padding: 25px;">No recorded activities matching this filter for ${{ACTIVE_DATE}}.</td></tr>`;
    return;
  }}

  filtered.forEach(s => {{
    const cat = (s.category || s.type || 'work').toLowerCase().replace(/[^a-z-]/g, '');
    const badgeClass = "badge-" + cat;
    const durDisplay = s.duration_formatted ? s.duration_formatted : (s.duration_min + ' min');
    const tr = document.createElement("tr");
    tr.innerHTML = `
      <td><span class="badge ${{badgeClass}}">${{esc(s.type)}}</span></td>
      <td><strong>${{esc(s.source)}}</strong></td>
      <td>${{s.start}}</td>
      <td>${{s.end}}</td>
      <td>${{durDisplay}}</td>
      <td>${{esc(s.note) || '-'}}</td>
      <td>${{esc(s.reason) || '-'}}</td>
    `;
    tbody.appendChild(tr);
  }});
}}

// 5. Render Timeline Ruler & Streams
function renderTimeline() {{
  const ruler = document.getElementById("ruler-container");
  const win = CURRENT_DATA.timeline_window || {{}};
  const title = document.getElementById("timeline-title");
  if (title) {{
    title.innerText = win.start_label
      ? `Interactive Activity Timeline  -  ${{win.start_label}} to ${{win.end_label}}`
      : 'Interactive Activity Timeline';
  }}
  if (ruler) {{
    ruler.innerHTML = "";
    const startTs = Number(win.start_ts || 0);
    const endTs = Number(win.end_ts || 0);
    if (startTs && endTs && endTs > startTs) {{
      const spanH = (endTs - startTs) / 3600000;
      const stepH = spanH <= 8 ? 1 : (spanH <= 14 ? 2 : 3);
      const first = new Date(startTs * 1000);
      first.setMinutes(0, 0, 0);
      let t = first.getTime();
      for (; t / 1000 <= endTs; t += stepH * 3600000) {{
        const sec = Math.max(startTs, Math.round(t / 1000));
        const pct = ((sec - startTs) / (endTs - startTs)) * 100;
        const d = document.createElement("div");
        d.className = "timeline-ruler-hour";
        d.style.left = Math.min(99, pct) + "%";
        if (pct > 88) d.style.transform = "translateX(-100%)";
        const hh = new Date(t).getHours();
        d.innerText = `${{hh < 10 ? '0' + hh : hh}}:00`;
        ruler.appendChild(d);
      }}
      const last = document.createElement("div");
      last.className = "timeline-ruler-hour";
      last.style.left = "100%";
      last.style.transform = "translateX(-100%)";
      last.innerText = win.end_label || "";
      ruler.appendChild(last);
    }} else {{
      for (let i = 0; i <= 24; i += 2) {{
        const d = document.createElement("div");
        d.className = "timeline-ruler-hour";
        d.style.left = (i / 24) * 100 + "%";
        d.innerText = `${{i < 10 ? '0' + i : i}}:00`;
        ruler.appendChild(d);
      }}
    }}
  }}

  // Status Track
  const statusTrack = document.getElementById("track-status");
  if (statusTrack) {{
    statusTrack.innerHTML = "";
    const blocks = CURRENT_DATA.status_blocks || [];
    if (blocks.length === 0) {{
      statusTrack.innerHTML = `<div style="color: var(--text-secondary); padding: 8px 12px; font-size: 12px;">No activity blocks recorded for this day.</div>`;
    }} else {{
      blocks.forEach(b => {{
        const el = document.createElement("div");
        el.className = `timeline-block block-${{b.type}}`;
        el.style.left = b.start_pct + "%";
        el.style.width = b.width_pct + "%";
        el.innerText = b.width_pct > 3.0 ? b.label : '';

        el.onmouseenter = (e) => showTooltip(e, `
          <strong>${{b.label}}</strong><br>
          ${{b.start_time}} → ${{b.end_time}}<br>
          Duration: ${{Math.round(b.duration_sec / 60)}} min
          ${{b.note ? `<br>Note: ${{esc(b.note)}}` : ''}}
          ${{b.reason ? `<br>Reason: ${{esc(b.reason)}}` : ''}}
        `);
        el.onmouseleave = hideTooltip;

        statusTrack.appendChild(el);
      }});
    }}
  }}

  // Apps Track
  const appsTrack = document.getElementById("track-apps");
  if (appsTrack) {{
    appsTrack.innerHTML = "";
    const appBlocks = CURRENT_DATA.app_blocks || [];
    if (appBlocks.length === 0) {{
      appsTrack.innerHTML = `<div style="color: var(--text-secondary); padding: 8px 12px; font-size: 12px;">No application activity for this day.</div>`;
    }} else {{
      appBlocks.forEach(b => {{
        const el = document.createElement("div");
        el.className = "timeline-block";
        el.style.left = b.start_pct + "%";
        el.style.width = b.width_pct + "%";
        el.style.background = b.color;
        el.style.color = '#ffffff';
        el.innerText = b.width_pct > 3.5 ? b.app : '';

        el.onmouseenter = (e) => showTooltip(e, `
          <strong>${{esc(b.app)}}</strong><br>
          ${{b.start_time}} → ${{b.end_time}}<br>
          Duration: ${{Math.round(b.duration_sec / 60)}} min
        `);
        el.onmouseleave = hideTooltip;

        appsTrack.appendChild(el);
      }});
    }}
  }}
}}

// Day Filter Navigation & Selection
function initDateControls() {{
  const picker = document.getElementById("date-picker-input");
  const dropdown = document.getElementById("date-dropdown");
  if (!picker || !dropdown) return;

  picker.value = ACTIVE_DATE;
  dropdown.innerHTML = "";

  const dates = (ROOT_DATA.available_dates && ROOT_DATA.available_dates.length > 0)
    ? [...ROOT_DATA.available_dates]
    : Object.keys(DAYS).sort().reverse();

  if (!dates.includes(ACTIVE_DATE)) {{
    dates.unshift(ACTIVE_DATE);
  }}

  const todayStr = new Date().toISOString().slice(0, 10);

  dates.forEach(dStr => {{
    const opt = document.createElement("option");
    opt.value = dStr;
    const dObj = DAYS[dStr];
    let label = dStr;
    if (dStr === todayStr) {{
      label += " (Today / اليوم)";
    }} else if (dObj && dObj.day_name) {{
      label += ` (${{dObj.day_name}})`;
    }}
    opt.innerText = label;
    dropdown.appendChild(opt);
  }});

  dropdown.value = ACTIVE_DATE;
}}

function updateServerStatusBanner(rootData) {{
  const banner = document.getElementById("server-status-banner");
  const badge = document.getElementById("live-status-badge");
  const finalityBadge = document.getElementById("result-finality-badge");
  const status = (rootData && rootData.status) || "ok";
  const errMsg = (rootData && rootData.error_message) || "";
  const fetchedAt = (rootData && rootData.fetched_at_utc) ? new Date(rootData.fetched_at_utc).toLocaleTimeString() : "";

  if (banner) {{
    if (status === "stale") {{
      banner.style.display = "block";
      banner.style.borderColor = "rgba(245, 158, 11, 0.45)";
      banner.style.background = "rgba(245, 158, 11, 0.12)";
      banner.style.color = "#fde68a";
      banner.textContent = `⚠ Showing cached (stale) TTS Server data${{fetchedAt ? " from " + fetchedAt : ""}}. Server refresh failed: ${{errMsg || "Server unavailable"}}`;
    }} else if (status === "unavailable" || status === "unauthenticated") {{
      banner.style.display = "block";
      banner.style.borderColor = "rgba(239, 68, 68, 0.45)";
      banner.style.background = "rgba(239, 68, 68, 0.12)";
      banner.style.color = "#fecaca";
      banner.textContent = `✕ Official TTS Server data unavailable: ${{errMsg || "Sign in or retry when connected."}}`;
    }} else {{
      banner.style.display = "none";
      banner.textContent = "";
    }}
  }}

  if (badge) {{
    if (status === "ok") {{
      badge.textContent = fetchedAt ? `● TTS Server (${{fetchedAt}})` : "● TTS Server";
      badge.style.color = "#4ade80";
      badge.style.borderColor = "rgba(34, 197, 94, 0.4)";
      badge.style.background = "rgba(34, 197, 94, 0.15)";
    }} else if (status === "stale") {{
      badge.textContent = fetchedAt ? `⚠ Stale Cache (${{fetchedAt}})` : "⚠ Stale Cache";
      badge.style.color = "#fbbf24";
      badge.style.borderColor = "rgba(245, 158, 11, 0.4)";
      badge.style.background = "rgba(245, 158, 11, 0.15)";
    }} else {{
      badge.textContent = "○ Server Unavailable";
      badge.style.color = "#f87171";
      badge.style.borderColor = "rgba(239, 68, 68, 0.4)";
      badge.style.background = "rgba(239, 68, 68, 0.15)";
    }}
  }}

  // Update the result finality badge so the user always sees whether the
  // current day's figures are final or still subject to server corrections.
  // When data is stale the finality itself may be stale, so render amber
  // to distinguish it clearly from a fresh final/live result.
  if (finalityBadge) {{
    const isFinal = rootData && (rootData.is_final !== undefined ? rootData.is_final : null);
    const resultVersion = rootData && (rootData.result_version !== undefined ? rootData.result_version : null);
    const isStale = status === "stale";
    if (status !== "ok" && status !== "stale") {{
      // unavailable / unauthenticated — hide the badge entirely
      finalityBadge.style.display = "none";
    }} else if (isStale) {{
      // Stale cache: show finality info in amber so user knows figures may be outdated
      if (isFinal !== null) {{
        const stateLabel = isFinal ? "Final" : "Live";
        const verLabel = resultVersion !== null && resultVersion !== undefined ? ` v${{resultVersion}}` : "";
        finalityBadge.textContent = `⚠ ${{stateLabel}}${{verLabel}} (stale)`;
        finalityBadge.style.display = "inline-flex";
        finalityBadge.style.color = "#fbbf24";
        finalityBadge.style.borderColor = "rgba(245, 158, 11, 0.4)";
        finalityBadge.style.background = "rgba(245, 158, 11, 0.12)";
        finalityBadge.title = "Finality status is from cached data — server may have newer results";
      }} else {{
        finalityBadge.style.display = "none";
      }}
    }} else if (isFinal === true) {{
      const verLabel = resultVersion !== null && resultVersion !== undefined ? ` v${{resultVersion}}` : "";
      finalityBadge.textContent = `✔ Final${{verLabel}}`;
      finalityBadge.style.display = "inline-flex";
      finalityBadge.style.color = "#4ade80";
      finalityBadge.style.borderColor = "rgba(34, 197, 94, 0.4)";
      finalityBadge.style.background = "rgba(34, 197, 94, 0.12)";
      finalityBadge.title = rootData.final_at_utc
        ? `Finalized at ${{new Date(rootData.final_at_utc).toLocaleString()}}`
        : "Result finalized by TTS Server";
    }} else if (isFinal === false) {{
      const verLabel = resultVersion !== null && resultVersion !== undefined ? ` v${{resultVersion}}` : "";
      finalityBadge.textContent = `⟳ Live${{verLabel}}`;
      finalityBadge.style.display = "inline-flex";
      finalityBadge.style.color = "#60a5fa";
      finalityBadge.style.borderColor = "rgba(96, 165, 250, 0.4)";
      finalityBadge.style.background = "rgba(96, 165, 250, 0.12)";
      finalityBadge.title = "Result not yet finalized — server may revise figures";
    }} else {{
      // is_final is null/missing — no finality info available
      finalityBadge.style.display = "none";
    }}
  }}
}}

function updateWorkedKpiSub() {{
  const sub = document.getElementById("kpi-sub-worked");
  if (!sub) return;
  const targetH = Number(CURRENT_DATA.target_hours || 0);
  const pct = CURRENT_DATA.progress_pct;
  const rem = CURRENT_DATA.remaining_formatted;
  if (targetH > 0 && pct !== undefined && pct !== null) {{
    sub.textContent = `Target: ${{targetH}}h • ${{pct}}% • Remaining: ${{rem || '0h 00m'}}`;
  }} else {{
    sub.textContent = "Authoritative TTS Server total";
  }}
}}

function renderSelectedDay() {{
  const picker = document.getElementById("date-picker-input");
  if (picker) picker.value = ACTIVE_DATE;

  const dropdown = document.getElementById("date-dropdown");
  if (dropdown) {{
    if (![...dropdown.options].some(o => o.value === ACTIVE_DATE)) {{
      const opt = document.createElement("option");
      opt.value = ACTIVE_DATE;
      opt.innerText = ACTIVE_DATE;
      dropdown.prepend(opt);
    }}
    dropdown.value = ACTIVE_DATE;
  }}

  const dateDisp = document.getElementById("date-display");
  if (dateDisp) dateDisp.innerText = CURRENT_DATA.date_display || ACTIVE_DATE;

  const kWorked = document.getElementById("kpi-val-worked");
  if (kWorked) kWorked.innerText = CURRENT_DATA.worked_formatted || "0h 00m";
  updateWorkedKpiSub();

  const kOt = document.getElementById("kpi-val-ot");
  if (kOt) kOt.innerText = CURRENT_DATA.overtime_formatted || "0h 00m";

  const kMeeting = document.getElementById("kpi-val-meeting");
  if (kMeeting) kMeeting.innerText = CURRENT_DATA.meeting_formatted || "0h 00m";

  const kBreak = document.getElementById("kpi-val-break");
  if (kBreak) kBreak.innerText = CURRENT_DATA.break_formatted || "0h 00m";

  const appsCount = document.getElementById("apps-active-count");
  if (appsCount) appsCount.innerText = `${{(CURRENT_DATA.app_usage || []).length}} apps active`;

  renderHistory();
  renderApps();
  renderHourly();
  renderSessions();
  renderTimeline();
  renderProjects();
}}

function selectDay(dateStr) {{
  if (!dateStr) return;
  ACTIVE_DATE = dateStr;
  const hasDay = Boolean(DAYS[dateStr]);
  CURRENT_DATA = DAYS[dateStr] || getEmptyDay(dateStr);
  renderSelectedDay();
  // Refresh the finality badge for the newly selected day's data.
  updateServerStatusBanner(Object.assign({{}}, ROOT_DATA, {{
    is_final: CURRENT_DATA.isFinal !== undefined ? CURRENT_DATA.isFinal : ROOT_DATA.is_final,
    final_at_utc: CURRENT_DATA.finalAtUtc !== undefined ? CURRENT_DATA.finalAtUtc : ROOT_DATA.final_at_utc,
    result_version: CURRENT_DATA.resultVersion !== undefined ? CURRENT_DATA.resultVersion : ROOT_DATA.result_version,
  }}));
  if (!hasDay && (SERVER_PORT || location.port)) {{
    fetchLiveDashboardData(false);
  }}
}}

function onDateInputChange(val) {{
  if (val) selectDay(val);
}}

function onDateDropdownChange(val) {{
  if (val) selectDay(val);
}}

function stepDay(offset) {{
  const cur = new Date(ACTIVE_DATE + "T00:00:00");
  if (isNaN(cur.getTime())) return;
  cur.setDate(cur.getDate() + offset);
  const nextStr = cur.toISOString().slice(0, 10);
  selectDay(nextStr);
}}

function selectToday() {{
  const todayStr = new Date().toISOString().slice(0, 10);
  selectDay(todayStr);
}}

// ---------------------------------------------------------------------------
// 6. Period comparison (week / month / year vs the previous period)
// ---------------------------------------------------------------------------
let ACTIVE_PERIOD = 'week';

function formatDelta(value) {{
  if (value === null || value === undefined) {{
    return `<span style="color: var(--text-secondary);">—</span>`;
  }}
  const sign = value > 0 ? '+' : '';
  const color = value > 0 ? '#34d399' : (value < 0 ? '#f87171' : '#94a3b8');
  return `<span style="color: ${{color}}; font-weight: 600;">${{sign}}${{value}}%</span>`;
}}

function setPeriod(kind) {{
  ACTIVE_PERIOD = kind;
  document.querySelectorAll('[data-period]').forEach(btn => {{
    btn.classList.toggle('active', btn.getAttribute('data-period') === kind);
  }});
  renderComparison();
}}

function renderComparison() {{
  const container = document.getElementById('comparison-container');
  if (!container) return;

  const data = ROOT_DATA.comparison || {{}};
  const period = data[ACTIVE_PERIOD];
  if (!period) {{
    container.innerHTML = `<div style="color: var(--text-secondary); padding: 12px 0;">No comparison data available.</div>`;
    return;
  }}

  const cur = period.current || {{}};
  const prev = period.previous || {{}};
  const delta = period.delta || {{}};

  const rows = [
    ['Worked / ساعات العمل', cur.worked_formatted || '0h 00m', prev.worked_formatted || '0h 00m', delta.worked_pct],
    ['Overtime / وقت إضافي', cur.overtime_formatted || '0h 00m', prev.overtime_formatted || '0h 00m', delta.overtime_pct],
    ['Meetings (in Worked) / اجتماعات (ضمن العمل)', cur.meeting_formatted || '0h 00m', prev.meeting_formatted || '0h 00m', delta.meeting_pct],
    ['Break / استراحة', cur.break_formatted || '0h 00m', prev.break_formatted || '0h 00m', delta.break_pct],
  ];

  const html = `
    <table class="sessions-table">
      <thead>
        <tr>
          <th>Metric</th>
          <th>Current: ${{cur.start || ''}} → ${{cur.end || ''}}</th>
          <th>Previous: ${{prev.start || ''}} → ${{prev.end || ''}}</th>
          <th>Change</th>
        </tr>
      </thead>
      <tbody>
        ${{rows.map(r => `<tr><td>${{r[0]}}</td><td>${{r[1]}}</td><td>${{r[2]}}</td><td>${{formatDelta(r[3])}}</td></tr>`).join('')}}
        <tr>
          <td>Top App / أكثر برنامج</td>
          <td>${{esc(period.top_app || '—')}}</td>
          <td>${{esc(period.previous_top_app || '—')}}</td>
          <td><span style="color: var(--text-secondary);">—</span></td>
        </tr>
      </tbody>
    </table>
  `;
  container.innerHTML = html;
}}

// ---------------------------------------------------------------------------
// 7. Project breakdown card
// ---------------------------------------------------------------------------
function renderProjects() {{
  const container = document.getElementById('projects-container');
  if (!container) return;

  const rows = (CURRENT_DATA && CURRENT_DATA.projects) ? CURRENT_DATA.projects : [];
  if (rows.length === 0) {{
    container.innerHTML = `<div style="color: var(--text-secondary); padding: 12px 0; text-align: center;">No project-tagged activity for this day.</div>`;
    return;
  }}

  container.innerHTML = rows.map(row => `
    <div class="app-item">
      <div class="app-header">
        <span class="app-name">${{esc(row.name)}}</span>
        <span style="color: var(--text-secondary);">${{row.worked_formatted}} (${{row.percentage}}%)</span>
      </div>
      <div class="app-bar-bg">
        <div class="app-bar-fill" style="width: ${{Math.min(100, row.percentage)}}%; background: #8b5cf6;"></div>
      </div>
    </div>
  `).join('');
}}

// ---------------------------------------------------------------------------
// Live countdown: Remaining until shift end (today only)
// ---------------------------------------------------------------------------
function localDateStr(d) {{
  return d.getFullYear() + "-" + String(d.getMonth() + 1).padStart(2, "0") + "-" + String(d.getDate()).padStart(2, "0");
}}

let OFFICIAL_RESULT_VERSION = null;

function formatOfficialMinutes(minutes) {{
  const value = Number(minutes || 0);
  const hours = Math.floor(value / 60);
  const mins = value % 60;
  return `${{hours}}h ${{String(mins).padStart(2, '0')}}m`;
}}

function escapeOfficialHtml(value) {{
  return String(value ?? "")
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;")
    .replaceAll("'", "&#039;");
}}

async function fetchOfficialDashboardData(showLoading = false) {{
  const state = document.getElementById("official-state");
  const content = document.getElementById("official-content");
  const refresh = document.getElementById("official-refresh-btn");
  const sourceLabel = document.getElementById("official-source-label");
  if (showLoading && state) {{
    state.textContent = "Loading official server data...";
    state.style.display = "block";
  }}
  if (content) content.style.display = "none";
  if (refresh) refresh.textContent = "Refreshing...";
  try {{
    const host = location.hostname || "127.0.0.1";
    const proto = location.protocol.startsWith("http") ? location.protocol : "http:";
    const port = SERVER_PORT || location.port;
    const storedToken = sessionStorage.getItem("tt_dash_token") || "";
    const token = SERVER_TOKEN || storedToken || (new URLSearchParams(location.search).get("token")) || "";
    const resp = await fetch(
      `${{proto}}//${{host}}:${{port}}/api/official?date=${{encodeURIComponent(ACTIVE_DATE)}}`,
      {{ headers: {{ "Authorization": `Bearer ${{token}}` }} }}
    );
    const json = await resp.json();
    if (!resp.ok || !json.success) {{
      throw new Error(json.message || `Server HTTP ${{resp.status}}`);
    }}
    const dashboard = json.dashboard || {{}};
    const kpis = dashboard.kpis || {{}};
    document.getElementById("official-active").textContent = formatOfficialMinutes(kpis.activeMinutes);
    document.getElementById("official-idle").textContent = formatOfficialMinutes(kpis.idleMinutes);
    document.getElementById("official-shift").textContent = formatOfficialMinutes(kpis.shiftMinutes);
    document.getElementById("official-overtime").textContent = formatOfficialMinutes(kpis.overtimeMinutes);

    const days = Array.isArray(dashboard.days) ? dashboard.days : [];
    document.getElementById("official-days").innerHTML = days.map(day => {{
      const dateLabel = escapeOfficialHtml(day.date || "");
      const active = formatOfficialMinutes(day.activeMinutes);
      const idle = formatOfficialMinutes(day.idleMinutes);
      return `<div style="display:flex;justify-content:space-between;border-top:1px solid var(--border-color);padding:8px 0;"><strong>${{dateLabel}}</strong><span>Active ${{active}} | Idle ${{idle}}</span></div>`;
    }}).join("") || "No official daily rows returned.";

    const finalText = json.isFinal === true
      ? `Finalized${{json.finalAtUtc ? " at " + escapeOfficialHtml(json.finalAtUtc) : ""}}`
      : json.isFinal === false
        ? "Not finalized"
        : "Finality not provided";
    const versionText = json.resultVersion === null || json.resultVersion === undefined
      ? "Result version not provided"
      : `Result version: ${{escapeOfficialHtml(json.resultVersion)}}`;
    document.getElementById("official-finality").innerHTML =
      `<div>${{finalText}}</div><div style="margin-top:6px;">${{versionText}}</div>`;
    sourceLabel.textContent = `Server-authoritative data | Last refresh: ${{new Date(json.refreshedAtUtc).toLocaleString()}}`;
    OFFICIAL_RESULT_VERSION = json.resultVersion;

    // Inject server timeline blocks into the Work-Window Timeline view.
    if (Array.isArray(json.status_blocks) && json.status_blocks.length > 0) {{
      // Update CURRENT_DATA so renderTimeline() picks up the server blocks.
      CURRENT_DATA.status_blocks = json.status_blocks;
      CURRENT_DATA.app_blocks = json.app_blocks || [];
      if (json.timeline_window) CURRENT_DATA.timeline_window = json.timeline_window;
      renderTimeline();

      // Render dedicated Meeting track.
      const meetingBlocks = json.status_blocks.filter(b => b.type === "meeting");
      const meetTrack = document.getElementById("track-meetings");
      const meetTitle = document.getElementById("track-meetings-title");
      if (meetTrack && meetTitle) {{
        if (meetingBlocks.length > 0) {{
          meetTitle.style.display = "";
          meetTrack.style.display = "";
          meetTrack.innerHTML = "";
          const win = json.timeline_window || {{}};
          const winStart = Number(win.start_ts || 0);
          const winEnd = Number(win.end_ts || 0);
          const winSpan = Math.max(1, winEnd - winStart);
          meetingBlocks.forEach(b => {{
            const el = document.createElement("div");
            el.className = "timeline-block block-meeting";
            el.style.left = b.start_pct + "%";
            el.style.width = b.width_pct + "%";
            el.innerText = b.width_pct > 3 ? (b.app || "Meeting") : "";
            el.onmouseenter = (e) => showTooltip(e, `
              <strong>🤝 Meeting${{b.app ? " — " + esc(b.app) : ""}}</strong><br>
              ${{b.start_time}} → ${{b.end_time}}<br>
              Duration: ${{Math.round(b.duration_sec / 60)}} min
              ${{b.note ? "<br>Note: " + esc(b.note) : ""}}
            `);
            el.onmouseleave = hideTooltip;
            meetTrack.appendChild(el);
          }});
        }} else {{
          meetTitle.style.display = "none";
          meetTrack.style.display = "none";
        }}
      }}
    }}

    if (state) state.style.display = "none";
    if (content) content.style.display = "block";
  }} catch (err) {{
    if (state) {{
      state.style.display = "block";
      state.textContent = `Official server dashboard unavailable: ${{err.message}}`;
    }}
    if (content) content.style.display = "none";
  }} finally {{
    if (refresh) refresh.textContent = "Refresh from Server";
  }}
}}

// Live Dashboard Asynchronous Synchronization with TTS Server
async function fetchLiveDashboardData(userTriggered = false) {{
  const btn = document.getElementById("live-refresh-btn");
  const badge = document.getElementById("live-status-badge");
  const port = SERVER_PORT || location.port;
  let storedToken = "";
  try {{ storedToken = sessionStorage.getItem('tt_dash_token') || ''; }} catch (e) {{}}
  const token = SERVER_TOKEN || storedToken || (new URLSearchParams(location.search).get("token")) || "";
  if (!port || !token) {{
    if (badge) {{
      badge.textContent = "○ Live sync unavailable — reopen the dashboard from the tray";
      badge.style.color = "#f59e0b";
    }}
    return;
  }}
  if (btn) btn.textContent = "⏳ Syncing...";
  let lastStatus = 0;
  try {{
    const host = location.hostname || "127.0.0.1";
    const proto = location.protocol.startsWith("http") ? location.protocol : "http:";
    const refreshParam = userTriggered ? "&refresh=1" : "";
    const url = `${{proto}}//${{host}}:${{port}}/api/data?date=${{encodeURIComponent(ACTIVE_DATE)}}${{refreshParam}}`;
    const resp = await fetch(url, {{ headers: {{ "Authorization": `Bearer ${{token}}` }} }});
    lastStatus = resp.status;
    const json = await resp.json();
    if (json && json.data) {{
      const freshRoot = json.data;
      Object.assign(ROOT_DATA, freshRoot);
      // Replace the snapshot completely so totals are never accumulated or merged across refreshes.
      DAYS = freshRoot.days || {{}};
      if (DAYS[ACTIVE_DATE]) {{
        CURRENT_DATA = DAYS[ACTIVE_DATE];
      }} else if (ACTIVE_DATE === freshRoot.selected_date) {{
        CURRENT_DATA = freshRoot;
      }} else {{
        CURRENT_DATA = getEmptyDay(ACTIVE_DATE);
      }}
      initDateControls();
      renderSelectedDay();
      renderComparison();
      updateServerStatusBanner(freshRoot);
    }} else if (!resp.ok) {{
      throw new Error((json && (json.message || json.error)) || ("HTTP " + resp.status));
    }}
  }} catch (err) {{
    console.warn("Live sync error:", err);
    if (badge) {{
      badge.textContent = lastStatus === 401
        ? "○ Session expired — reopen the dashboard from the tray"
        : "○ Server Unavailable";
      badge.style.color = "#f87171";
    }}
  }} finally {{
    if (btn) btn.textContent = "🔄 Refresh";
  }}
}}

if (SERVER_PORT || location.port) {{
  // PERF-01: poll less aggressively to avoid rebuilding the whole dataset every 15s.
  setInterval(() => {{
    if (!document.hidden) {{
      fetchLiveDashboardData(false);
      fetchOfficialDashboardData(false);
    }}
  }}, 60000);
}}

// Bind controls without inline HTML handlers so script-src-attr 'none' (CSP)
// is respected. Property/event-listener bindings are not inline attributes.
function bindInlineHandlers() {{
  document.querySelectorAll('[data-step]').forEach(btn => {{
    btn.addEventListener('click', () => stepDay(Number(btn.dataset.step)));
  }});
  const picker = document.getElementById('date-picker-input');
  if (picker) picker.addEventListener('change', () => onDateInputChange(picker.value));
  const dropdown = document.getElementById('date-dropdown');
  if (dropdown) dropdown.addEventListener('change', () => onDateDropdownChange(dropdown.value));
  const todayBtn = document.getElementById('today-btn');
  if (todayBtn) todayBtn.addEventListener('click', () => selectToday());
  const refresh = document.getElementById('live-refresh-btn');
  if (refresh) refresh.addEventListener('click', () => fetchLiveDashboardData(true));
  const officialRefresh = document.getElementById('official-refresh-btn');
  if (officialRefresh) officialRefresh.addEventListener('click', () => fetchOfficialDashboardData(true));
  document.querySelectorAll('[data-view]').forEach(btn => {{
    btn.addEventListener('click', () => switchView(btn.dataset.view));
  }});
  document.querySelectorAll('[data-period]').forEach(btn => {{
    btn.addEventListener('click', () => setPeriod(btn.dataset.period));
  }});
  document.querySelectorAll('[data-filter]').forEach(btn => {{
    btn.addEventListener('click', () => setLogFilter(btn.dataset.filter));
  }});
}}

// Initialize all controls and views
bindInlineHandlers();
initDateControls();
renderSelectedDay();
renderComparison();
updateServerStatusBanner(ROOT_DATA);
</script>
</body>
</html>
"""
    return html


class _DashboardHttpHandler(http.server.BaseHTTPRequestHandler):
    def log_message(self, format: str, *args: Any) -> None:
        # SEC-07: never write the bearer token to the dashboard access log.
        safe = tuple(
            str(a).split("?")[0] if isinstance(a, str) and "token=" in a.lower() else a
            for a in args
        )
        logger.debug("DashboardServer: %s - " + format, self.client_address[0], *safe)

    def do_GET(self) -> None:
        client_ip = self.client_address[0]
        if client_ip not in ("127.0.0.1", "localhost", "::1"):
            self.send_error(403, "Forbidden - Local Access Only")
            return

        # SEC-07: blunt DNS rebinding by rejecting any Host that is not the
        # loopback address this server is bound to.
        srv: DashboardServer = getattr(self.server, "dashboard_instance", None)  # type: ignore
        host_header = (self.headers.get("Host") or "").strip().lower()
        host_name = host_header.rsplit(":", 1)[0] if host_header else ""
        if host_name not in ("127.0.0.1", "localhost", "::1", "[::1]"):
            self.send_error(403, "Forbidden - Invalid Host")
            return

        parsed = urllib.parse.urlparse(self.path)
        params = urllib.parse.parse_qs(parsed.query)
        # Prefer the Authorization header; query tokens leak into history/logs.
        auth = (self.headers.get("Authorization") or "").strip()
        token = auth[7:].strip() if auth.lower().startswith("bearer ") else ""
        if not token:
            token = params.get("token", [""])[0]
        if not token:
            # Page reloads are navigations: they carry cookies, not auth headers.
            cookie_header = self.headers.get("Cookie") or ""
            for part in cookie_header.split(";"):
                name, sep, value = part.strip().partition("=")
                if sep and name == "tt_dash_token":
                    token = urllib.parse.unquote(value).strip()
                    break

        expected_token = getattr(srv, "token", "")
        if not token or token != expected_token:
            self.send_response(401)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.end_headers()
            self.wfile.write(b'{"error": "Unauthorized: invalid or missing token"}')
            return

        if parsed.path in ("/", "/dashboard"):
            try:
                date_str = params.get("date", [None])[0]
                target_d = date.fromisoformat(date_str) if date_str else date.today()
                data = srv.dashboard_service.get_dashboard_data(target_date=target_d)
                html_str = generate_dashboard_html(data, server_port=srv.port, server_token=srv.token)
                html_bytes = html_str.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(html_bytes)))
                self.send_header("Cache-Control", "no-cache, no-store, must-revalidate")
                self.send_header("Referrer-Policy", "no-referrer")
                self.end_headers()
                self.wfile.write(html_bytes)
            except Exception as exc:
                logger.error("Error generating live dashboard HTML: %s", exc, exc_info=True)
                self.send_error(500, f"Error: {exc}")
            return

        if parsed.path == "/api/official":
            try:
                date_str = params.get("date", [None])[0]
                target_d = date.fromisoformat(date_str) if date_str else date.today()
                api_client = getattr(srv, "api_client", None)
                if api_client is None:
                    body = json.dumps({
                        "success": False,
                        "error": "official_dashboard_unavailable",
                        "message": "TTS Server authentication is unavailable.",
                    }).encode("utf-8")
                    self.send_response(503)
                    self.send_header("Content-Type", "application/json; charset=utf-8")
                    self.send_header("Cache-Control", "no-store")
                    self.end_headers()
                    self.wfile.write(body)
                    return

                dashboard = api_client.get_tracker_employee_dashboard(target_d, target_d)
                timeline = api_client.get_tracker_timeline(target_d)
                # Build timeline_window from the day's shift data when available.
                _win = _timeline_window_from_segments(timeline.segments, target_d)
                _status_blocks, _app_blocks = _build_blocks_from_timeline(
                    timeline.segments, _win
                )
                official = {
                    "success": True,
                    "source": "tts-server",
                    "date": target_d.isoformat(),
                    "dashboard": dashboard.payload,
                    "timeline": timeline.payload,
                    "isFinal": timeline.is_final,
                    "finalAtUtc": timeline.final_at_utc,
                    "resultVersion": timeline.result_version,
                    "refreshedAtUtc": datetime.now().astimezone().isoformat(),
                    "status_blocks": _status_blocks,
                    "app_blocks": _app_blocks,
                    "timeline_window": _win,
                }
                body = json.dumps(official, ensure_ascii=False).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            except Exception as exc:
                from time_tracker.system.tts_api import TrackerApiError, TrackerReauthenticationRequired

                if isinstance(exc, TrackerReauthenticationRequired):
                    status = 401
                    code = "reauthentication_required"
                elif isinstance(exc, TrackerApiError):
                    status = 401 if exc.status_code == 401 else (503 if exc.is_temporary else 502)
                    code = exc.code
                else:
                    status = 502
                    code = "official_dashboard_error"
                body = json.dumps({
                    "success": False,
                    "error": code,
                    "message": str(exc),
                }).encode("utf-8")
                logger.warning("Official TTS Dashboard unavailable (%s): %s", code, exc)
                self.send_response(status)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            return

        if parsed.path == "/api/data":
            try:
                date_str = params.get("date", [None])[0]
                target_d = date.fromisoformat(date_str) if date_str else date.today()
                force_refresh = params.get("refresh", ["0"])[0] in ("1", "true", "yes")
                data = srv.dashboard_service.get_dashboard_data(
                    target_date=target_d,
                    force_refresh=force_refresh,
                )
                dash_status = data.get("status", "ok")
                is_available = dash_status in ("ok", "stale")
                http_status = 200 if is_available else (401 if dash_status == "unauthenticated" else 503)
                payload = {
                    "success": is_available,
                    "data": data,
                }
                if not is_available:
                    payload["error"] = data.get("error_code") or "official_dashboard_unavailable"
                    payload["message"] = data.get("error_message") or "TTS Server dashboard data is unavailable."
                body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                self.send_response(http_status)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-cache, no-store, must-revalidate")
                self.send_header("Referrer-Policy", "no-referrer")
                self.end_headers()
                self.wfile.write(body)
            except Exception as exc:
                logger.error("Error retrieving live dashboard data: %s", exc, exc_info=True)
                body = json.dumps({"success": False, "error": "official_dashboard_error", "message": str(exc)}).encode("utf-8")
                self.send_response(500)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            return

        if parsed.path == "/api/ping":
            body = b'{"status": "ok"}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return

        self.send_error(404, "Not Found")


class DashboardServer:
    def __init__(
        self,
        db: Database | None,
        config: Config | None,
        port: int = 0,
        api_client: TrackerApiClient | None = None,
    ) -> None:
        self.db = db
        self.config = config
        self._api_client = api_client
        self.dashboard_service = DashboardDataService(api_client)
        self.token = secrets.token_hex(16)
        self._httpd = socketserver.TCPServer(("127.0.0.1", port), _DashboardHttpHandler)
        self._httpd.dashboard_instance = self  # type: ignore
        self.port: int = self._httpd.server_address[1]
        self._thread = threading.Thread(target=self._httpd.serve_forever, name="DashboardServerThread", daemon=True)
        self._thread.start()
        logger.info("DashboardServer listening on http://127.0.0.1:%d", self.port)

    @property
    def api_client(self) -> TrackerApiClient | None:
        return self._api_client

    @api_client.setter
    def api_client(self, value: TrackerApiClient | None) -> None:
        self._api_client = value
        self.dashboard_service.api_client = value

    def get_url(self, target_date: date | None = None) -> str:
        d_param = f"&date={target_date.isoformat()}" if target_date else ""
        return f"http://127.0.0.1:{self.port}/?token={self.token}{d_param}"

    def shutdown(self) -> None:
        try:
            self._httpd.shutdown()
            self._httpd.server_close()
            logger.info("DashboardServer stopped.")
        except Exception as exc:
            logger.warning("Error stopping DashboardServer: %s", exc)


_running_dashboard_server: DashboardServer | None = None
_dashboard_server_lock = threading.Lock()


def get_or_start_dashboard_server(
    db: Database,
    config: Config,
    api_client: TrackerApiClient | None = None,
) -> DashboardServer:
    """Return active DashboardServer or spin up a new instance."""
    global _running_dashboard_server
    with _dashboard_server_lock:
        if _running_dashboard_server is None:
            _running_dashboard_server = DashboardServer(db, config, api_client=api_client)
        else:
            _running_dashboard_server.db = db
            _running_dashboard_server.config = config
            _running_dashboard_server.api_client = api_client
        return _running_dashboard_server


def clear_dashboard_cache() -> None:
    """Invalidate the live dashboard cache after an attendance change.

    ``open_dashboard`` already fetches with ``force_refresh=True``; this clears
    any cache held by an already-running dashboard server as well.
    """
    with _dashboard_server_lock:
        server = _running_dashboard_server
    if server is not None:
        server.dashboard_service.clear_cache()


def stop_dashboard_server() -> None:
    """Stop the running DashboardServer instance."""
    global _running_dashboard_server
    with _dashboard_server_lock:
        if _running_dashboard_server is not None:
            _running_dashboard_server.shutdown()
            _running_dashboard_server = None


def open_dashboard(
    db: Database | None,
    config: Config | None,
    target_date: date | None = None,
    open_browser: bool = True,
    api_client: TrackerApiClient | None = None,
) -> Path:
    """Fetch Server-authoritative dashboard data and open the visual dashboard."""
    server: DashboardServer | None = None
    if getattr(config, "enable_dashboard_server", True):
        try:
            server = get_or_start_dashboard_server(db, config, api_client=api_client)
        except Exception as exc:
            logger.warning("Could not start DashboardServer (%s); fallback to static file.", exc)

    if server is not None:
        data = server.dashboard_service.get_dashboard_data(target_date=target_date, force_refresh=True)
    else:
        data = DashboardDataService(api_client).get_dashboard_data(target_date=target_date, force_refresh=True)

    server_port = server.port if server else None
    server_token = server.token if server else None
    html_content = generate_dashboard_html(data, server_port=server_port, server_token=server_token)

    # SEC-07: the on-disk dashboard is a static snapshot; never persist the
    # live 128-bit server token there. The live copy is served by DashboardServer.
    static_content = html_content
    if server_token:
        static_content = html_content.replace(server_token, "")

    out_path = get_dashboard_html_path()
    try:
        out_path.write_text(static_content, encoding="utf-8")
        logger.info("Visual Dashboard written to %s", out_path)
    except (OSError, PermissionError) as exc:
        logger.warning(
            "Failed writing dashboard to %s (%s). Attempting temp file fallback...",
            out_path,
            exc,
        )
        temp_out = Path(tempfile.gettempdir()) / "TimeTracker_Dashboard.html"
        try:
            temp_out.write_text(static_content, encoding="utf-8")
            out_path = temp_out
            logger.info("Visual Dashboard written to fallback: %s", out_path)
        except Exception as inner_exc:
            error_msg = (
                f"Could not write Dashboard to primary path '{out_path}' nor fallback '{temp_out}': "
                f"{inner_exc}. Please verify folder write permissions or Group Policy restrictions."
            )
            logger.error(error_msg)
            raise OSError(error_msg) from exc

    if open_browser:
        try:
            if server:
                webbrowser.open(server.get_url(target_date))
            else:
                webbrowser.open(f"file://{out_path.resolve()}")
        except Exception as exc:
            logger.warning("Could not automatically launch browser for dashboard: %s", exc)

    return out_path


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    from time_tracker.core.config import load_config
    cfg = load_config()
    db = Database()
    p = open_dashboard(db, cfg)
    print(f"Dashboard opened: {p}")
