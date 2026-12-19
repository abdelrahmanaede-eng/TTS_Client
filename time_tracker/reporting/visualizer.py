"""Interactive Visual Dashboard for TimeTracker.

Provides rich visual representations of official TTS Server-computed metrics:
  1. Summary Dashboard View with:
     - 14-day history volume bar chart
     - Period Comparison (Week / Month / Year)
     - Top Applications horizontal progress bars with durations & percentages
     - Hourly stacked bar chart (hours 0..23: Work vs Meeting)
     - KPI cards (Worked, Meeting) + the Server's Overtime figure in the
       Official TTS Server tab
     - Project Breakdowns
     - Detailed Sessions & Activity Log
  2. Horizontal Interactive Timeline View (Gantt-style activity & app streams)
  3. Official TTS Server Detail View (/api/official)

All official dashboard metrics, summaries, targets, project statistics, and
historical data are retrieved from the TTS Server as the Single Source of Truth.
"""

from __future__ import annotations

import base64
import copy
import hashlib
import hmac
import http.server
import json
import logging
import re
import secrets
import socketserver
import tempfile
import threading
import time as _time
import urllib.parse
import webbrowser
from html import escape as html_escape
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from time_tracker.system.tts_api import TrackerApiClient

from time_tracker.core import crypto
from time_tracker.core.config import (
    DEFAULT_DASHBOARD_THEME,
    Config,
    get_app_dir,
    normalize_dashboard_theme,
    resolve_writable_dir,
)
from time_tracker.reporting.dashboard_template import DASHBOARD_TEMPLATE
from time_tracker.core.database import Database
from time_tracker.core.meeting_detect import MEETING_PROVIDERS
from time_tracker.localization.clock import fmt_clock, fmt_clock_hour
from time_tracker.system.tts_api import (
    TimelineMeeting,
    TimelineSegment,
    TrackerApiError,
    TrackerClientDashboard,
    TrackerReauthenticationRequired,
    parse_tracker_client_dashboard,
)

logger = logging.getLogger(__name__)


