"""Per-item acknowledgment handling for Remote Work uploads (Appendix C.2)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from time_tracker.core.database import Database
from time_tracker.core.remote_upload import (
    FORBIDDEN_RETRY_DELAY_SECONDS,
    PERMANENT_HOLD_SECONDS,
    RemoteUploader,
)
from time_tracker.system.tts_api import (
    TrackerApiError,
    TrackerClientSessionBatchResult,
    TrackerClientSessionResult,
    TrackerEventBatchResult,
    TrackerEventResult,
    TrackerSegmentBatchResult,
    TrackerSegmentResult,
    TrackerWorkSession,
)

BASE = 1_764_000_000
NOW = datetime.fromtimestamp(BASE + 150, tz=timezone.utc)


def _iso(epoch: int) -> str:
    return datetime.fromtimestamp(epoch, tz=timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _db(tmp_path: Path) -> Database:
    return Database(tmp_path / "data.db")


def _queue_segment(
    db: Database,
    *,
    start: int = BASE,
    end: int = BASE + 100,
    attendance: str = "900",
    application: str = "chrome.exe",
) -> str:
    segment_id = db.save_remote_activity_segment(
        attendance_id=attendance,
        project_id="25",
        project_name="ERP Project",
        application=application,
        start_utc=_iso(start),
        end_utc=_iso(end),
        original_start_epoch=start,
        original_end_epoch=end,
    )
    db.queue_remote_activity_segment(
        segment_id=segment_id,
        payload={
            "segmentId": segment_id,
            "attendanceId": int(attendance) if str(attendance).isdigit() else attendance,
            "application": application,
            "startedAtUtc": _iso(start),
            "endedAtUtc": _iso(end),
        },
    )
    return segment_id


def _queue_event(db: Database, ts: int, app: str = "chrome.exe") -> None:
    db.record_input_event(
        ts,
        app_name=app,
        source="input",
        remote_attendance_id="900",
        remote_project_id="25",
        remote_project_name="ERP Project",
    )


class FakeApi:
    def __init__(
        self,
        *,
        segment_results: list[TrackerSegmentResult] | None = None,
        session: TrackerWorkSession | None = None,
        segment_error: Exception | None = None,
        event_results: list[TrackerEventResult] | None = None,
        event_error: Exception | None = None,
        client_session_results: list[TrackerClientSessionResult] | None = None,
        client_session_error: Exception | None = None,
    ) -> None:
        self.segment_results = segment_results or []
        self.event_results = event_results or []
        self.client_session_results = client_session_results or []
        self.session = session
        self.segment_error = segment_error
        self.event_error = event_error
        self.client_session_error = client_session_error
        self.segment_calls: list[tuple[str, list[dict]]] = []
        self.event_calls: list[tuple[str, list[dict]]] = []
        self.client_session_calls: list[list[dict]] = []

    def upload_activity_segments(self, batch_id: str, segments: list[dict]) -> TrackerSegmentBatchResult:
        self.segment_calls.append((batch_id, segments))
        if self.segment_error is not None:
            raise self.segment_error
        return TrackerSegmentBatchResult(batch_id=batch_id, results=tuple(self.segment_results), session=self.session)

    def upload_events(self, batch_id: str, events: list[dict]) -> TrackerEventBatchResult:
        self.event_calls.append((batch_id, events))
        if self.event_error is not None:
            raise self.event_error
        return TrackerEventBatchResult(batch_id=batch_id, results=tuple(self.event_results))

    def upload_client_sessions(self, sessions: list[dict]) -> TrackerClientSessionBatchResult:
        self.client_session_calls.append(list(sessions))
        if self.client_session_error is not None:
            raise self.client_session_error
        return TrackerClientSessionBatchResult(results=tuple(self.client_session_results))

    def get_current_session(self) -> TrackerWorkSession | None:
        return self.session


def _uploader(db: Database, api: FakeApi) -> RemoteUploader:
    return RemoteUploader(db, api, now_fn=lambda: NOW)


def _result(segment_id: str, status: str, code: str | None = None) -> TrackerSegmentResult:
    return TrackerSegmentResult(
        segment_id=segment_id,
        status=status,
        attendance_id="900",
        project_id="25",
        code=code,
    )


def test_saved_and_unchanged_delete_the_local_copy(tmp_path: Path) -> None:
    db = _db(tmp_path)
    first = _queue_segment(db)
    second = _queue_segment(db, start=BASE + 200, end=BASE + 300)
    api = FakeApi(segment_results=[_result(first, "saved"), _result(second, "unchanged")])

    assert _uploader(db, api).send_segments() == 2
    assert db.get_due_remote_segment_outbox() == []
    assert db.get_remote_segment(first) is None
    assert db.get_remote_segment(second) is None
    # The immutable payload is sent unchanged.
    assert {payload["segmentId"] for payload in api.segment_calls[0][1]} == {first, second}


def test_refused_is_final_and_not_retried(tmp_path: Path) -> None:
    db = _db(tmp_path)
    segment_id = _queue_segment(db)
    api = FakeApi(segment_results=[_result(segment_id, "refused", "tracker_not_allowed")])

    assert _uploader(db, api).send_segments() == 1
    assert db.get_remote_segment(segment_id) is None
    assert db.get_due_remote_segment_outbox() == []


def test_stored_tracker_allowed_false_does_not_discard_segment(tmp_path: Path) -> None:
    """Decision 1a (audit F1): a recorded session is uploaded, never deleted.

    The stored ``tracker_allowed`` snapshot is informational only. Collection
    ignores it, so the uploader must not silently drop the evidence that was
    just recorded; the Server remains the only authority that can refuse it.
    """
    db = _db(tmp_path)
    segment_id = _queue_segment(db)
    db.save_remote_work_session(
        attendance_id="900",
        project_id="25",
        project_name="ERP Project",
        check_in_utc=_iso(BASE),
        is_open=True,
        tracker_allowed=False,
        source="test",
    )
    api = FakeApi(segment_results=[_result(segment_id, "saved")])

    assert _uploader(db, api).send_segments() == 1
    assert len(api.segment_calls) == 1
    assert api.segment_calls[0][1][0]["segmentId"] == segment_id
    assert db.get_remote_segment(segment_id) is None


def test_stored_tracker_allowed_false_does_not_discard_events(tmp_path: Path) -> None:
    """Decision 1a (audit F1): the raw-event path follows the same policy."""
    db = _db(tmp_path)
    _queue_event(db, BASE)
    db.save_remote_work_session(
        attendance_id="900",
        project_id="25",
        project_name="ERP Project",
        check_in_utc=_iso(BASE),
        is_open=True,
        tracker_allowed=False,
        source="test",
    )
    api = FakeApi(event_results=[TrackerEventResult(ts=BASE, status="saved", code=None)])

    assert _uploader(db, api).send_events() == 1
    assert len(api.event_calls) == 1
    assert api.event_calls[0][1][0]["ts"] == BASE
    assert db.get_due_remote_event_outbox() == []


def test_the_tracker_allowed_gate_still_works_when_policy_switch_is_on(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The single policy helper keeps the old gate available, in one place."""
    from time_tracker.core import remote_eligibility

    assert remote_eligibility.evidence_upload_allowed(False) is True
    assert remote_eligibility.evidence_upload_allowed(None) is True
    assert remote_eligibility.evidence_upload_allowed(True) is True

    monkeypatch.setattr(remote_eligibility, "TRACKER_ALLOWED_GATES_EVIDENCE", True)
    assert remote_eligibility.evidence_upload_allowed(False) is False
    assert remote_eligibility.evidence_upload_allowed(None) is True

    db = _db(tmp_path)
    segment_id = _queue_segment(db)
    db.save_remote_work_session(
        attendance_id="900",
        project_id="25",
        project_name="ERP Project",
        check_in_utc=_iso(BASE),
        is_open=True,
        tracker_allowed=False,
        source="test",
    )
    api = FakeApi(segment_results=[_result(segment_id, "saved")])
    assert _uploader(db, api).send_segments() == 0
    assert api.segment_calls == []
    assert db.get_remote_segment(segment_id) is None


