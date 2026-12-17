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
from time_tracker.core.meeting_detect import meeting_provider_for
from time_tracker.core.remote_capture import segment_wire_payload, split_segment_window
from time_tracker.core.remote_eligibility import evidence_upload_allowed
from time_tracker.system.tts_api import TrackerApiError

logger = logging.getLogger(__name__)

SEGMENT_BATCH_LIMIT = 200
EVENT_BATCH_LIMIT = 2000
MAX_RETRY_DELAY_SECONDS = 300
#: A non-retryable batch failure (e.g. an invalid payload) is held for support
#: instead of being retried unchanged every cycle.
PERMANENT_HOLD_SECONDS = 86400
#: A whole batch refused with 403 (licence, password state, a permission) is
#: retried with a long backoff instead of being parked for a day: the cause is
#: usually short-lived and the day-final deadline is nearer than 24 hours
#: (INT-033).
FORBIDDEN_RETRY_DELAY_SECONDS = 3600
#: Verdicts *this* client reached on its own (an unreadable stored payload).
#: They stay parked even after a successful Hello — a fresh connection cannot
#: make them readable. Every other failure is a Server answer and is released
#: once the connection or the credentials are proven good again.
LOCAL_PERMANENT_ERROR_CODES = frozenset({"local_payload_invalid", "local_invalid"})
#: Seconds after a closed session's clock-out that the Server still accepts a
#: Segment ending inside. Hardcoded because the Server does not send this value
#: in its contract (Appendix C.2); update here if the Server team changes it.
SEGMENT_POST_CLOCKOUT_GRACE_SECONDS = 300

#: The Server rate-limits every tracker write route under the
#: ``attendance-punch`` policy (20 calls/minute per user). A flush sends up to
#: three batches (segments + events + client-sessions), so several flushes in
#: one minute can exhaust the budget. Nothing is lost when that happens — 429
#: is treated as temporary — but uploads stall, so flushes are gated: forced
#: ones are debounced and every cycle reserves its calls from a local budget
#: kept below the server limit (INT-004).
FORCED_UPLOAD_MIN_INTERVAL_SECONDS = 5
RATE_LIMIT_WINDOW_SECONDS = 60.0
RATE_LIMIT_MAX_CALLS_PER_WINDOW = 15
#: Budget slots one flush may consume: at most one Segment batch, one event
#: batch and one client-session batch. Reserving the full three even when a
#: queue is empty is deliberately conservative (a suppressed cycle is a no-op).
RATE_LIMIT_CALLS_PER_FLUSH = 3

#: Server contract cap for POST client-sessions (`MaxClientSessionsPerBatch`).
CLIENT_SESSION_BATCH_LIMIT = 200
#: How many closed sessions the enqueue scan may queue per cycle (history
#: backfill is drained a batch at a time by the normal upload cycle).
CLIENT_SESSION_SCAN_LIMIT = 500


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


def _classify_failure(exc: TrackerApiError) -> tuple[bool, int, int | None]:
    """``(retryable, max backoff, minimum wait)`` for a batch-wide HTTP failure.

    * 401 and 403 mean "not now", not "never": the row is kept and retried. A
      403 is given an hour — long enough not to hammer a Server that keeps
      refusing, short enough to recover inside the same working day (INT-033).
    * 429, 5xx and a network error are the ordinary transient set.
    * Everything else (400, 404, 409, 413, 422) keeps the 24-hour hold: the
      batch is malformed for this Server and repeating it unchanged is noise.

    The minimum wait is the Server's ``Retry-After`` when it sent one, the
    hour-long floor for a 403, and ``None`` otherwise (plain backoff).
    """
    if exc.status_code == 403:
        return True, FORBIDDEN_RETRY_DELAY_SECONDS, exc.retry_after_seconds or FORBIDDEN_RETRY_DELAY_SECONDS
    retryable = bool(exc.is_temporary or exc.status_code == 401)
    return retryable, MAX_RETRY_DELAY_SECONDS, exc.retry_after_seconds