def get_dashboard_html_path() -> Path:
    """Return path for the local visual dashboard HTML file.

    The app data folder is the only normal location: the static snapshot
    contains the employee's activity data, so it stays in the private per-user
    folder (never Documents, which may be shared or synced to OneDrive).
    Temp remains a last resort for a locked-down profile.
    """
    candidates = [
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

#: Segment types the dashboard no longer paints. The product records and uploads
#: active work only, so a break or idle Segment is time the Server has nothing
#: for: drawing it would claim the Desktop reported something it never sends.
#: The time stays visible as the hatched "No activity" gap the track already
#: draws for uncovered minutes.
_UNPAINTED_SEGMENT_TYPES = frozenset({"inactive", "break"})


def _timeline_window_from_segments(
    segments: tuple[TimelineSegment, ...],
    target_date: date,
    meetings: tuple[TimelineMeeting, ...] = (),
) -> dict[str, Any] | None:
    """Derive a timeline_window dict from the Server's day bounds.

    The window is exactly the day the Server recorded: first start to last end.
    Since PR #212 an attendance meeting can be the only thing on a day, so its
    bounds join the Segments'; otherwise a phone-meeting-only day would have no
    axis even though the dashboard's status blocks carry it. It used to be
    padded by 30 minutes on each side "for breathing room", which drew an empty
    half hour before the first block and another after the last one — the axis
    ended at 17:28 on a day whose last captured minute was 16:58, and the reader
    counted that half hour as idle. A very short day still gets a 30-minute
    axis so the ruler has room.

    Falls back to None when the Server sent neither Segments nor meetings.
    """
    all_starts = [s.started_ts for s in segments if s.started_ts > 0]
    all_ends = [s.ended_ts for s in segments if s.ended_ts > 0]
    all_starts.extend(m.started_ts for m in meetings if m.started_ts > 0)
    all_ends.extend(m.ended_ts for m in meetings if m.ended_ts > 0)
    if not all_starts or not all_ends:
        return None

    win_start = min(all_starts)
    win_end = max(all_ends)
    MIN_SPAN = 1800  # a 5-minute day still needs an axis to sit on
    if win_end - win_start < MIN_SPAN:
        win_end = win_start + MIN_SPAN

    def _fmt_hm(ts: int) -> str:
        try:
            return fmt_clock(datetime.fromtimestamp(ts))
        except (OSError, OverflowError, ValueError):
            return ""

    return {
        "start_ts": win_start,
        "end_ts": win_end,
        "start_label": _fmt_hm(win_start),
        "end_label": _fmt_hm(win_end),
        "date": target_date.isoformat(),
    }


def _official_daily_trend(
    api_client: Any,
    target_date: date,
    days: int = 14,
    *,
    today: date | None = None,
) -> list[dict[str, Any]]:
    """Return the Server's per-day active/idle series for the strip.

    The Official tab asks the employee dashboard for a single day so its KPI
    cards stay day-scoped (the endpoint aggregates ``kpis`` over the requested
    range). This second, best-effort call supplies the chart series. Any failure
    yields an empty list so the tab still renders its single-day figures.

    The window is *not* "``days`` ending at the selected day". Selecting an
    earlier day used to rebuild the strip around that day, so every day after it
    vanished and the only way forward was the date controls — the summary strip
    has always stayed anchored to today, and the two now agree: six days after
    the selection, clamped to today, the selection always inside.
    """
    span = max(1, days)
    today_d = today or target_date
    end = min(target_date + timedelta(days=6), today_d)
    start = end - timedelta(days=span - 1)
    if target_date < start or target_date > end:
        # The selection is older than the clamped window: slide back to it.
        start = target_date - timedelta(days=6)
        end = start + timedelta(days=span - 1)

    def _num(value: object) -> float:
        try:
            return float(value)  # type: ignore[arg-type]
        except (TypeError, ValueError):
            return 0.0

    try:
        dashboard = api_client.get_tracker_employee_dashboard(start, end)
    except Exception as exc:  # noqa: BLE001 - the chart is optional
        logger.debug("Official daily trend unavailable: %s", exc)
        return []

    rows: list[dict[str, Any]] = []
    for row in getattr(dashboard, "days", ()) or ():
        if not isinstance(row, dict):
            continue
        day_key = row.get("date")
        if not isinstance(day_key, str) or not day_key:
            continue
        rows.append({
            "date": day_key,
            "active_minutes": _num(row.get("activeMinutes")),
            "idle_minutes": _num(row.get("idleMinutes")),
            "overtime_minutes": _num(row.get("overtimeMinutes")),
            "shift_minutes": _num(row.get("shiftMinutes")),
        })
    rows.sort(key=lambda item: item["date"])
    return rows


def _build_blocks_from_timeline(
    segments: tuple[TimelineSegment, ...],
    timeline_window: dict[str, Any] | None,
    meetings: tuple[TimelineMeeting, ...] = (),
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Convert the Server's timeline into ``status_blocks`` and ``app_blocks``.

    Returns ``(status_blocks, app_blocks)``. Both lists contain dicts that
    the JS ``renderTimeline()`` function already knows how to render:

    ``status_blocks``  — one entry per segment, type drives CSS class
        ``block-work | block-meeting`` (plus ``block-unknown`` as a last-resort
        fallback styled like work; overtime segments are hidden by the page).
        Idle and break Segments are
        skipped: see :data:`_UNPAINTED_SEGMENT_TYPES`. Since server PR #212,
        ``timeline.meetings[]`` adds attendance meetings (phone meeting logs and
        ended Click here meetings) as meeting blocks on any day — including a
        day with no Segments at all. Time already covered by a meeting Segment
        is subtracted, so one meeting is never drawn or counted twice.

    ``app_blocks``     — one entry per segment that carries an application
        name, coloured by application so the same app always gets the same
        colour within a day. Attendance meetings do not add app rows.

    Both lists also carry the Segment's ``context`` — the short label the
    Desktop captured beside the executable (``YouTube``, ``Google Meet``,
    ``owner/repo``). The dashboard prints it after the application name, so a
    browser block reads ``chrome.exe · YouTube`` instead of just ``chrome.exe``.

    ``timeline_window`` is used to compute ``start_pct`` / ``width_pct``
    (percentages across the ruler). When it is absent every block is still
    included but positioned at 0 % with a placeholder width so it is not
    silently lost.
    """
    win_start: int = int((timeline_window or {}).get("start_ts") or 0)
    win_end: int = int((timeline_window or {}).get("end_ts") or 0)
    win_span: int = max(1, win_end - win_start)

    def _pct(ts: int) -> float:
        if win_start == 0:
            return 0.0
        return max(0.0, min(100.0, (ts - win_start) / win_span * 100.0))

    def _fmt(ts: int) -> str:
        try:
            return fmt_clock(datetime.fromtimestamp(ts))
        except (OSError, OverflowError, ValueError):
            return "--:--"

    def _uncovered(ranges: list[tuple[int, int]], covered: list[tuple[int, int]]) -> list[tuple[int, int]]:
        """Subtract already-painted meeting time from an attendance meeting."""
        result: list[tuple[int, int]] = []
        for start, end in ranges:
            pieces = [(start, end)]
            for c_start, c_end in sorted(covered):
                if c_end <= start or c_start >= end:
                    continue
                next_pieces: list[tuple[int, int]] = []
                for p_start, p_end in pieces:
                    if c_end <= p_start or c_start >= p_end:
                        next_pieces.append((p_start, p_end))
                        continue
                    if p_start < c_start:
                        next_pieces.append((p_start, c_start))
                    if c_end < p_end:
                        next_pieces.append((c_end, p_end))
                pieces = next_pieces
            result.extend(piece for piece in pieces if piece[1] - piece[0] >= 1)
        return result

    status_blocks: list[dict[str, Any]] = []
    app_blocks: list[dict[str, Any]] = []
    app_colour_index: dict[str, str] = {}
    painted_meeting_spans: list[tuple[int, int]] = []

    for seg in sorted(segments, key=lambda s: s.started_ts):
        # Idle and break are not part of the product any more: this build
        # records and uploads active work only. Their Segments are dropped here
        # (not just hidden in CSS) so they cannot colour the status track or the
        # app stream; the time they covered is drawn as a hatched gap instead,
        # which is what "nothing was recorded then" actually means.
        if seg.segment_type in _UNPAINTED_SEGMENT_TYPES:
            continue
        if seg.segment_type == "meeting" and seg.ended_ts > seg.started_ts:
            painted_meeting_spans.append((seg.started_ts, seg.ended_ts))
        start_pct = _pct(seg.started_ts)
        end_pct = _pct(seg.ended_ts)
        width_pct = max(0.2, end_pct - start_pct)   # min 0.2 % so the block is visible
        duration_sec = max(0, seg.ended_ts - seg.started_ts)
        context = (getattr(seg, "context", None) or "").strip()

        # Human label for the tooltip (type + optional app name + tab label)
        type_label = seg.segment_type.capitalize()
        label_parts = [type_label]
        if seg.application:
            label_parts.append(seg.application)
        if context:
            label_parts.append(context)
        label = " — ".join(label_parts)

        status_blocks.append({
            "type": seg.segment_type,          # drives CSS class block-{type}
            "start_pct": round(start_pct, 3),
            "width_pct": round(width_pct, 3),
            "start_ts": seg.started_ts,
            "end_ts": seg.ended_ts,
            "start_time": _fmt(seg.started_ts),
            "end_time": _fmt(seg.ended_ts),
            "duration_sec": duration_sec,
            "label": label,
            "note": seg.note or "",
            "app": seg.application or "",
            "context": context,
        })

        if seg.application and seg.segment_type != "inactive":
            app_name = seg.application
            if app_name not in app_colour_index:
                idx = len(app_colour_index) % len(_APP_COLOURS)
                app_colour_index[app_name] = _APP_COLOURS[idx]
            app_blocks.append({
                "app": app_name,
                "context": context,
                "color": app_colour_index[app_name],
                "start_pct": round(start_pct, 3),
                "width_pct": round(width_pct, 3),
                "start_ts": seg.started_ts,
                "end_ts": seg.ended_ts,
                "start_time": _fmt(seg.started_ts),
                "end_time": _fmt(seg.ended_ts),
                "duration_sec": duration_sec,
            })

    # PR #212: attendance meetings live outside Segments and clientSessions.
    # Draw only the part no meeting Segment already painted; a client meeting
    # that was later confirmed by the phone therefore stays one visible block.
    for meeting in sorted(meetings, key=lambda m: m.started_ts):
        for start_ts, end_ts in _uncovered(
            [(meeting.started_ts, meeting.ended_ts)], painted_meeting_spans
        ):
            start_pct = _pct(start_ts)
            end_pct = _pct(end_ts)
            label_parts = ["Meeting"]
            # The renderer prints `context` next to the block label. For an
            # attendance meeting the only useful detail the Server sends is
            # its project, so show it there instead of leaving a bare "Meeting".
            detail = ""
            if meeting.project_id:
                label_parts.append(f"Project {meeting.project_id}")
                detail = f"Project {meeting.project_id}"
            status_blocks.append({
                "type": "meeting",
                "start_pct": round(start_pct, 3),
                "width_pct": round(max(0.2, end_pct - start_pct), 3),
                "start_ts": start_ts,
                "end_ts": end_ts,
                "start_time": _fmt(start_ts),
                "end_time": _fmt(end_ts),
                "duration_sec": end_ts - start_ts,
                "label": " — ".join(label_parts),
                "note": "",
                "app": "",
                "context": detail,
                "source": "attendance",
                "attendance_id": meeting.attendance_id,
                "project_id": meeting.project_id,
            })

    status_blocks.sort(key=lambda block: block["start_ts"])
    return status_blocks, app_blocks


# ---------------------------------------------------------------------------
# Live overlay: the meeting that is still running
# ---------------------------------------------------------------------------
#
# A meeting reaches the Server only after the client closes its local session
# and uploads it (``Database.sync_client_session_outbox``: "A session is
# enqueued once its ``end_ts`` is set"). Until then the Server keeps reporting
# the same minutes as ordinary work, so the last stretch of the status track
# read "Work" while the employee was still sitting in the call.
#
# The open local session is already in the tracker's database while the call
# runs, so the local dashboard can paint it immediately. This is display-only:
# no Server figure is recalculated or replaced; the block simply overlays the
# timeline until the closed session arrives from the Server and the overlay
# stops (there is no open session left to draw).


def _open_local_meeting(
    db: Database | None,
    target_date: date,
    now_ts: int | None = None,
) -> dict[str, Any] | None:
    """Return the still-open local meeting session for ``target_date``, or None."""
    if db is None:
        return None
    try:
        session = db.get_open_session("meeting")
    except Exception as exc:  # noqa: BLE001 - a dashboard read must never fail
        logger.debug("Could not read the open local meeting: %s", exc)
        return None
    if not session:
        return None
    try:
        start_ts = int(session.get("start_ts") or 0)
    except (TypeError, ValueError):
        return None
    now = int(now_ts if now_ts is not None else _time.time())
    if start_ts <= 0 or now <= start_ts:
        return None
    try:
        if datetime.fromtimestamp(start_ts).date() != target_date:
            return None
    except (OSError, OverflowError, ValueError):
        return None

    note = str(session.get("note") or "")
    provider = ""
    for candidate in sorted(MEETING_PROVIDERS, key=len, reverse=True):
        if candidate in note:
            provider = candidate
            break
    return {
        "start_ts": start_ts,
        "end_ts": now,
        "note": note,
        "context": provider,
        "reason": str(session.get("reason") or "auto_detected"),
    }


def _overlay_meeting_blocks(
    blocks: list[dict[str, Any]],
    *,
    start_ts: int,
    end_ts: int,
    note: str = "",
    context: str = "",
    reason: str = "auto_detected",
    window: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Return ``blocks`` with a live meeting painted over ``[start_ts, end_ts]``.

    Overlapping non-meeting blocks are trimmed (or split) to the part outside
    the meeting so one minute is never painted with two states. If the Server
    already reports a meeting over that stretch the blocks are returned as they
    are — the Server's own block wins, so a closed meeting is never duplicated.
    """
    if end_ts <= start_ts:
        return blocks

    def _span(block: dict[str, Any]) -> tuple[int, int]:
        try:
            return int(block.get("start_ts") or 0), int(block.get("end_ts") or 0)
        except (TypeError, ValueError):
            return 0, 0

    for block in blocks:
        b_start, b_end = _span(block)
        if b_end <= start_ts or b_start >= end_ts or b_end <= b_start:
            continue
        if str(block.get("type") or "").strip().lower() in ("meeting", "meetings"):
            return blocks

    win_start = int((window or {}).get("start_ts") or 0)
    win_end = int((window or {}).get("end_ts") or 0)
    if win_start <= 0 or win_end <= win_start:
        starts = [s for s, _e in (_span(b) for b in blocks) if s > 0] + [start_ts]
        ends = [e for _s, e in (_span(b) for b in blocks) if e > 0] + [end_ts]
        win_start, win_end = min(starts), max(ends)
    win_span = max(1, win_end - win_start)

    def _pct(ts: int) -> float:
        return max(0.0, min(100.0, (ts - win_start) / win_span * 100.0))

    def _fmt(ts: int) -> str:
        try:
            return fmt_clock(datetime.fromtimestamp(ts))
        except (OSError, OverflowError, ValueError):
            return "--:--"

    def _piece(block: dict[str, Any], piece_start: int, piece_end: int) -> dict[str, Any]:
        piece = dict(block)
        piece["start_ts"] = piece_start
        piece["end_ts"] = piece_end
        piece["duration_sec"] = piece_end - piece_start
        piece["start_time"] = _fmt(piece_start)
        piece["end_time"] = _fmt(piece_end)
        piece["start_pct"] = round(_pct(piece_start), 3)
        piece["width_pct"] = round(max(0.2, _pct(piece_end) - _pct(piece_start)), 3)
        return piece

    result: list[dict[str, Any]] = []
    for block in blocks:
        b_start, b_end = _span(block)
        if b_end <= b_start or b_end <= start_ts or b_start >= end_ts:
            result.append(block)
            continue
        if b_start < start_ts:
            result.append(_piece(block, b_start, start_ts))
        if b_end > end_ts:
            result.append(_piece(block, end_ts, b_end))

    result.append({
        "type": "meeting",
        "label": "Meeting",
        "start_ts": start_ts,
        "end_ts": end_ts,
        "duration_sec": end_ts - start_ts,
        "start_time": _fmt(start_ts),
        "end_time": _fmt(end_ts),
        "start_pct": round(_pct(start_ts), 3),
        "width_pct": round(max(0.2, _pct(end_ts) - _pct(start_ts)), 3),
        "note": note,
        "reason": reason,
        "app": "",
        "context": context,
        "in_progress": True,
        "claim_status": "in_progress",
        "counted": False,
    })
    result.sort(key=lambda block: int(block.get("start_ts") or 0))
    return result


def _dashboard_day_for(
    data: dict[str, Any],
    target_date: date | None,
    service: "DashboardDataService | None" = None,
) -> date:
    """Resolve the day a dashboard payload describes (Server-zone aware)."""
    raw = str(data.get("selected_date") or data.get("date_str") or "")
    try:
        return date.fromisoformat(raw)
    except ValueError:
        if target_date is not None:
            return target_date
        return service.today() if service is not None else date.today()


def _overlay_open_meeting_on_payload(
    data: dict[str, Any],
    target_date: date,
    db: Database | None,
    *,
    now_ts: int | None = None,
) -> dict[str, Any]:
    """Overlay the still-open local meeting on a dashboard day payload."""
    meeting = _open_local_meeting(db, target_date, now_ts)
    if meeting is None:
        return data
    date_str = target_date.isoformat()
    days = data.get("days")
    day_targets: list[dict[str, Any]] = []
    if isinstance(days, dict) and isinstance(days.get(date_str), dict):
        day_targets.append(days[date_str])
    if data.get("date_str") == date_str and all(data is not d for d in day_targets):
        day_targets.append(data)
    for day in day_targets:
        blocks = day.get("status_blocks")
        if not isinstance(blocks, list):
            blocks = []
        window = day.get("timeline_window") if isinstance(day.get("timeline_window"), dict) else None
        merged = _overlay_meeting_blocks(
            blocks,
            start_ts=meeting["start_ts"],
            end_ts=meeting["end_ts"],
            note=meeting["note"],
            context=meeting["context"],
            reason=meeting["reason"],
            window=window,
        )
        if merged is not blocks:
            day["status_blocks"] = merged
            day["has_activity"] = True
    return data


def _overlay_open_meeting_on_official(
    official: dict[str, Any],
    target_date: date,
    db: Database | None,
    *,
    now_ts: int | None = None,
) -> dict[str, Any]:
    """Overlay the still-open local meeting on the ``/api/official`` reply."""
    meeting = _open_local_meeting(db, target_date, now_ts)
    if meeting is None:
        return official
    blocks = official.get("status_blocks")
    if not isinstance(blocks, list):
        blocks = []
    window = official.get("timeline_window") if isinstance(official.get("timeline_window"), dict) else None
    official["status_blocks"] = _overlay_meeting_blocks(
        blocks,
        start_ts=meeting["start_ts"],
        end_ts=meeting["end_ts"],
        note=meeting["note"],
        context=meeting["context"],
        reason=meeting["reason"],
        window=window,
    )
    return official


def _attach_local_app_contexts(
    data: dict[str, Any],
    db: Database | None,
) -> dict[str, Any]:
    """Attach local browser-tab labels as a display-only fallback.

    Older Server payloads (and days recorded before the Server advertised
    ``activityContextEnabled``) return a browser row such as ``chrome.exe``
    without any ``context``, so the Top Applications card had no tab line under
    it even though the Desktop had captured the titles locally.  The Server
    stays authoritative for every number: this only adds ``app_contexts``
    weights (event counts) that the page uses to label an app whose rows carry
    no ``context`` at all.  An app that already has Server contexts is left
    untouched.
    """
    if db is None or not isinstance(data, dict):
        return data
    days = data.get("days")
    if not isinstance(days, dict) or not days:
        return data
    dates = sorted(
        key for key in days
        if isinstance(key, str) and len(key) == 10 and key[4] == "-" and key[7] == "-"
    )
    if not dates:
        return data
    try:
        counts = db.get_context_counts_by_day(dates[0], dates[-1])
    except Exception as exc:  # noqa: BLE001 - labels are optional
        logger.debug("Local app contexts unavailable: %s", exc)
        return data
    if not counts:
        return data

    attached: dict[str, dict[str, list[dict[str, Any]]]] = {}
    for date_str, day in days.items():
        if not isinstance(day, dict):
            continue
        usage = day.get("app_usage")
        if not isinstance(usage, list) or not usage:
            continue
        server_apps: dict[str, bool] = {}
        for row in usage:
            if not isinstance(row, dict):
                continue
            name = str(row.get("app_name") or "").strip()
            if not name:
                continue
            key = name.lower()
            server_apps[key] = server_apps.get(key, False) or bool(
                str(row.get("context") or "").strip()
            )
        day_counts = counts.get(date_str) or {}
        local: dict[str, list[dict[str, Any]]] = {}
        for app_name, ctx_counts in day_counts.items():
            key = str(app_name).strip().lower()
            if not key or key not in server_apps or server_apps[key]:
                continue
            rows = [
                {"context": str(ctx), "weight": int(weight)}
                for ctx, weight in sorted(
                    ctx_counts.items(), key=lambda item: item[1], reverse=True
                )
                if str(ctx).strip() and int(weight) > 0
            ]
            if rows:
                local[str(app_name)] = rows
        if local:
            day["app_contexts"] = local
            attached[date_str] = local

    if attached:
        selected = str(data.get("selected_date") or "")
        if selected in attached:
            data["app_contexts"] = attached[selected]
    return data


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
                "label": fmt_clock_hour(h),
                "worked_min": 0.0,
                "meeting_min": 0.0,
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
    #
    # The Server sends snake_case (``is_final``/``final_at_utc``/
    # ``result_version``); this used to read only the camelCase spellings and
    # then overwrite the correct keys with ``None``, so the "final" badge never
    # appeared even though the payload said ``is_final: true`` (INT-036).
    # Snake_case wins, camelCase stays as a fallback for older payloads.
    selected_day = days.get(selected_date, {}) or {}

    def _finality(*keys: str) -> Any:
        for source in (selected_day, raw):
            for key in keys:
                if key in source and source[key] is not None:
                    return source[key]
        return None

    raw["is_final"] = _optional_bool_from_payload(_finality("is_final", "isFinal"))
    raw["final_at_utc"] = _finality("final_at_utc", "finalAtUtc")
    raw["result_version"] = _finality("result_version", "resultVersion")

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

    MAX_CACHE_ENTRIES = 60

    def __init__(
        self,
        api_client: TrackerApiClient | None = None,
        *,
        cache_ttl_seconds: float = 30.0,
    ) -> None:
        self._api_client = api_client
        self.cache_ttl_seconds = float(cache_ttl_seconds)
        self._cache: dict[str, _CachedDashboardSnapshot] = {}
        self._cache_lock = threading.Lock()
        # One lock per cache key (identity + date): a background poll for one
        # day must not hold up a day the employee just clicked. A single
        # global lock serialised every Server call in the whole dashboard.
        self._fetch_locks: dict[str, threading.Lock] = {}
        self._fetch_locks_guard = threading.Lock()
        #: The zone the Server reported last (the employee's shift zone). It
        #: defines "today" here so the Desktop and the Admin dashboard agree,
        #: even on a device set to another zone.
        self._server_zone: str | None = None

    def _fetch_lock_for(self, key: str) -> threading.Lock:
        with self._fetch_locks_guard:
            lock = self._fetch_locks.get(key)
            if lock is None:
                lock = threading.Lock()
                self._fetch_locks[key] = lock
            return lock

    @property
    def api_client(self) -> TrackerApiClient | None:
        return self._api_client

    @api_client.setter
    def api_client(self, value: TrackerApiClient | None) -> None:
        with self._cache_lock:
            if value is not self._api_client:
                self._cache.clear()
                self._server_zone = None
                with self._fetch_locks_guard:
                    self._fetch_locks.clear()
            self._api_client = value

    def clear_cache(self) -> None:
        with self._cache_lock:
            self._cache.clear()
            self._server_zone = None
            with self._fetch_locks_guard:
                self._fetch_locks.clear()

    def today(self) -> date:
        """Today in the Server's zone, falling back to the device date.

        The Server owns the day boundary (the employee's plan zone). Using the
        device date here asked for "tomorrow" on a device ahead of the plan
        zone, and the dashboard answered with an empty day.
        """
        with self._cache_lock:
            zone_id = self._server_zone
        if zone_id:
            try:
                from zoneinfo import ZoneInfo

                return datetime.now(ZoneInfo(zone_id)).date()
            except Exception:
                logger.debug("Unusable Server zone %r for the dashboard date.", zone_id)
        return date.today()

    @staticmethod
    def _fetch_dashboard_with_retry(
        client: "TrackerApiClient",
        *,
        target_date: date | None,
        time_zone_id: str | None,
    ) -> Any:
        """Fetch the dashboard, retrying once after a transient network error.

        The Server recomputes the dashboard lazily, so the first request after
        a deploy can be slow enough to lose the connection even with the
        extended dashboard timeout. One silent retry turns that into a slightly
        slower load instead of an error card (INT-003).
        """
        try:
            return client.get_client_dashboard(
                target_date=target_date,
                time_zone_id=time_zone_id,
            )
        except TrackerApiError as exc:
            if exc.code != "network_error":
                raise
            logger.info("Dashboard fetch lost the connection; retrying once.")
            return client.get_client_dashboard(
                target_date=target_date,
                time_zone_id=time_zone_id,
            )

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
        d = target_date or self.today()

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

        with self._fetch_lock_for(key):
            now_mono = _time.monotonic()
            if not force_refresh:
                with self._cache_lock:
                    cached = self._cache.get(key)
                    if cached is not None and (now_mono - cached.fetched_monotonic) < self.cache_ttl_seconds:
                        return copy.deepcopy(cached.payload)

            try:
                raw_result = self._fetch_dashboard_with_retry(
                    client,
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
                    if dto.time_zone_id:
                        self._server_zone = dto.time_zone_id
                normalized["server_today"] = self.today().isoformat()
                with self._cache_lock:
                    if key not in self._cache and len(self._cache) >= self.MAX_CACHE_ENTRIES:
                        oldest_key = min(
                            self._cache,
                            key=lambda k: self._cache[k].fetched_monotonic,
                        )
                        del self._cache[oldest_key]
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


_INLINE_SCRIPT_RE = re.compile(r"<script(?![^>]*\bsrc=)[^>]*>(.*?)</script>", re.IGNORECASE | re.DOTALL)


def _inline_script_hashes(html: str) -> list[str]:
    """CSP source expressions (``'sha256-...'``) for every inline script block.

    Hashing the blocks lets the page run its own inline scripts while the CSP
    refuses any other inline script, which removes the XSS hole that
    ``'unsafe-inline'`` opened.
    """
    hashes: list[str] = []
    for match in _INLINE_SCRIPT_RE.finditer(html):
        body = match.group(1)
        digest = hashlib.sha256(body.encode("utf-8")).digest()
        token = "'sha256-" + base64.b64encode(digest).decode("ascii") + "'"
        if token not in hashes:
            hashes.append(token)
    return hashes


def build_dashboard_csp(html: str) -> str:
    """Build the page's Content-Security-Policy for the given generated HTML."""
    script_sources = " ".join(_inline_script_hashes(html)) or "'none'"
    return (
        "default-src 'none'; "
        f"script-src {script_sources}; "
        f"script-src-elem {script_sources}; "
        "script-src-attr 'none'; "
        "style-src 'unsafe-inline'; "
        "img-src data:; "
        "connect-src http://127.0.0.1:* http://localhost:*; "
        "font-src data:; "
        "object-src 'none'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
    )


def generate_dashboard_html(
    data: dict[str, Any],
    server_port: int | None = None,
    server_token: str | None = None,
    theme: str = DEFAULT_DASHBOARD_THEME,
) -> str:
    """Generate the complete self-contained HTML page string.

    The markup lives in :mod:`time_tracker.reporting.dashboard_template` as a
    plain (non f-string) template, so CSS braces and JS template literals stay
    readable and cannot be broken by brace-escaping mistakes. Values are
    injected through unique ``__TT_*__`` placeholders.
    """
    # Escape "</" so a note or project name containing "</script>" cannot close
    # the payload script block (B22). User text is rendered with textContent.
    data_json = json.dumps(data).replace("</", "<\\/")

    def _txt(key: str, fallback: str) -> str:
        value = data.get(key)
        return html_escape(str(value)) if value not in (None, "") else fallback

    html = DASHBOARD_TEMPLATE
    # Small scalar placeholders first, the JSON payload last: a payload value
    # can never be mistaken for one of the remaining placeholders.
    html = html.replace("__TT_THEME__", normalize_dashboard_theme(theme))
    html = html.replace("__TT_SERVER_PORT__", "null" if server_port is None else str(int(server_port)))
    html = html.replace("__TT_SERVER_TOKEN__", json.dumps(server_token or ""))
    html = html.replace("__TT_DATE_DISPLAY__", _txt("date_display", _txt("date_str", "")))
    html = html.replace("__TT_WORKED__", _txt("worked_formatted", "0h 00m"))
    html = html.replace("__TT_MEETING__", _txt("meeting_formatted", "0h 00m"))
    html = html.replace("__TT_DATA_JSON__", data_json)
    # The CSP is computed last, from the final inline script bodies.
    html = html.replace("__TT_CSP__", build_dashboard_csp(html))
    return html


def _fetch_official_sources(
    api_client: Any,
    target_date: date,
    *,
    today: date | None = None,
) -> tuple[Any, Any, list[dict[str, Any]]]:
    """Run the Official tab's three Server reads concurrently.

    The day dashboard, the day timeline and the 14-day trend share no state, so
    waiting for them one after the other only added their latencies together:
    with a single Server call in the tens of seconds, the tab used to open after
    the *sum* of three round-trips. Running them side by side makes the wait the
    slowest one instead.

    This adds no new concurrency to the client: the page already asks for
    ``/api/official``, ``/api/data`` and ``/api/ping`` at the same time, and the
    server is a ``ThreadingTCPServer``, so the same client object is already used
    from several request threads.

    The trend call is best-effort and swallows its own errors; an exception from
    either mandatory call propagates unchanged.
    """
    with ThreadPoolExecutor(
        max_workers=3, thread_name_prefix="dash-official"
    ) as pool:
        # Lambdas, not bound methods: the attribute lookup has to happen inside
        # the worker so a client that lacks one of the three reads fails at
        # ``result()`` — in the priority order below — instead of at submit
        # time, where it would mask the real Server error.
        dashboard_future = pool.submit(
            lambda: api_client.get_tracker_employee_dashboard(target_date, target_date)
        )
        timeline_future = pool.submit(
            lambda: api_client.get_tracker_timeline(target_date)
        )
        trend_future = pool.submit(_official_daily_trend, api_client, target_date, today=today)
        # The day dashboard is the one the tab cannot render without, so its
        # failure is the one reported when several calls fail at once.
        dashboard = dashboard_future.result()
        timeline = timeline_future.result()
        return dashboard, timeline, trend_future.result()


def _is_client_disconnect(exc: BaseException) -> bool:
    """True when the browser closed the loopback connection mid-response.

    A closed tab, a page reload or a fetch the page gave up on aborts the
    socket while the Server is still writing (WinError 10053/10054). That is
    normal client behaviour, not a dashboard failure, so it must be logged at
    DEBUG instead of an ERROR with a traceback (it used to flood the error log
    every time the page was closed while the Server was still fetching data).
    """
    if isinstance(exc, (BrokenPipeError, ConnectionAbortedError, ConnectionResetError)):
        return True
    return isinstance(exc, OSError) and getattr(exc, "winerror", None) in (10053, 10054, 10058)


class _DashboardHttpHandler(http.server.BaseHTTPRequestHandler):
    #: A stalled client cannot pin a worker thread forever (slowloris guard).
    timeout = 15

    def end_headers(self) -> None:
        # Added to every response (including send_error) in one place.
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Cross-Origin-Resource-Policy", "same-origin")
        self.send_header("Cross-Origin-Opener-Policy", "same-origin")
        self.send_header("Permissions-Policy", "geolocation=(), microphone=(), camera=()")
        self.send_header("Referrer-Policy", "no-referrer")
        super().end_headers()

    def log_message(self, format: str, *args: Any) -> None:
        # SEC-07: never write the bearer token to the dashboard access log.
        safe = tuple(
            str(a).split("?")[0] if isinstance(a, str) and "token=" in a.lower() else a
            for a in args
        )
        logger.debug("DashboardServer: %s - " + format, self.client_address[0], *safe)

    def do_GET(self) -> None:
        try:
            self._handle_get()
        except (BrokenPipeError, ConnectionAbortedError, ConnectionResetError) as exc:
            logger.debug(
                "Dashboard client disconnected before the response was complete (%s): %s",
                self.path.split("?")[0],
                exc,
            )

    def _send_official(self, official: dict[str, Any]) -> None:
        """Write one ``/api/official`` payload (fresh or briefly cached)."""
        body = json.dumps(official, ensure_ascii=False).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _handle_get(self) -> None:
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
        # The page reload path carries the token in a server-specific path
        # prefix (/s/<token>/...).  It is scoped to this server's port, unlike
        # a 127.0.0.1 cookie which the browser sends to *every* local port.
        route = parsed.path
        path_token = ""
        if route.startswith("/s/"):
            candidate, _, remainder = route[3:].partition("/")
            path_token = urllib.parse.unquote(candidate)
            route = "/" + remainder
        # Prefer the Authorization header; query tokens leak into history/logs.
        auth = (self.headers.get("Authorization") or "").strip()
        token = auth[7:].strip() if auth.lower().startswith("bearer ") else ""
        if not token:
            token = path_token
        if not token:
            token = params.get("token", [""])[0]

        expected_token = getattr(srv, "token", "")
        # Constant-time comparison: a plain ``!=`` leaks how many leading bytes
        # matched, which is only theoretical on a loopback socket but costs one
        # import to remove.
        if not token or not hmac.compare_digest(token, expected_token):
            self.send_response(401)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.end_headers()
            self.wfile.write(b'{"error": "Unauthorized: invalid or missing token"}')
            return

        if route in ("/", "/dashboard"):
            date_str = params.get("date", [None])[0]
            try:
                # No date asked: let the service resolve "today" in the Server's
                # zone, so the page never opens on a day the Server calls empty.
                target_d = date.fromisoformat(date_str) if date_str else None
            except ValueError:
                self.send_error(400, "Invalid date format; expected YYYY-MM-DD")
                return
            try:
                data = srv.dashboard_service.get_dashboard_data(target_date=target_d)
                _overlay_open_meeting_on_payload(
                    data,
                    _dashboard_day_for(data, target_d, srv.dashboard_service),
                    getattr(srv, "db", None),
                )
                _attach_local_app_contexts(data, getattr(srv, "db", None))
                html_str = generate_dashboard_html(
                    data,
                    server_port=srv.port,
                    server_token=srv.token,
                    theme=getattr(srv, "theme", DEFAULT_DASHBOARD_THEME),
                )
                html_bytes = html_str.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(html_bytes)))
                self.send_header("Cache-Control", "no-cache, no-store, must-revalidate")
                self.send_header("Referrer-Policy", "no-referrer")
                self.end_headers()
                self.wfile.write(html_bytes)
            except Exception as exc:
                if _is_client_disconnect(exc):
                    logger.debug("Dashboard client left before the page was sent: %s", exc)
                    return
                logger.error("Error generating live dashboard HTML: %s", exc, exc_info=True)
                try:
                    self.send_error(500, "Error generating the dashboard")
                except OSError:
                    logger.debug("Dashboard client was already gone when the 500 was sent.")
            return

        if route == "/api/official":
            date_str = params.get("date", [None])[0]
            try:
                target_d = (
                    date.fromisoformat(date_str)
                    if date_str
                    else srv.dashboard_service.today()
                )
            except ValueError:
                body = json.dumps({
                    "success": False,
                    "error": "invalid_date",
                    "message": "Invalid date format; expected YYYY-MM-DD.",
                }).encode("utf-8")
                self.send_response(400)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            try:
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

                dashboard, timeline, trend = _fetch_official_sources(
                    api_client, target_d, today=srv.dashboard_service.today()
                )
                # Build the ruler and tracks from the Server's timeline. A
                # PR #212 meeting can be the only thing on the day, so it joins
                # the Segments here; a duck-typed older reply with no meetings
                # attribute keeps the previous result.
                _meetings = getattr(timeline, "meetings", ())
                _win = _timeline_window_from_segments(
                    timeline.segments, target_d, _meetings
                )
                _status_blocks, _app_blocks = _build_blocks_from_timeline(
                    timeline.segments, _win, _meetings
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
                    "trend": trend,
                }
                _overlay_open_meeting_on_official(
                    official,
                    target_d,
                    getattr(srv, "db", None),
                )
                self._send_official(official)
            except Exception as exc:
                if _is_client_disconnect(exc):
                    logger.debug("Dashboard client left before /api/official was sent: %s", exc)
                    return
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
                    "message": "The TTS Server dashboard is unavailable.",
                }).encode("utf-8")
                logger.warning("Official TTS Dashboard unavailable (%s): %s", code, exc)
                self.send_response(status)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            return

        if route == "/api/data":
            date_str = params.get("date", [None])[0]
            try:
                target_d = date.fromisoformat(date_str) if date_str else None
            except ValueError:
                body = json.dumps({
                    "success": False,
                    "error": "invalid_date",
                    "message": "Invalid date format; expected YYYY-MM-DD.",
                }).encode("utf-8")
                self.send_response(400)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            try:
                force_refresh = params.get("refresh", ["0"])[0] in ("1", "true", "yes")
                data = srv.dashboard_service.get_dashboard_data(
                    target_date=target_d,
                    force_refresh=force_refresh,
                )
                _overlay_open_meeting_on_payload(
                    data,
                    _dashboard_day_for(data, target_d, srv.dashboard_service),
                    getattr(srv, "db", None),
                )
                _attach_local_app_contexts(data, getattr(srv, "db", None))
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
                if _is_client_disconnect(exc):
                    logger.debug("Dashboard client left before /api/data was sent: %s", exc)
                    return
                logger.error("Error retrieving live dashboard data: %s", exc, exc_info=True)
                body = json.dumps({
                    "success": False,
                    "error": "official_dashboard_error",
                    "message": "The dashboard data is unavailable.",
                }).encode("utf-8")
                try:
                    self.send_response(500)
                    self.send_header("Content-Type", "application/json; charset=utf-8")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                except OSError:
                    logger.debug("Dashboard client was already gone when the 500 was sent.")
            return

        if route == "/api/ping":
            body = b'{"status": "ok"}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return

        self.send_error(404, "Not Found")