def test_conflict_is_retained_for_support(tmp_path: Path) -> None:
    db = _db(tmp_path)
    segment_id = _queue_segment(db)
    api = FakeApi(segment_results=[_result(segment_id, "conflict", "segment_conflict")])

    _uploader(db, api).send_segments()
    stored = db.get_remote_segment(segment_id)
    assert stored is not None
    assert db.get_due_remote_segment_outbox() == []


def test_outside_resplits_with_a_new_segment_id(tmp_path: Path) -> None:
    db = _db(tmp_path)
    segment_id = _queue_segment(db, start=BASE, end=BASE + 100)
    session = TrackerWorkSession(
        attendance_id="900",
        project_id="25",
        project_name="ERP Project",
        check_in_utc=_iso(BASE + 50),
        is_open=True,
        tracker_allowed=True,
    )
    api = FakeApi(segment_results=[_result(segment_id, "outside")], session=session)

    assert _uploader(db, api).send_segments() == 1
    assert db.get_remote_segment(segment_id) is None
    rows = db.get_due_remote_segment_outbox()
    assert len(rows) == 1
    assert rows[0]["segment_id"] != segment_id
    assert rows[0]["original_start_epoch"] == BASE + 50
    assert rows[0]["original_end_epoch"] == BASE + 100


def test_outside_without_a_matching_session_is_held_for_support(tmp_path: Path) -> None:
    db = _db(tmp_path)
    segment_id = _queue_segment(db)
    api = FakeApi(segment_results=[_result(segment_id, "outside")], session=None)

    assert _uploader(db, api).send_segments() == 1
    assert db.get_remote_segment(segment_id) is not None
    assert db.get_due_remote_segment_outbox() == []


