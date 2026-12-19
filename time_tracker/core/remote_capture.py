"""Durable Remote Work Segment collection (approved Phase 1 behavior).

The collector turns the existing local activity evidence into immutable
application Segments for the *active Server Remote Work session only*:

- it reads events that already carry the authoritative ``remote_attendance_id``;
- it never attributes local activity to a Server project itself;
- it persists each Segment with a stable UUID and queues it in the Outbox in
  the same logical step, so a crash cannot lose it;
- it advances a persisted cursor so a restart never duplicates a Segment.

A meeting is a property of the *time window*, not of the foreground app: when a
meeting session is open, every Segment inside it carries ``isMeeting: true``
even if VS Code or WhatsApp was in front. The ``application``/``context`` fields
still describe what the employee actually used, so the timeline can show both
the call and the activity inside it.

``trackerAllowed`` used to gate collection here; decision 1a (2026-12-12) made
the Server's open session the only authority, so it is still stored and
reported but no longer filters anything.
"""

from __future__ import annotations

import logging
import sqlite3
import uuid
from datetime import datetime, timezone
from typing import Any

from time_tracker.core.database import Database
from time_tracker.core.meeting_detect import MEETING_PROVIDERS, meeting_provider_for
from time_tracker.core.remote_segments import RemoteActivitySegment, build_continuous_remote_segments

logger = logging.getLogger(__name__)

CURSOR_SETTING = "remote_segment_cursor_epoch"
MAX_SEGMENT_SECONDS = 24 * 60 * 60


def epoch_from_utc(value: str | None) -> int | None:
    """Convert an ISO-8601 UTC string to Unix seconds, tolerating bad input."""
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        return None
    return int(parsed.astimezone(timezone.utc).timestamp())


def attendance_id_value(raw: object) -> int | str:
    """Return the Server ``attendanceId`` value without changing its identity."""
    text = str(raw).strip()
    if text.isdigit():
        return int(text)
    return text


def segment_wire_payload(
    *,
    segment_id: str,
    attendance_id: object,
    application: str | None,
    start_utc: str,
    end_utc: str,
    context: str | None = None,
    is_meeting: bool = False,
    meeting_provider: str | None = None,
) -> dict[str, Any]:
    """Build the immutable wire payload for one Segment.

    The client never sends a project ID: the Server derives the project from
    the attendance session (contract Appendix B / C.2).

    ``context`` / ``isMeeting`` / ``meetingProvider`` are **additive optional**
    fields and are only added when the Server advertises
    ``activityContextEnabled`` in its settings, so a Server that predates them
    receives exactly the payload it always received. ``context`` is the short
    browser-tab label (``YouTube``); it is never a window title, a URL or a page
    body. See ``docs/SERVER_CHANGES_ACTIVITY_CONTEXT.md``.
    """
    payload: dict[str, Any] = {
        "segmentId": segment_id,
        "attendanceId": attendance_id_value(attendance_id),
        "application": application,
        "startedAtUtc": start_utc,
        "endedAtUtc": end_utc,
    }
    if context:
        payload["context"] = context
        payload["isMeeting"] = bool(is_meeting)
        if is_meeting and meeting_provider:
            payload["meetingProvider"] = meeting_provider
    elif is_meeting:
        # The window is a meeting but the foreground app is not a browser (or
        # has no page label). The Server's activity-state row must still show
        # the call, and the application row keeps saying what was really used.
        # Callers only pass True when activityContextEnabled was advertised.
        payload["isMeeting"] = True
        if meeting_provider:
            payload["meetingProvider"] = meeting_provider
    return payload


def split_segment_window(
    start_epoch: int,
    end_epoch: int,
    window_start_epoch: int,
    window_end_epoch: int,
) -> tuple[int, int] | None:
    """Clip a Segment to a session window; ``None`` when nothing remains.

    Segments shorter than one second are invalid for the Server, so they are
    dropped instead of uploaded.
    """
    start = max(int(start_epoch), int(window_start_epoch))
    end = min(int(end_epoch), int(window_end_epoch))
    if end - start < 1:
        return None
    return start, end


