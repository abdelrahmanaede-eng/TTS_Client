"""Upload Remote Work evidence with the approved acknowledgment contract.

Transport (Appendix C.2):

- Segments: ``POST /api/Attendance/tracker/activity-segments`` (HTTP only).
- Raw events: ``POST /api/Attendance/tracker/events`` (Unix seconds).

Every item is acknowledged individually, so a batch can partially succeed.
The mapping below is the approved one; it is deliberately explicit instead of
"HTTP 200 means done":

===========  ==========================================================
saved /      final: the local copy is deleted
unchanged
outside      final for that payload: events are deleted; a Segment is
             re-split against a refreshed session with a new Segment ID
refused      final: delete, never retry (``code`` is logged)
conflict     same ID with a different payload: retain for support
401 / auth   retain; retry after sign-in
timeout,     retain; retry the identical bytes with backoff
429, 5xx
===========  ==========================================================

No payload is ever regenerated for a retry: the stored Outbox JSON is sent
byte-for-byte and the Segment ID never changes for a given interval.
"""

from __future__ import annotations

import json
import logging
import threading
import time
import uuid
from datetime import datetime, timezone
from typing import Any, Callable

from time_tracker.core.database import Database
from time_tracker.core.remote_capture import segment_wire_payload, split_segment_window
from time_tracker.system.tts_api import TrackerApiError

logger = logging.getLogger(__name__)

SEGMENT_BATCH_LIMIT = 200
EVENT_BATCH_LIMIT = 2000
MAX_RETRY_DELAY_SECONDS = 300
#: A non-retryable batch failure (e.g. an invalid payload) is held for support
#: instead of being retried unchanged every cycle.
PERMANENT_HOLD_SECONDS = 86400

#: The Server rate-limits every tracker write route under the
#: ``attendance-punch`` policy (20 calls/minute per user). A forced flush sends
#: up to two batches (segments + events), so several forced flushes in one
#: minute can exhaust the budget. Nothing is lost when that happens — 429 is
#: treated as temporary — but uploads stall, so forced flushes are debounced
#: and the local call count is capped below the server limit (INT-004).
FORCED_UPLOAD_MIN_INTERVAL_SECONDS = 5
RATE_LIMIT_WINDOW_SECONDS = 60.0
RATE_LIMIT_MAX_CALLS_PER_WINDOW = 15


def _format_epoch(epoch: int) -> str:
    return (
        datetime.fromtimestamp(int(epoch), tz=timezone.utc)
        .isoformat(timespec="milliseconds")
        .replace("+00:00", "Z")
    )


def _parse_epoch(value: object) -> int | None:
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


def retry_delay_seconds(attempt_count: int) -> int:
    """Bounded exponential backoff for transient failures."""
    exponent = min(max(int(attempt_count), 0), 4)
    return min(MAX_RETRY_DELAY_SECONDS, 15 * (2 ** exponent))