def test_transient_failure_keeps_the_segment_for_a_later_retry(tmp_path: Path) -> None:
    db = _db(tmp_path)
    segment_id = _queue_segment(db)
    api = FakeApi(segment_error=TrackerApiError(None, "network_error", "offline"))

    assert _uploader(db, api).send_segments() == 0
    stored = db.get_remote_segment(segment_id)
    assert stored is not None
    # The retry window has not arrived yet, so the next cycle skips it.
    assert db.get_due_remote_segment_outbox(now_utc=_iso(BASE + 151)) == []
    # ... and it becomes due again after the backoff.
    assert len(db.get_due_remote_segment_outbox(now_utc=_iso(BASE + 400))) == 1


def test_missing_acknowledgment_is_retried_not_deleted(tmp_path: Path) -> None:
    db = _db(tmp_path)
    segment_id = _queue_segment(db)
    api = FakeApi(segment_results=[])

    assert _uploader(db, api).send_segments() == 0
    assert db.get_remote_segment(segment_id) is not None


def test_events_are_deleted_only_after_a_final_answer(tmp_path: Path) -> None:
    db = _db(tmp_path)
    _queue_event(db, BASE)
    _queue_event(db, BASE + 5)
    api = FakeApi(
        event_results=[
            TrackerEventResult(ts=BASE, status="saved", code=None),
            TrackerEventResult(ts=BASE + 5, status="outside", code=None),
        ]
    )

    assert _uploader(db, api).send_events() == 2
    assert db.get_due_remote_event_outbox() == []


def test_event_retry_uses_the_same_payload_bytes(tmp_path: Path) -> None:
    db = _db(tmp_path)
    _queue_event(db, BASE)
    failing = FakeApi(event_error=TrackerApiError(429, "rate_limited", "slow down"))
    assert _uploader(db, failing).send_events() == 0
    assert db.get_due_remote_event_outbox(now_utc=_iso(BASE + 151)) == []  # awaiting backoff

    retrying = FakeApi(event_results=[TrackerEventResult(ts=BASE, status="saved", code=None)])
    later = RemoteUploader(db, retrying, now_fn=lambda: NOW + timedelta(minutes=10))
    assert later.send_events() == 1
    assert failing.event_calls[0][1] == retrying.event_calls[0][1]


def test_interrupted_uploads_return_to_the_retry_queue(tmp_path: Path) -> None:
    db = _db(tmp_path)
    segment_id = _queue_segment(db)
    _queue_event(db, BASE)
    db.update_remote_segment_outbox_state(segment_id=segment_id, state="uploading")
    db.update_remote_event_outbox_state(event_ts=BASE, state="uploading")

    uploader = _uploader(db, FakeApi())
    assert uploader.reset_stale() == 2
    assert db.get_remote_segment(segment_id) is not None
    assert len(db.get_due_remote_event_outbox()) == 1


def test_outside_closed_session_resplits_using_item_window(tmp_path: Path) -> None:
    db = _db(tmp_path)
    segment_id = _queue_segment(db, start=BASE - 10, end=BASE + 90)
    api = FakeApi(
        segment_results=[
            TrackerSegmentResult(
                segment_id=segment_id,
                status="outside",
                attendance_id="900",
                project_id="7",
                code="segment_outside_session",
                session_check_in_utc=_iso(BASE),
                session_check_out_utc=_iso(BASE + 60),
            )
        ],
        session=None,
    )

    assert _uploader(db, api).send_segments() == 1
    assert db.get_remote_segment(segment_id) is None
    due = db.get_due_remote_segment_outbox(now_utc=_iso(BASE + 300))
    assert len(due) == 1
    assert due[0]["segment_id"] != segment_id
    assert due[0]["original_start_epoch"] == BASE
    assert due[0]["original_end_epoch"] == BASE + 90


