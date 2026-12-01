"""Per-item acknowledgment handling for Remote Work uploads (Appendix C.2)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

from time_tracker.core.database import Database
from time_tracker.core.remote_upload import RemoteUploader
from time_tracker.system.tts_api import (
    TrackerApiError,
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
    ) -> None:
        self.segment_results = segment_results or []
        self.event_results = event_results or []
        self.session = session
        self.segment_error = segment_error
        self.event_error = event_error
        self.segment_calls: list[tuple[str, list[dict]]] = []
        self.event_calls: list[tuple[str, list[dict]]] = []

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


def test_revoked_snapshot_discards_segment_before_upload(tmp_path: Path) -> None:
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
    assert uploader.upload_pending() == {"segments": 0, "events": 0}
    assert uploader.last_upload_failed is True
    assert db.has_failed_remote_outbox() is True

    # Normal cycle immediately after failure skips the backed-off item.
    assert uploader.upload_pending() == {"segments": 0, "events": 0}
    assert api.upload_activity_segments.call_count == 1

    # Forced manual retry bypasses backoff and clears failure state on success.
    api.upload_activity_segments.side_effect = None
    api.upload_activity_segments.return_value = TrackerSegmentBatchResult(
        batch_id="batch-1",
        server_time_utc=_iso(BASE + 100),
        results=[TrackerSegmentResult(segment_id=segment_id, status="saved", attendance_id="900", project_id="25", code=None)],
        session=None,
    )
    assert uploader.upload_pending(force=True) == {"segments": 1, "events": 0}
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
    # Ten flushes inside one 60s window would be 20 calls; the cap is 15, so
    # at most seven flushes (14 calls) may pass and the 8th is refused.
    for step in range(10):
        with patch("time.monotonic", return_value=1000.0 + step * 6.0):
            uploader.upload_pending(force=True)

    assert api.upload_activity_segments.call_count == 7
    # Only Segments are queued here, so the event batch short-circuits before
    # any HTTP call; the budget still reserved two calls per flush.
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

    assert suppressed == {"segments": 0, "events": 0}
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