class RemoteUploader:
    """Drain the durable Outbox using the approved per-item outcomes."""

    def __init__(
        self,
        db: Database,
        api_client: Any,
        *,
        segment_batch_size: int = SEGMENT_BATCH_LIMIT,
        event_batch_size: int = EVENT_BATCH_LIMIT,
        now_fn: Callable[[], datetime] | None = None,
    ) -> None:
        self.db = db
        self.api_client = api_client
        self.segment_batch_size = max(1, min(int(segment_batch_size), SEGMENT_BATCH_LIMIT))
        self.event_batch_size = max(1, min(int(event_batch_size), EVENT_BATCH_LIMIT))
        self._now_fn = now_fn or (lambda: datetime.now(timezone.utc))
        self._last_segments_failed = False
        self._last_events_failed = False
        # Rate-limit bookkeeping (monotonic seconds).
        self._rate_lock = threading.Lock()
        self._last_forced_flush_monotonic: float | None = None
        self._recent_call_monotonic: list[float] = []

    @property
    def last_upload_failed(self) -> bool:
        """Return True if the most recent Segment or Event batch encountered a failure."""
        return self._last_segments_failed or self._last_events_failed

    # ------------------------------------------------------------------
    # Recovery and the per-cycle entry point
    # ------------------------------------------------------------------
    def reset_stale(self) -> int:
        """Return uploads interrupted by a crash to the retryable queue."""
        try:
            return self.db.reset_stale_remote_uploads()
        except Exception as exc:  # pragma: no cover - defensive
            logger.warning("Could not reset interrupted Remote Work uploads: %s", exc)
            return 0

    def upload_pending(self, *, force: bool = False) -> dict[str, int]:
        """Send at most one Segment batch and one event batch.

        ``force=True`` bypasses the per-item backoff, but it is debounced and
        rate-limited so repeated forced flushes cannot exhaust the Server's
        ``attendance-punch`` budget (20 calls/minute per user). A suppressed
        call is a no-op: the rows stay in the Outbox and the next scheduled
        cycle picks them up, so nothing is lost.
        """
        if force and not self._forced_flush_allowed():
            logger.debug("Skipping a forced upload: rate budget or debounce window.")
            return {"segments": 0, "events": 0}
        counts = {"segments": 0, "events": 0}
        counts["segments"] = self.send_segments(force=force)
        counts["events"] = self.send_events(force=force)
        return counts

    # ------------------------------------------------------------------
    # Rate-limit gate
    # ------------------------------------------------------------------
    def _forced_flush_allowed(self) -> bool:
        """Return True if a forced flush may run right now, and record it."""
        now = time.monotonic()
        with self._rate_lock:
            if self._last_forced_flush_monotonic is not None:
                elapsed = now - self._last_forced_flush_monotonic
                if elapsed < FORCED_UPLOAD_MIN_INTERVAL_SECONDS:
                    return False
            # Drop calls that left the rolling window.
            window_start = now - RATE_LIMIT_WINDOW_SECONDS
            self._recent_call_monotonic = [
                ts for ts in self._recent_call_monotonic if ts > window_start
            ]
            # Reserve two calls: one Segment batch and one event batch.
            if len(self._recent_call_monotonic) + 2 > RATE_LIMIT_MAX_CALLS_PER_WINDOW:
                return False
            self._recent_call_monotonic.extend((now, now))
            self._last_forced_flush_monotonic = now
            return True

    # ------------------------------------------------------------------
    # Segments
    # ------------------------------------------------------------------
    def send_segments(self, *, force: bool = False) -> int:
        self._last_segments_failed = False
        rows = self.db.get_due_remote_segment_outbox(
            limit=self.segment_batch_size,
            now_utc=self._now_iso(),
            ignore_backoff=force,
        )
        if not rows:
            return 0

        rows, batch_id = self._select_batch(rows)
        payloads: list[dict[str, Any]] = []
        valid_rows: list[dict[str, Any]] = []
        for row in rows:
            attendance_id = str(row.get("attendance_id") or "")
            snapshot_allowed = (
                self.db.get_remote_work_session_tracker_allowed(attendance_id)
                if attendance_id
                else None
            )
            if snapshot_allowed is False:
                self.db.discard_remote_activity(attendance_id)
                logger.info(
                    "Discarded revoked Remote Work Segment %s before upload.",
                    row.get("segment_id"),
                )
                continue
            try:
                payload = json.loads(row["payload_json"])
            except (TypeError, ValueError):
                logger.error("Holding an unreadable Remote Work Segment payload: %s", row.get("segment_id"))
                self.db.update_remote_segment_outbox_state(
                    segment_id=str(row["segment_id"]),
                    state="conflict",
                    error_code="local_payload_invalid",
                    server_ack_status="local_invalid",
                )
                continue
            payloads.append(payload)
            valid_rows.append(row)

        if not payloads:
            return 0

        rows = valid_rows
        for row in rows:
            self.db.update_remote_segment_outbox_state(
                segment_id=str(row["segment_id"]),
                state="uploading",
                batch_id=batch_id,
            )

        try:
            result = self.api_client.upload_activity_segments(batch_id, payloads)
        except TrackerApiError as exc:
            # 401 is a temporary state: retain and retry after sign-in.
            transient = exc.is_temporary or exc.status_code == 401
            for row in rows:
                self._fail_segment(row, exc.code, transient, exc.retry_after_seconds)
            return 0
        except Exception as exc:  # pragma: no cover - defensive
            for row in rows:
                self._fail_segment(row, "upload_error", True)
            logger.warning("Remote Work Segment upload failed: %s", exc)
            return 0

        results = {str(item.segment_id): item for item in result.results}
        handled = 0
        for row in rows:
            segment_id = str(row["segment_id"])
            item = results.get(segment_id)
            if item is None:
                self._fail_segment(row, "missing_ack", True)
                continue
            if self._apply_segment_result(row, item, result.session):
                handled += 1
        return handled

    def _apply_segment_result(self, row: dict[str, Any], item: Any, session: Any) -> bool:
        segment_id = str(row["segment_id"])
        status = str(item.status or "").casefold()
        if status in {"saved", "unchanged"}:
            self.db.delete_remote_segment(segment_id)
            return True
        if status == "outside":
            self._resplit_outside(segment_id, session, item)
            return True
        if status == "refused":
            logger.info(
                "Server refused Remote Work Segment %s (%s); dropping it as final.",
                segment_id,
                item.code or "no code",
            )
            self.db.delete_remote_segment(segment_id)
            return True
        if status == "conflict":
            self.db.update_remote_segment_outbox_state(
                segment_id=segment_id,
                state="conflict",
                error_code=item.code,
                server_ack_status=status,
            )
            logger.warning(
                "Remote Work Segment %s conflicts with a stored payload; retained for support.",
                segment_id,
            )
            return True
        self._fail_segment(row, item.code or "unknown_status", True)
        return False

    def _resplit_outside(self, segment_id: str, session: Any, item: Any = None) -> None:
        """Re-split a Segment that is not wholly inside the session window.

        Uses a refreshed authoritative session (or the closed session window
        returned on the ``segment_outside_session`` item) and always assigns a
        new Segment ID, so the original immutable payload is never rewritten.
        """
        segment = self.db.get_remote_segment(segment_id)
        if segment is None:
            return

        start_epoch = int(segment["original_start_epoch"])
        end_epoch = int(segment["original_end_epoch"])
        now_epoch = int(self._now_fn().timestamp())
        window: tuple[int, int] | None = None

        item_check_in = _parse_epoch(getattr(item, "session_check_in_utc", None))
        item_attendance_id = getattr(item, "attendance_id", None)
        if (
            item_check_in is not None
            and item_attendance_id is not None
            and str(item_attendance_id) == str(segment["attendance_id"])
        ):
            item_check_out = _parse_epoch(getattr(item, "session_check_out_utc", None))
            # Server allows closed-session segments to end up to 5 minutes after clock-out.
            window_end = (item_check_out + 300) if item_check_out is not None else now_epoch
            window = split_segment_window(start_epoch, end_epoch, item_check_in, window_end)

        if window is None:
            if session is None or not getattr(session, "is_open", False) or not getattr(session, "attendance_id", None):
                try:
                    session = self.api_client.get_current_session()
                except Exception as exc:
                    logger.warning("Could not refresh the session for an 'outside' Segment: %s", exc)
                    self._hold_outside_segment(segment_id, "session_refresh_failed")
                    return

            if session is not None and getattr(session, "is_open", False) and session.attendance_id:
                window_start = _parse_epoch(getattr(session, "check_in_utc", None))
                if window_start is not None and str(session.attendance_id) == str(segment["attendance_id"]):
                    window = split_segment_window(start_epoch, end_epoch, window_start, now_epoch)

        if window is None:
            logger.warning(
                "Keeping outside Remote Work Segment %s for support; no verifiable replacement window was found.",
                segment_id,
            )
            self._hold_outside_segment(segment_id, "replacement_window_unavailable")
            return

        new_start, new_end = window
        new_id = str(uuid.uuid4())
        new_start_utc = _format_epoch(new_start)
        new_end_utc = _format_epoch(new_end)
        payload = segment_wire_payload(
            segment_id=new_id,
            attendance_id=segment["attendance_id"],
            application=segment.get("application"),
            start_utc=new_start_utc,
            end_utc=new_end_utc,
        )
        self.db.persist_remote_segment(
            segment_id=new_id,
            attendance_id=str(segment["attendance_id"]),
            project_id=segment.get("project_id"),
            project_name=segment.get("project_name"),
            application=segment.get("application"),
            start_utc=new_start_utc,
            end_utc=new_end_utc,
            original_start_epoch=new_start,
            original_end_epoch=new_end,
            payload=payload,
        )
        self.db.delete_remote_segment(segment_id)
        logger.info("Re-split Remote Work Segment %s into %s after an 'outside' answer.", segment_id, new_id)

    def _hold_outside_segment(self, segment_id: str, reason: str) -> None:
        self.db.update_remote_segment_outbox_state(
            segment_id=segment_id,
            state="terminal_outside",
            error_code=reason,
            server_ack_status="outside",
        )

    def _fail_segment(
        self,
        row: dict[str, Any],
        code: str | None,
        temporary: bool,
        hint_seconds: int | None = None,
    ) -> None:
        self._last_segments_failed = True
        segment_id = str(row.get("segment_id") or "")
        if not segment_id:
            return
        retry_after = (
            self._retry_after(row.get("attempt_count"), hint_seconds)
            if temporary
            else self._hold_after()
        )
        try:
            self.db.update_remote_segment_outbox_state(
                segment_id=segment_id,
                state="failed",
                error_code=code,
                error_message=None,
                retry_after_utc=retry_after,
            )
        except Exception as exc:  # pragma: no cover - defensive
            logger.warning("Could not record a Segment upload failure: %s", exc)

    # ------------------------------------------------------------------
    # Raw events
    # ------------------------------------------------------------------
    def send_events(self, *, force: bool = False) -> int:
        self._last_events_failed = False
        rows = self.db.get_due_remote_event_outbox(
            limit=self.event_batch_size,
            now_utc=self._now_iso(),
            ignore_backoff=force,
        )
        if not rows:
            return 0

        rows, batch_id = self._select_batch(rows)
        events: list[dict[str, Any]] = []
        usable: list[dict[str, Any]] = []
        for row in rows:
            attendance_id = str(row.get("attendance_id") or "")
            snapshot_allowed = (
                self.db.get_remote_work_session_tracker_allowed(attendance_id)
                if attendance_id
                else None
            )
            if snapshot_allowed is False:
                self.db.discard_remote_activity(attendance_id)
                continue
            try:
                events.append(json.loads(row["payload_json"]))
                usable.append(row)
            except (TypeError, ValueError):
                logger.error("Dropping an unreadable Remote Work event payload: %s", row.get("event_ts"))
                self.db.delete_remote_event_outbox(int(row["event_ts"]))
        if not events:
            return 0

        for row in usable:
            self.db.update_remote_event_outbox_state(
                event_ts=int(row["event_ts"]),
                state="uploading",
                batch_id=batch_id,
            )

        try:
            result = self.api_client.upload_events(batch_id, events)
        except TrackerApiError as exc:
            transient = exc.is_temporary or exc.status_code == 401
            for row in usable:
                self._fail_event(row, exc.code, transient, exc.retry_after_seconds)
            return 0
        except Exception as exc:  # pragma: no cover - defensive
            for row in usable:
                self._fail_event(row, "upload_error", True)
            logger.warning("Remote Work event upload failed: %s", exc)
            return 0

        results = {int(item.ts): item for item in result.results}
        handled = 0
        for row in usable:
            ts = int(row["event_ts"])
            item = results.get(ts)
            if item is None:
                self._fail_event(row, "missing_ack", True)
                continue
            status = str(item.status or "").casefold()
            if status in {"saved", "unchanged", "outside", "refused"}:
                self.db.delete_remote_event_outbox(ts)
                handled += 1
            else:
                self._fail_event(row, item.code or "unknown_status", True)
        return handled

    def _fail_event(
        self,
        row: dict[str, Any],
        code: str | None,
        temporary: bool,
        hint_seconds: int | None = None,
    ) -> None:
        self._last_events_failed = True
        try:
            ts = int(row["event_ts"])
        except (KeyError, TypeError, ValueError):
            return
        retry_after = (
            self._retry_after(row.get("attempt_count"), hint_seconds)
            if temporary
            else self._hold_after()
        )
        try:
            self.db.update_remote_event_outbox_state(
                event_ts=ts,
                state="failed",
                error_code=code,
                retry_after_utc=retry_after,
            )
        except Exception as exc:  # pragma: no cover - defensive
            logger.warning("Could not record an event upload failure: %s", exc)

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------
    def _now_iso(self) -> str:
        return self._now_fn().astimezone(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")

    @staticmethod
    def _select_batch(rows: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], str]:
        """Retry one immutable batch group at a time, keeping its correlation ID."""
        first_batch_id = rows[0].get("batch_id")
        if first_batch_id:
            batch_id = str(first_batch_id)
            return [row for row in rows if str(row.get("batch_id") or "") == batch_id], batch_id
        return [row for row in rows if not row.get("batch_id")], str(uuid.uuid4())

    def _retry_after(self, attempt_count: object, hint_seconds: int | None = None) -> str:
        try:
            attempts = int(attempt_count or 0)
        except (TypeError, ValueError):
            attempts = 0
        delay = retry_delay_seconds(attempts + 1)
        # A ``Retry-After`` from the Server's limiter wins when it asks for a
        # longer wait than the computed backoff; shorten only down to the
        # backoff floor so a 0-second hint cannot cause a hot loop (INT-004).
        if hint_seconds is not None:
            delay = max(delay, min(int(hint_seconds), MAX_RETRY_DELAY_SECONDS))
        return datetime.fromtimestamp(self._now_fn().timestamp() + delay, tz=timezone.utc).isoformat(
            timespec="milliseconds"
        ).replace("+00:00", "Z")

    def _hold_after(self) -> str:
        """Park a non-retryable failure for diagnosis instead of hot-looping."""
        return datetime.fromtimestamp(
            self._now_fn().timestamp() + PERMANENT_HOLD_SECONDS, tz=timezone.utc
        ).isoformat(timespec="milliseconds").replace("+00:00", "Z")