def test_force_retry_bypasses_backoff_and_tracks_last_upload_failed(tmp_path) -> None:
    from unittest.mock import MagicMock

    db = _db(tmp_path)
    segment_id = _queue_segment(db)
    api = MagicMock()
    api.upload_activity_segments.side_effect = TrackerApiError(503, "unavailable", "Offline")

    uploader = _uploader(db, api)
    assert uploader.upload_pending() == {"segments": 0, "events": 0, "client_sessions": 0}
    assert uploader.last_upload_failed is True
    assert db.has_failed_remote_outbox() is True

    # Normal cycle immediately after failure skips the backed-off item.
    assert uploader.upload_pending() == {"segments": 0, "events": 0, "client_sessions": 0}
    assert api.upload_activity_segments.call_count == 1

    # Forced manual retry bypasses backoff and clears failure state on success.
    api.upload_activity_segments.side_effect = None
    api.upload_activity_segments.return_value = TrackerSegmentBatchResult(
        batch_id="batch-1",
        server_time_utc=_iso(BASE + 100),
        results=[TrackerSegmentResult(segment_id=segment_id, status="saved", attendance_id="900", project_id="25", code=None)],
        session=None,
    )
    assert uploader.upload_pending(force=True) == {"segments": 1, "events": 0, "client_sessions": 0}
    assert uploader.last_upload_failed is False
    assert db.has_failed_remote_outbox() is False


def test_tray_sync_failure_notifies_once_exposes_retry_and_recovers(tmp_path) -> None:
    from unittest.mock import MagicMock

    from time_tracker.core.config import Config
    from time_tracker.core.tracker import ActivityTracker
    from time_tracker.localization.i18n import t
    from time_tracker.system.tts_api import TrackerHelloData, TrackerServerSettings
    from time_tracker.ui.tray import TrayApp

    db = _db(tmp_path)
    segment_id = _queue_segment(db)
    api = MagicMock()
    api.upload_activity_segments.side_effect = TrackerApiError(503, "unavailable", "Offline")

    config = Config(language="en")
    tracker = ActivityTracker(db, config)
    notifications: list[tuple[str, str]] = []
    tray = TrayApp(db, config, tracker, api_client=api)
    tray._on_notification = lambda msg, title="": notifications.append((msg, title))
    tray._server_load_state = "ready"
    tray._server_snapshot = TrackerHelloData(
        session=None,
        settings=TrackerServerSettings(
            tracking_enabled=False,
            app_tracking=True,
            idle_threshold_seconds=300,
            presence_check_minutes=15,
        ),
        shift=None,
        holidays=(),
        server_time_utc=None,
    )

    # First failed sync notifies once and exposes Retry Sync Now in the menu.
    tray._remote_sync_once()
    tray._remote_sync_once()
    assert tray._remote_sync_failed is True
    assert len(notifications) == 1
    assert notifications[0][0] == t("notif_sync_failed", "en")

    submenu = tray._build_server_submenu(lambda key, **kw: t(key, "en", **kw))
    labels = [item.text for item in submenu.items]
    assert t("erp_retry_sync", "en") in labels

    # Manual forced retry succeeds, clears failure flag, and removes Retry Sync Now.
    api.upload_activity_segments.side_effect = None
    api.upload_activity_segments.return_value = TrackerSegmentBatchResult(
        batch_id="batch-1",
        server_time_utc=_iso(BASE + 100),
        results=[TrackerSegmentResult(segment_id=segment_id, status="saved", attendance_id="900", project_id="25", code=None)],
        session=None,
    )
    tray._remote_sync_once(force=True)
    assert tray._remote_sync_failed is False
    assert db.has_failed_remote_outbox() is False

    submenu_after = tray._build_server_submenu(lambda key, **kw: t(key, "en", **kw))
    labels_after = [item.text for item in submenu_after.items]
    assert t("erp_retry_sync", "en") not in labels_after


# ---------------------------------------------------------------------------
# INT-004: forced flushes are debounced and rate-limited
# ---------------------------------------------------------------------------