class _ThreadingDashboardServer(socketserver.ThreadingTCPServer):
    """One thread per request.

    The page asks for ``/api/official`` (three Server calls), ``/api/data`` and
    ``/api/ping`` at once, and a single Server call can take tens of seconds.
    With the previous single-threaded server the page serialised all of them and
    one slow call made the rest look dead.
    """

    daemon_threads = True
    allow_reuse_address = True
    request_queue_size = 16


class DashboardServer:
    MAX_CACHE_ENTRIES = 60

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
        self.theme = normalize_dashboard_theme(getattr(config, "dashboard_theme", DEFAULT_DASHBOARD_THEME))
        self._httpd = _ThreadingDashboardServer(("127.0.0.1", port), _DashboardHttpHandler)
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

    # Open the browser before the Server round-trip: the page request and this
    # thread then share one fetch (per-key lock + cache) while the tab appears
    # immediately instead of after the whole Server call.
    browser_opened = False
    if open_browser and server is not None:
        try:
            webbrowser.open(server.get_url(target_date))
            browser_opened = True
        except Exception as exc:
            logger.warning("Could not automatically launch browser for dashboard: %s", exc)

    if server is not None:
        data = server.dashboard_service.get_dashboard_data(target_date=target_date)
        _overlay_open_meeting_on_payload(
            data,
            _dashboard_day_for(data, target_date, server.dashboard_service),
            db,
        )
        _attach_local_app_contexts(data, db)
    else:
        data = DashboardDataService(api_client).get_dashboard_data(target_date=target_date, force_refresh=True)
        _overlay_open_meeting_on_payload(
            data,
            _dashboard_day_for(data, target_date),
            db,
        )
        _attach_local_app_contexts(data, db)

    server_port = server.port if server else None
    server_token = server.token if server else None
    html_content = generate_dashboard_html(
        data,
        server_port=server_port,
        server_token=server_token,
        theme=getattr(config, "dashboard_theme", DEFAULT_DASHBOARD_THEME),
    )

    # SEC-07: the on-disk dashboard is a static snapshot; never persist the
    # live 128-bit server token there. Regenerate without the token/port so the
    # CSP hashes match the final script bodies too.
    static_content = html_content
    if server_token:
        static_content = generate_dashboard_html(
            data,
            server_port=None,
            server_token=None,
            theme=getattr(config, "dashboard_theme", DEFAULT_DASHBOARD_THEME),
        )

    out_path = get_dashboard_html_path()
    try:
        out_path.write_text(static_content, encoding="utf-8")
        crypto.restrict_to_current_user(out_path)
        logger.info("Visual Dashboard written to %s", out_path)
    except (OSError, PermissionError) as exc:
        logger.warning(
            "Failed writing dashboard to %s (%s); retrying in the app data folder...",
            out_path,
            exc,
        )
        fallback_dir = get_app_dir() / "Dashboard"
        fallback_dir.mkdir(parents=True, exist_ok=True)
        temp_out = fallback_dir / "Dashboard.html"
        try:
            temp_out.write_text(static_content, encoding="utf-8")
            crypto.restrict_to_current_user(temp_out)
            out_path = temp_out
            logger.info("Visual Dashboard written to fallback: %s", out_path)
        except Exception as inner_exc:
            error_msg = (
                f"Could not write Dashboard to primary path '{out_path}' nor fallback '{temp_out}': "
                f"{inner_exc}. Please verify folder write permissions or Group Policy restrictions."
            )
            logger.error(error_msg)
            raise OSError(error_msg) from exc

    if open_browser and not browser_opened:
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