class RemoteUploader:
    """Drain the durable Outbox using the approved per-item outcomes."""

    def __init__(
        self,
        db: Database,
        api_client: Any,
        *,
        segment_batch_size: int = SEGMENT_BATCH_LIMIT,
        event_batch_size: int = EVENT_BATCH_LIMIT,
        client_session_batch_size: int = CLIENT_SESSION_BATCH_LIMIT,
        now_fn: Callable[[], datetime] | None = None,
        on_uploaded: Callable[[dict[str, int]], None] | None = None,
    ) -> None:
        self.db = db
        self.api_client = api_client
        self.segment_batch_size = max(1, min(int(segment_batch_size), SEGMENT_BATCH_LIMIT))
        self.event_batch_size = max(1, min(int(event_batch_size), EVENT_BATCH_LIMIT))
        self.client_session_batch_size = max(1, min(int(client_session_batch_size), CLIENT_SESSION_BATCH_LIMIT))
        self._now_fn = now_fn or (lambda: datetime.now(timezone.utc))
        self._last_segments_failed = False
        self._last_events_failed = False
        self._last_client_sessions_failed = False
        # Rate-limit bookkeeping (monotonic seconds).
        self._rate_lock = threading.Lock()
        self._last_forced_flush_monotonic: float | None = None
        self._recent_call_monotonic: list[float] = []
        #: When a cycle last moved at least one item to the Server. The tray
        #: shows it so "my data is not arriving" can be answered at a glance.
        self._last_success_utc: datetime | None = None
        self._on_uploaded = on_uploaded

    @property
    def last_success_utc(self) -> datetime | None:
        """UTC time of the last upload cycle that sent something, if any."""
        return self._last_success_utc

    @property
    def last_upload_failed(self) -> bool:
        """Return True if the most recent Segment, Event or client-session batch encountered a failure."""
        return self._last_segments_failed or self._last_events_failed or self._last_client_sessions_failed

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

    def clear_holds(self) -> int:
        """Release rows parked by a refused batch (INT-033).

        Called after a successful sign-in or Hello: a 401/403 held the batch for
        a while, and whatever caused it is gone. Only verdicts this client
        reached on its own (an unreadable payload) stay parked — no new
        connection can make those readable.
        """
        try:
            return self.db.clear_remote_outbox_holds(LOCAL_PERMANENT_ERROR_CODES)
        except Exception as exc:  # pragma: no cover - defensive
            logger.warning("Could not release held Remote Work uploads: %s", exc)
            return 0

    def upload_pending(self, *, force: bool = False) -> dict[str, int]:
        """Send at most one Segment, event and client-session batch.

        ``force=True`` bypasses the per-item backoff, but every flush is gated:
        forced ones are debounced, and all cycles reserve their calls from a
        local budget under the Server's ``attendance-punch`` limit (20
        calls/minute per user; INT-004). A suppressed call is a no-op: the rows
        stay in the Outboxes and the next scheduled cycle picks them up, so
        nothing is lost.
        """
        counts = {"segments": 0, "events": 0, "client_sessions": 0}
        if not self._flush_gate(forced=force):
            logger.debug("Skipping the upload cycle: rate budget or debounce window.")
            return counts
        counts["segments"] = self.send_segments(force=force)
        counts["events"] = self.send_events(force=force)
        counts["client_sessions"] = self.send_client_sessions(force=force)
        # "Last sync" in the tray: a cycle that actually moved something and
        # raised no failure. An empty cycle is not a sync worth reporting.
        if any(counts.values()) and not self.last_upload_failed:
            self._last_success_utc = self._now_fn()
        if self._on_uploaded is not None and any(counts.values()):
            try:
                self._on_uploaded(dict(counts))
            except Exception as exc:
                logger.warning("Upload notification hook failed: %s", exc)
        return counts

    # ------------------------------------------------------------------
    # Rate-limit gate
    # ------------------------------------------------------------------
    def _flush_gate(self, *, forced: bool) -> bool:
        """Return True if an upload cycle may run now, reserving its calls.

        Reserves ``RATE_LIMIT_CALLS_PER_FLUSH`` slots from the rolling
        per-minute budget under the lock, so concurrent cycles cannot race past
        the cap. Forced flushes are additionally debounced; scheduled cycles
        only respect the budget. The reservation is deliberately optimistic
        (queues may be empty), which errs on the safe side of the Server limit.
        """
        now = time.monotonic()
        with self._rate_lock:
            if forced:
                if self._last_forced_flush_monotonic is not None:
                    elapsed = now - self._last_forced_flush_monotonic
                    if elapsed < FORCED_UPLOAD_MIN_INTERVAL_SECONDS:
                        return False
                self._last_forced_flush_monotonic = now
            # Drop calls that left the rolling window.
            window_start = now - RATE_LIMIT_WINDOW_SECONDS
            self._recent_call_monotonic = [
                ts for ts in self._recent_call_monotonic if ts > window_start
            ]
            if len(self._recent_call_monotonic) + RATE_LIMIT_CALLS_PER_FLUSH > RATE_LIMIT_MAX_CALLS_PER_WINDOW:
                return False
            self._recent_call_monotonic.extend([now] * RATE_LIMIT_CALLS_PER_FLUSH)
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
            # Decision 1a: the uploader follows the same policy as collection
            # (``evidence_upload_allowed``). A session that was recorded locally
            # is uploaded; the stored flag no longer deletes it (audit F1).
            if not evidence_upload_allowed(snapshot_allowed):
                self.db.discard_remote_activity(attendance_id)
                logger.info(
                    "Discarded prohibited Remote Work Segment %s before upload.",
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
            transient, max_delay, wait = _classify_failure(exc)
            for row in rows:
                self._fail_segment(
                    row, exc.code, transient, wait, max_delay=max_delay
                )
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
            # Server allows closed-session segments to end up to
            # SEGMENT_POST_CLOCKOUT_GRACE_SECONDS after clock-out.
            window_end = (item_check_out + SEGMENT_POST_CLOCKOUT_GRACE_SECONDS) if item_check_out is not None else now_epoch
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
        # The label travels with the re-split Segment: it was already accepted
        # by the Server on the original row, so it is re-sent as-is.
        context = segment.get("context")
        meeting_provider = meeting_provider_for(context)
        payload = segment_wire_payload(
            segment_id=new_id,
            attendance_id=segment["attendance_id"],
            application=segment.get("application"),
            start_utc=new_start_utc,
            end_utc=new_end_utc,
            context=context,
            is_meeting=meeting_provider is not None,
            meeting_provider=meeting_provider,
        )
        self.db.persist_remote_segment(
            segment_id=new_id,
            attendance_id=str(segment["attendance_id"]),
            project_id=segment.get("project_id"),
            project_name=segment.get("project_name"),
            application=segment.get("application"),
            context=context,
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
        *,
        max_delay: int = MAX_RETRY_DELAY_SECONDS,
    ) -> None:
        self._last_segments_failed = True
        segment_id = str(row.get("segment_id") or "")
        if not segment_id:
            return
        retry_after = (
            self._retry_after(row.get("attempt_count"), hint_seconds, max_delay=max_delay)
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
            # Decision 1a: same policy as collection (audit F1).
            if not evidence_upload_allowed(snapshot_allowed):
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
            transient, max_delay, wait = _classify_failure(exc)
            for row in usable:
                self._fail_event(
                    row, exc.code, transient, wait, max_delay=max_delay
                )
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
        *,
        max_delay: int = MAX_RETRY_DELAY_SECONDS,
    ) -> None:
        self._last_events_failed = True
        try:
            ts = int(row["event_ts"])
        except (KeyError, TypeError, ValueError):
            return
        retry_after = (
            self._retry_after(row.get("attempt_count"), hint_seconds, max_delay=max_delay)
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
    # Client sessions (INT-002): closed meetings -> POST client-sessions
    # ------------------------------------------------------------------
    def send_client_sessions(self, *, force: bool = False) -> int:
        """Upload closed meeting sessions; information-only.

        Breaks are not reported: the product tracks active work only, so a
        break/pause session stays local (``Database._LOCAL_ONLY_CLIENT_SESSION_TYPES``).

        The enqueue scan first queues every closed session the Server has not
        accepted yet (new sessions, plus terminal rows whose stored payload no
        longer matches an edited session). The drain then sends the stored
        payload bytes — a retry after a timeout sends identical data, which the
        Server answers with ``unchanged``. ``saved``/``unchanged`` park the row
        as ``synced`` (the durable already-reported marker), ``refused`` parks
        it as ``terminal_refused`` for support, and transport errors back off.
        """
        self._last_client_sessions_failed = False
        try:
            queued = self.db.sync_client_session_outbox(limit=CLIENT_SESSION_SCAN_LIMIT)
            if queued:
                logger.info("Queued %d closed client session(s) for the client-sessions upload.", queued)
        except Exception as exc:  # pragma: no cover - defensive
            logger.warning("Could not queue closed sessions for upload: %s", exc)
            self._last_client_sessions_failed = True
            return 0

        rows = self.db.get_due_client_session_outbox(
            limit=self.client_session_batch_size,
            now_utc=self._now_iso(),
            ignore_backoff=force,
        )
        # A row whose session row vanished must not reach the Server; the scan
        # drops orphans, so this only guards a race inside this cycle.
        rows = [row for row in rows if row.get("session_closed")]
        if not rows:
            return 0

        batch_id = str(uuid.uuid4())
        payloads: list[dict[str, Any]] = []
        valid_rows: list[dict[str, Any]] = []
        for row in rows:
            try:
                payloads.append(json.loads(row["payload_json"]))
            except (TypeError, ValueError):
                logger.error(
                    "Holding an unreadable client-session payload: %s", row.get("client_session_id")
                )
                self.db.update_client_session_outbox_state(
                    outbox_id=str(row["outbox_id"]),
                    state="failed",
                    error_code="local_payload_invalid",
                    retry_after_utc=self._hold_after(),
                )
                continue
            valid_rows.append(row)
        if not payloads:
            return 0

        rows = valid_rows
        for row in rows:
            self.db.update_client_session_outbox_state(
                outbox_id=str(row["outbox_id"]),
                state="uploading",
                batch_id=batch_id,
            )

        try:
            result = self.api_client.upload_client_sessions(payloads)
        except TrackerApiError as exc:
            transient, max_delay, wait = _classify_failure(exc)
            for row in rows:
                self._fail_client_session(
                    row, exc.code, transient, wait, max_delay=max_delay
                )
            return 0
        except Exception as exc:  # pragma: no cover - defensive
            for row in rows:
                self._fail_client_session(row, "upload_error", True)
            logger.warning("Client-session upload failed: %s", exc)
            return 0

        results = {
            str(item.client_session_id): item
            for item in result.results
            if item.client_session_id
        }
        handled = 0
        for row in rows:
            item = results.get(str(row["client_session_id"]))
            if item is None:
                self._fail_client_session(row, "missing_ack", True)
                continue
            status = str(item.status or "").casefold()
            if status in {"saved", "unchanged"}:
                self.db.update_client_session_outbox_state(
                    outbox_id=str(row["outbox_id"]),
                    state="synced",
                    server_ack_status=status,
                )
                if item.meeting_attendance_id is not None:
                    logger.info(
                        "Server stored meeting on attendance %s (client session %s).",
                        item.meeting_attendance_id,
                        row["client_session_id"],
                    )
                handled += 1
            elif status == "refused":
                logger.info(
                    "Server refused client session %s (%s); parking it as final for support.",
                    row["client_session_id"],
                    item.code or "no code",
                )
                self.db.update_client_session_outbox_state(
                    outbox_id=str(row["outbox_id"]),
                    state="terminal_refused",
                    error_code=item.code,
                    server_ack_status=status,
                )
                handled += 1
            else:
                self._fail_client_session(row, item.code or "unknown_status", True)
        return handled

    def _fail_client_session(
        self,
        row: dict[str, Any],
        code: str | None,
        temporary: bool,
        hint_seconds: int | None = None,
        *,
        max_delay: int = MAX_RETRY_DELAY_SECONDS,
    ) -> None:
        self._last_client_sessions_failed = True
        try:
            outbox_id = str(row["outbox_id"])
        except (KeyError, TypeError, ValueError):
            return
        retry_after = (
            self._retry_after(row.get("attempt_count"), hint_seconds, max_delay=max_delay)
            if temporary
            else self._hold_after()
        )
        try:
            self.db.update_client_session_outbox_state(
                outbox_id=outbox_id,
                state="failed",
                error_code=code,
                retry_after_utc=retry_after,
            )
        except Exception as exc:  # pragma: no cover - defensive
            logger.warning("Could not record a client-session upload failure: %s", exc)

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

    def _retry_after(
        self,
        attempt_count: object,
        hint_seconds: int | None = None,
        *,
        max_delay: int = MAX_RETRY_DELAY_SECONDS,
    ) -> str:
        try:
            attempts = int(attempt_count or 0)
        except (TypeError, ValueError):
            attempts = 0
        delay = min(max_delay, retry_delay_seconds(attempts + 1))
        # A ``Retry-After`` from the Server's limiter wins when it asks for a
        # longer wait than the computed backoff; shorten only down to the
        # backoff floor so a 0-second hint cannot cause a hot loop (INT-004).
        if hint_seconds is not None:
            delay = max(delay, min(int(hint_seconds), max_delay))
        return datetime.fromtimestamp(self._now_fn().timestamp() + delay, tz=timezone.utc).isoformat(
            timespec="milliseconds"
        ).replace("+00:00", "Z")

    def _hold_after(self) -> str:
        """Park a non-retryable failure for diagnosis instead of hot-looping."""
        return datetime.fromtimestamp(
            self._now_fn().timestamp() + PERMANENT_HOLD_SECONDS, tz=timezone.utc
        ).isoformat(timespec="milliseconds").replace("+00:00", "Z")