def test_rapid_forced_flushes_are_debounced(tmp_path) -> None:
    """Ten force=True calls inside one window must not fire ten HTTP rounds."""
    from unittest.mock import MagicMock

    db = _db(tmp_path)
    segment_id = _queue_segment(db)
    api = MagicMock()
    api.upload_activity_segments.return_value = TrackerSegmentBatchResult(
        batch_id="batch-1",
        results=[
            TrackerSegmentResult(
                segment_id=segment_id, status="saved", attendance_id="900", project_id="25", code=None
            )
        ],
        session=None,
    )
    api.upload_events.return_value = TrackerEventBatchResult(batch_id="batch-1", results=[])

    uploader = _uploader(db, api)
    for _ in range(10):
        uploader.upload_pending(force=True)

    # The first flush goes through; the nine inside the debounce window are no-ops.
    assert api.upload_activity_segments.call_count == 1


def test_forced_flush_allowed_again_after_the_debounce_window(tmp_path) -> None:
    from unittest.mock import MagicMock, patch

    db = _db(tmp_path)
    _queue_segment(db)
    api = MagicMock()
    api.upload_activity_segments.return_value = TrackerSegmentBatchResult(
        batch_id="batch-1", results=[], session=None
    )
    api.upload_events.return_value = TrackerEventBatchResult(batch_id="batch-1", results=[])

    uploader = _uploader(db, api)
    with patch("time.monotonic", return_value=1000.0):
        uploader.upload_pending(force=True)
    with patch("time.monotonic", return_value=1000.0 + 1.0):
        uploader.upload_pending(force=True)
    assert api.upload_activity_segments.call_count == 1

    with patch("time.monotonic", return_value=1000.0 + 6.0):
        uploader.upload_pending(force=True)
    assert api.upload_activity_segments.call_count == 2


def test_forced_flush_stops_at_the_local_rate_budget(tmp_path) -> None:
    """Even past the debounce window, the per-minute call budget is enforced."""
    from unittest.mock import MagicMock, patch

    db = _db(tmp_path)
    _queue_segment(db)
    api = MagicMock()
    api.upload_activity_segments.return_value = TrackerSegmentBatchResult(
        batch_id="batch-1", results=[], session=None
    )
    api.upload_events.return_value = TrackerEventBatchResult(batch_id="batch-1", results=[])

    uploader = _uploader(db, api)
    # Flushes spaced 6s apart stay inside one 60s window (BASE+150k monotonic).
    # A flush may spend three calls (segments + events + client-sessions), so
    # the cap of 15 allows five flushes and the sixth is refused.
    for step in range(10):
        with patch("time.monotonic", return_value=1000.0 + step * 6.0):
            uploader.upload_pending(force=True)

    assert api.upload_activity_segments.call_count == 5
    # Only Segments are queued here, so the event and client-session drains
    # short-circuit before any HTTP call; the budget still reserves three
    # calls per flush.
    assert api.upload_events.call_count == 0


def test_a_suppressed_forced_flush_keeps_the_rows_queued(tmp_path) -> None:
    from unittest.mock import MagicMock

    db = _db(tmp_path)
    _queue_segment(db)
    api = MagicMock()
    api.upload_activity_segments.return_value = TrackerSegmentBatchResult(
        batch_id="batch-1", results=[], session=None
    )
    api.upload_events.return_value = TrackerEventBatchResult(batch_id="batch-1", results=[])

    uploader = _uploader(db, api)
    uploader.upload_pending(force=True)
    suppressed = uploader.upload_pending(force=True)

    assert suppressed == {"segments": 0, "events": 0, "client_sessions": 0}
    assert db.get_due_remote_segment_outbox(limit=10, now_utc=_iso(BASE + 100), ignore_backoff=True)


def test_retry_after_header_extends_the_backoff(tmp_path) -> None:
    from unittest.mock import MagicMock

    db = _db(tmp_path)
    _queue_segment(db)
    api = MagicMock()
    api.upload_activity_segments.side_effect = TrackerApiError(
        429, "rate_limited", "Too many requests.", retry_after_seconds=120
    )

    uploader = _uploader(db, api)
    uploader.upload_pending(force=True)

    # The row is still held (nothing lost) but is not scheduled before the
    # Server's Retry-After window elapses.
    assert db.get_due_remote_segment_outbox(
        limit=10, now_utc=_iso(BASE + 100), ignore_backoff=False
    ) == []
    assert db.get_due_remote_segment_outbox(
        limit=10, now_utc=_iso(BASE + 200), ignore_backoff=False
    ) == []
    # Retry-After (120s from NOW=BASE+150) means due from BASE+270 onward.
    assert db.get_due_remote_segment_outbox(
        limit=10, now_utc=_iso(BASE + 280), ignore_backoff=False
    )



# ---------------------------------------------------------------------------
# INT-002: closed meetings/overtime are uploaded via POST client-sessions
# ---------------------------------------------------------------------------