class RemoteSegmentCollector:
    """Incrementally collect Segments for the authoritative Remote Work session."""

    def __init__(
        self, db: Database, *, grace_seconds: int = 180, include_context: bool = False
    ) -> None:
        self.db = db
        self.grace_seconds = max(1, int(grace_seconds))
        #: Mirror of the Server's ``activityContextEnabled`` capability. ``False``
        #: means the Server does not know the ``context`` field yet, so Segments
        #: are neither split by tab nor labelled with one.
        self.include_context = bool(include_context)

    def _cursor(self, fallback_epoch: int | None) -> int:
        raw = self.db.get_setting(CURSOR_SETTING)
        try:
            cursor = int(raw) if raw not in (None, "") else 0
        except (TypeError, ValueError):
            cursor = 0
        if fallback_epoch is not None and cursor < int(fallback_epoch):
            return int(fallback_epoch)
        return cursor

    def _store_cursor(self, epoch: int) -> None:
        self.db.set_setting(CURSOR_SETTING, str(int(epoch)))

    def discard(self, attendance_id: str) -> int:
        """Delete every held event/Segment for a prohibited session."""
        removed = self.db.discard_remote_activity(str(attendance_id))
        logger.info(
            "Discarded %d Remote Work evidence row(s) for attendance %s (trackerAllowed=false).",
            removed,
            attendance_id,
        )
        return removed

    def collect(self, now_epoch: int, session: dict[str, Any] | None) -> int:
        """Persist and queue newly closed Segments for the active session.

        Returns the number of Segments created. Collection is a no-op without an
        active allowed session, so callers can run this on a timer.
        """
        if not session:
            return 0
        attendance_id = session.get("attendance_id")
        if attendance_id in (None, ""):
            return 0
        attendance_id = str(attendance_id)
        check_in_epoch = epoch_from_utc(session.get("check_in_utc"))
        cursor = self._cursor(check_in_epoch)
        # Leave the trailing grace window open so a still-running Segment is
        # not closed (and re-created with a new ID) on the next pass.
        cutoff = int(now_epoch) - self.grace_seconds - 1
        return self._ingest(cursor, cutoff, attendance_id, clip_tail=True)

    def flush(self, now_epoch: int, attendance_id: str | None = None) -> int:
        """Close everything up to ``now`` (session end, shutdown, logout).

        The tail is clipped at ``now`` exactly like a collection pass clips it at
        its cutoff: :func:`build_continuous_remote_segments` ends the last
        Segment at ``last_input + grace``, and with a 15-minute idle threshold
        that is 900 s **in the future**. The Server refuses a Segment ending more
        than 300 s ahead and deletes a refused Segment, so the work was lost
        (INT-035).
        """
        cursor = self._cursor(None)
        created = self._ingest(cursor, int(now_epoch), attendance_id, clip_tail=True)
        return created

    def _ingest(
        self,
        cursor: int,
        cutoff: int,
        attendance_id: str | None,
        *,
        clip_tail: bool,
    ) -> int:
        if cutoff < cursor:
            return 0
        end_exclusive = cutoff + 1
        records = self.db.get_input_events_with_remote_details(cursor, end_exclusive)
        if attendance_id is not None:
            records = [record for record in records if record[4] == attendance_id]
        else:
            records = [record for record in records if record[4]]

        if not records:
            self._store_cursor(end_exclusive)
            return 0

        segments = build_continuous_remote_segments(
            records, grace_seconds=self.grace_seconds, include_context=self.include_context
        )
        created = 0
        last_index = len(segments) - 1
        for index, segment in enumerate(segments):
            clip_end = cutoff if (clip_tail and index == last_index and segment.end_epoch > cutoff) else None
            if self._store_segment(segment, clip_end_epoch=clip_end):
                created += 1
        self._store_cursor(end_exclusive)
        if created:
            # Fires on every 30s sync cycle; keep it for --verbose sessions only.
            logger.debug("Collected %d Remote Work Segment(s) into the upload Outbox.", created)
        return created

    def _meeting_provider_in(self, start_epoch: int, end_epoch: int) -> str | None:
        """Meeting covering ``[start, end)``: provider, ``""``, or ``None``.

        ``None`` means no meeting session overlaps the chunk. ``""`` means a
        meeting does overlap but its note carries no provider the client knows
        — a manually started meeting, for instance — which still counts as a
        meeting. The note is localized ("اجتماع · Google Meet على chrome.exe"),
        so the provider is matched against the closed vocabulary of names.
        """
        try:
            sessions = self.db.get_sessions_between(int(start_epoch), int(end_epoch))
        except (sqlite3.Error, OSError) as exc:  # pragma: no cover - best effort
            logger.debug("Could not read meeting sessions for a Segment: %s", exc)
            return None
        lowered = None
        for row in sessions:
            if str(row.get("session_type") or "") != "meeting":
                continue
            if lowered is None:
                lowered = str(row.get("note") or "").casefold()
            for provider in MEETING_PROVIDERS:
                if provider.casefold() in lowered:
                    return provider
            return ""
        return None

    def _store_segment(
        self, segment: RemoteActivitySegment, *, clip_end_epoch: int | None = None
    ) -> bool:
        end_epoch = int(segment.end_epoch)
        if clip_end_epoch is not None:
            # Truncate the still-growing tail so back-to-back collection passes
            # can never upload overlapping intervals with the same session.
            end_epoch = max(int(segment.start_epoch) + 1, int(clip_end_epoch))
        if end_epoch <= segment.start_epoch:
            return False
        created = False
        chunk_start = int(segment.start_epoch)
        while chunk_start < end_epoch:
            chunk_end = min(chunk_start + MAX_SEGMENT_SECONDS, end_epoch)
            if chunk_end <= chunk_start:
                break
            start_utc = (
                datetime.fromtimestamp(chunk_start, tz=timezone.utc)
                .isoformat(timespec="milliseconds")
                .replace("+00:00", "Z")
            )
            end_utc = (
                datetime.fromtimestamp(chunk_end, tz=timezone.utc)
                .isoformat(timespec="milliseconds")
                .replace("+00:00", "Z")
            )
            segment_id = str(uuid.uuid4())
            # A foreground Meet tab is the strongest evidence, but an employee
            # can stay in the call with VS Code or WhatsApp in front. The open
            # meeting session covers that whole window, so use it too — never
            # for a Server that has not advertised activityContextEnabled.
            meeting_provider = meeting_provider_for(segment.context)
            if meeting_provider is None and self.include_context:
                covered = self._meeting_provider_in(chunk_start, chunk_end)
                if covered is not None:
                    meeting_provider = covered or None
                    in_meeting = True
                else:
                    in_meeting = False
            else:
                in_meeting = meeting_provider is not None
            payload = segment_wire_payload(
                segment_id=segment_id,
                attendance_id=segment.attendance_id,
                application=segment.application,
                start_utc=start_utc,
                end_utc=end_utc,
                context=segment.context,
                is_meeting=in_meeting,
                meeting_provider=meeting_provider,
            )
            # Segment and Outbox row commit together, so a crash cannot leave
            # evidence without its upload intent (or vice versa).
            self.db.persist_remote_segment(
                segment_id=segment_id,
                attendance_id=segment.attendance_id,
                project_id=segment.project_id,
                project_name=segment.project_name,
                application=segment.application,
                context=segment.context,
                start_utc=start_utc,
                end_utc=end_utc,
                original_start_epoch=chunk_start,
                original_end_epoch=chunk_end,
                payload=payload,
            )
            created = True
            chunk_start = chunk_end
        return created