def _closed_meeting(
    db: Database,
    *,
    start: int = BASE,
    end: int = BASE + 600,
    source: str = "tray",
    note: str = "",
    reason: str = "",
) -> int:
    """A closed session the client does upload.

    Meetings (and overtime) are the only client-session types reported since
    2026-12-12: break/pause stays on this PC, so it can no longer carry these
    transport tests.
    """
    session_id = db.start_session(
        session_type="meeting",
        source=source,
        start_ts=start,
        note=note,
        reason=reason,
    )
    db.end_session("meeting", end)
    return int(session_id)


def _saved_client(
    client_session_id: str, status: str = "saved", code: str | None = None
) -> TrackerClientSessionResult:
    return TrackerClientSessionResult(
        client_session_id=str(client_session_id), status=status, attendance_id=900, code=code
    )


def _client_key(db: Database, session_id: int) -> str:
    """The ``<installation>:<rowId>`` key the Outbox gives this session.

    The key is not the bare row id any more (INT-020): two PCs, or a reinstall,
    both start at row 1 and used to overwrite each other's sessions. The scan is
    idempotent, so calling it here only makes the row exist.
    """
    db.sync_client_session_outbox()
    row = db.get_client_session_outbox_row(int(session_id))
    assert row is not None
    return str(row["client_session_id"])


def test_closed_session_is_enqueued_with_the_documented_payload(tmp_path: Path) -> None:
    db = _db(tmp_path)
    session_id = _closed_meeting(db, note=" rested ", reason="Fajr")
    api = FakeApi()  # no acks: every item is held for retry, but the wire call is captured

    _uploader(db, api).send_client_sessions()
    assert len(api.client_session_calls) == 1
    [item] = api.client_session_calls[0]
    assert item == {
        "clientSessionId": _client_key(db, session_id),
        "type": "meeting",
        "source": "tray",
        "startTs": BASE,
        "endTs": BASE + 600,
        "note": "rested",
        "reason": "Fajr",
        "isPause": False,
    }


def test_a_break_is_never_uploaded(tmp_path: Path) -> None:
    """Break/pause is local-only: no queued row, no wire call, closed or open."""
    db = _db(tmp_path)
    db.start_session(session_type="break", source="auto", start_ts=BASE)
    api = FakeApi()

    assert _uploader(db, api).send_client_sessions() == 0
    assert api.client_session_calls == []

    db.end_session("break", BASE + 600)
    assert _uploader(db, api).send_client_sessions() == 0
    assert api.client_session_calls == []


def test_closed_session_is_enqueued_only_once(tmp_path: Path) -> None:
    db = _db(tmp_path)
    _closed_meeting(db)
    api = FakeApi(client_session_results=[_saved_client(_client_key(db, 1))])
    uploader = _uploader(db, api)

    assert uploader.send_client_sessions() == 1
    assert uploader.send_client_sessions() == 0
    assert len(api.client_session_calls) == 1


def test_saved_parks_the_row_as_synced(tmp_path: Path) -> None:
    db = _db(tmp_path)
    session_id = _closed_meeting(db)
    api = FakeApi(client_session_results=[_saved_client(_client_key(db, session_id), "saved")])
    uploader = _uploader(db, api)

    assert uploader.send_client_sessions() == 1
    row = db.get_client_session_outbox_row(session_id)
    assert row is not None and row["state"] == "synced"
    assert row["server_ack_status"] == "saved"
    assert db.get_due_client_session_outbox(limit=10, ignore_backoff=True) == []


def test_unchanged_parks_the_row_as_synced(tmp_path: Path) -> None:
    db = _db(tmp_path)
    session_id = _closed_meeting(db)
    api = FakeApi(client_session_results=[_saved_client(_client_key(db, session_id), "unchanged")])
    uploader = _uploader(db, api)

    assert uploader.send_client_sessions() == 1
    assert db.get_client_session_outbox_row(session_id)["state"] == "synced"


def test_refused_is_parked_final_and_not_resent(tmp_path: Path) -> None:
    db = _db(tmp_path)
    session_id = _closed_meeting(db)
    api = FakeApi(client_session_results=[_saved_client(_client_key(db, session_id), "refused", "event_invalid")])
    uploader = _uploader(db, api)

    assert uploader.send_client_sessions() == 1
    row = db.get_client_session_outbox_row(session_id)
    assert row is not None and row["state"] == "terminal_refused"
    assert row["last_error_code"] == "event_invalid"
    # Identical bytes are never sent again.
    assert uploader.send_client_sessions() == 0
    assert len(api.client_session_calls) == 1


def test_transient_failure_retries_with_identical_bytes(tmp_path: Path) -> None:
    db = _db(tmp_path)
    session_id = _closed_meeting(db)
    api = FakeApi(client_session_error=TrackerApiError(None, "network_error", "The ERP server is unavailable."))
    uploader = _uploader(db, api)

    assert uploader.send_client_sessions() == 0
    assert api.client_session_calls and api.client_session_calls[0]
    assert db.get_due_client_session_outbox(limit=5, ignore_backoff=True)

    api.client_session_error = None
    api.client_session_results = [_saved_client(_client_key(db, session_id))]
    assert uploader.send_client_sessions(force=True) == 1
    # The stored payload bytes were resent verbatim (the Server answers
    # "unchanged" for a duplicate id, never double-counting the session).
    assert api.client_session_calls[1] == api.client_session_calls[0]
    assert db.get_client_session_outbox_row(session_id)["state"] == "synced"


def test_rate_limited_client_session_honours_retry_after(tmp_path: Path) -> None:
    db = _db(tmp_path)
    _closed_meeting(db)
    api = FakeApi(
        client_session_error=TrackerApiError(429, "rate_limited", "Too many requests.", retry_after_seconds=120)
    )

    _uploader(db, api).send_client_sessions()

    assert db.get_due_client_session_outbox(limit=5, now_utc=_iso(BASE + 100), ignore_backoff=False) == []
    # Retry-After (120s from NOW=BASE+150) means due from BASE+270 onward.
    assert db.get_due_client_session_outbox(limit=5, now_utc=_iso(BASE + 280), ignore_backoff=False)


def test_edited_session_is_requeued_with_the_new_payload(tmp_path: Path) -> None:
    db = _db(tmp_path)
    session_id = _closed_meeting(db)
    api = FakeApi(client_session_results=[_saved_client(_client_key(db, session_id))])
    uploader = _uploader(db, api)
    assert uploader.send_client_sessions() == 1

    db.update_session_note_or_reason(session_id, note="late lunch")
    assert uploader.send_client_sessions() == 1
    assert api.client_session_calls[1][0]["note"] == "late lunch"


def test_upload_pending_reports_the_client_sessions_counter(tmp_path: Path) -> None:
    db = _db(tmp_path)
    session_id = _closed_meeting(db)
    api = FakeApi(client_session_results=[_saved_client(_client_key(db, session_id))])

    counts = _uploader(db, api).upload_pending(force=True)
    assert counts == {"segments": 0, "events": 0, "client_sessions": 1}


def test_orphaned_client_session_rows_are_dropped(tmp_path: Path) -> None:
    import sqlite3

    db = _db(tmp_path)
    session_id = _closed_meeting(db)
    api = FakeApi(client_session_results=[_saved_client(_client_key(db, session_id))])
    uploader = _uploader(db, api)
    assert uploader.send_client_sessions() == 1
    # Simulate the session row disappearing (no production path does this
    # today): the next scan must drop the transport row instead of resending.
    with sqlite3.connect(db.db_path) as conn:
        conn.execute("DELETE FROM sessions WHERE id = ?", (session_id,))
        conn.commit()
    assert uploader.send_client_sessions() == 0
    assert len(api.client_session_calls) == 1


# ---------------------------------------------------------------------------
# INT-033: a refused batch must not park the data for 24 hours
# ---------------------------------------------------------------------------


def test_a_403_holds_the_batch_for_an_hour_not_a_day(tmp_path: Path) -> None:
    db = _db(tmp_path)
    _closed_meeting(db)
    api = FakeApi(
        client_session_error=TrackerApiError(
            403, "auth.forbidden", "Change your password in the phone app first."
        )
    )

    _uploader(db, api).send_client_sessions()

    [row] = db.get_due_client_session_outbox(limit=5, ignore_backoff=True)
    retry_at = datetime.fromisoformat(str(row["next_attempt_at_utc"]).replace("Z", "+00:00"))
    delay = retry_at.timestamp() - NOW.timestamp()
    assert delay == pytest.approx(FORBIDDEN_RETRY_DELAY_SECONDS, abs=5)
    # Not the 24-hour support hold.
    assert delay < PERMANENT_HOLD_SECONDS / 2


def test_a_successful_hello_releases_the_held_batch(tmp_path: Path) -> None:
    """One 403 then success: the rows go out on the next cycle after sign-in."""
    db = _db(tmp_path)
    _closed_meeting(db)
    api = FakeApi(
        client_session_error=TrackerApiError(403, "auth.forbidden", "Refused.")
    )
    uploader = _uploader(db, api)

    assert uploader.send_client_sessions() == 0
    assert db.get_due_client_session_outbox(limit=5, now_utc=_iso(BASE + 60), ignore_backoff=False) == []

    api.client_session_error = None
    api.client_session_results = [
        _saved_client(str(item["clientSessionId"])) for item in api.client_session_calls[0]
    ]
    assert uploader.clear_holds() >= 1
    assert uploader.send_client_sessions() == 1


def test_a_locally_unreadable_payload_stays_parked(tmp_path: Path) -> None:
    """A verdict this client reached itself is not released by a Hello."""
    import sqlite3

    db = _db(tmp_path)
    _closed_meeting(db)
    db.sync_client_session_outbox()
    conn = sqlite3.connect(db.db_path)
    try:
        conn.execute("UPDATE remote_client_session_outbox SET payload_json = '{not json'")
        conn.commit()
    finally:
        conn.close()

    api = FakeApi()
    uploader = _uploader(db, api)
    assert uploader.send_client_sessions() == 0

    uploader.clear_holds()

    [row] = db.get_due_client_session_outbox(limit=5, ignore_backoff=True)
    assert row["last_error_code"] == "local_payload_invalid"
    assert row["next_attempt_at_utc"] is not None, "the hold must survive the Hello"


# ---------------------------------------------------------------------------
# INT-015: queued rows belong to the account that queued them
# ---------------------------------------------------------------------------


def test_nothing_queued_by_one_account_is_sent_by_another(tmp_path: Path) -> None:
    db = _db(tmp_path)
    db.set_outbox_scope("bussma", "employee-A")
    _queue_segment(db, application="secret-client.exe")
    db.record_input_event(ts=BASE, app_name="secret-client.exe", remote_attendance_id="900")
    assert db.get_due_remote_segment_outbox(ignore_backoff=True)
    assert db.get_due_remote_event_outbox(ignore_backoff=True)

    # A signs out, B signs in on the same Windows profile.
    db.set_outbox_scope("bussma", "employee-B")

    assert db.get_due_remote_segment_outbox(ignore_backoff=True) == []
    assert db.get_due_remote_event_outbox(ignore_backoff=True) == []

    api = FakeApi()
    uploader = _uploader(db, api)
    assert uploader.send_segments(force=True) == 0
    assert uploader.send_events(force=True) == 0
    assert api.segment_calls == []
    assert api.event_calls == []


def test_the_owning_account_still_sends_its_rows(tmp_path: Path) -> None:
    db = _db(tmp_path)
    db.set_outbox_scope("bussma", "employee-A")
    _queue_segment(db)
    db.set_outbox_scope("bussma", "employee-B")
    # B works and queues something of their own.
    segment_b = _queue_segment(db, start=BASE + 500, end=BASE + 600)
    # A signs back in: A's rows are still there, B's are not sent under A.
    db.set_outbox_scope("bussma", "employee-A")

    due = db.get_due_remote_segment_outbox(ignore_backoff=True)
    assert [row["segment_id"] for row in due] != [segment_b]
    assert all(row["segment_id"] != segment_b for row in due)
    assert len(due) == 1


def test_a_different_tenant_is_isolated_too(tmp_path: Path) -> None:
    db = _db(tmp_path)
    db.set_outbox_scope("tenant-one", "employee-1")
    _queue_segment(db)
    db.set_outbox_scope("tenant-two", "employee-1")

    assert db.get_due_remote_segment_outbox(ignore_backoff=True) == []


def test_rows_queued_before_scoping_are_adopted_once(tmp_path: Path) -> None:
    """Pre-upgrade rows are claimed by the first account that signs in.

    Doing nothing would strand them for ever; claiming them at the upgrade is
    the only moment they can only belong to the person at this machine.
    """
    db = _db(tmp_path)
    _queue_segment(db)  # no scope set yet: what an upgrade finds
    assert db.get_due_remote_segment_outbox(ignore_backoff=True)

    db.set_outbox_scope("bussma", "employee-A")

    due = db.get_due_remote_segment_outbox(ignore_backoff=True)
    assert len(due) == 1
    assert due[0]["user_id"] == "employee-A"

    # A second account does not inherit them.
    db.set_outbox_scope("bussma", "employee-B")
    assert db.get_due_remote_segment_outbox(ignore_backoff=True) == []
