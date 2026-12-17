"""Unit tests for TimeTracker config and database."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from time_tracker.core.config import Config, load_config
from time_tracker.core.database import Database


class TestConfig(unittest.TestCase):
    def test_default_config_creation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            cfg_path = Path(tmp_dir) / "config.json"
            cfg = load_config(cfg_path)
            self.assertFalse(hasattr(cfg, "daily_target_hours"))
            # Idle-threshold fallback mirrors the Server default of 3 minutes
            # (TrackerUserSettings.DefaultIdleThresholdSeconds = 180).
            self.assertEqual(cfg.grace_period_seconds, 180)
            self.assertEqual(cfg.tick_interval_seconds, 5)
            self.assertTrue(cfg.autostart_enabled)
            self.assertTrue(cfg_path.exists())

    def test_corrupt_config_recreates_defaults(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            cfg_path = Path(tmp_dir) / "config.json"
            cfg_path.write_text("{corrupted json contents", encoding="utf-8")
            cfg = load_config(cfg_path)
            self.assertFalse(hasattr(cfg, "daily_target_hours"))
            # File should now contain valid JSON
            self.assertNotIn('"work_start"', cfg_path.read_text(encoding="utf-8"))

    def test_stored_meeting_windows_are_kept_when_they_are_valid(self) -> None:
        """Audit F9: a valid positive meeting window is the operator's choice.

        Values that once were defaults (60 / 20 / 120 / 10) used to be rewritten
        to the current default on every load, so they could never be configured.
        They are now kept as stored (within the accepted range).
        """
        with tempfile.TemporaryDirectory() as tmp_dir:
            cfg_path = Path(tmp_dir) / "config.json"
            for stored_min, stored_grace in ((60, 120), (20, 20), (60, 10), (45, 0)):
                cfg_path.write_text(
                    json.dumps(
                        {
                            "meeting_min_seconds": stored_min,
                            "meeting_end_grace_seconds": stored_grace,
                        }
                    ),
                    encoding="utf-8",
                )
                cfg = load_config(cfg_path)
                self.assertEqual(cfg.meeting_min_seconds, stored_min)
                self.assertEqual(cfg.meeting_end_grace_seconds, stored_grace)

    def test_an_invalid_meeting_window_falls_back_to_the_default_only(self) -> None:
        """Audit F9: one malformed key must not reset the rest of the file."""
        with tempfile.TemporaryDirectory() as tmp_dir:
            cfg_path = Path(tmp_dir) / "config.json"
            cfg_path.write_text(
                json.dumps(
                    {
                        "meeting_min_seconds": "soon",
                        "meeting_end_grace_seconds": -5,
                        "language": "ar",
                        "update_source_path": "https://example.test/version.json",
                        "enable_window_context": False,
                        "presence_check_override_min": 2,
                    }
                ),
                encoding="utf-8",
            )
            cfg = load_config(cfg_path)
            self.assertEqual(cfg.meeting_min_seconds, 10)
            self.assertEqual(cfg.meeting_end_grace_seconds, 0)
            # The rest of the file survives the bad values.
            self.assertEqual(cfg.language, "ar")
            self.assertEqual(cfg.update_source_path, "https://example.test/version.json")
            self.assertFalse(cfg.enable_window_context)
            self.assertEqual(cfg.presence_check_override_min, 2)

    def test_a_bad_numeric_key_does_not_wipe_other_settings(self) -> None:
        """Audit F9: each key is coerced on its own, never the whole file."""
        with tempfile.TemporaryDirectory() as tmp_dir:
            cfg_path = Path(tmp_dir) / "config.json"
            cfg_path.write_text(
                json.dumps(
                    {
                        "tick_interval_seconds": "five",
                        "backup_keep_count": None,
                        "retention_days": "many",
                        "language": "ar",
                        "enable_app_tracking": False,
                    }
                ),
                encoding="utf-8",
            )
            cfg = load_config(cfg_path)
            self.assertEqual(cfg.tick_interval_seconds, 5)
            self.assertEqual(cfg.backup_keep_count, 8)
            self.assertEqual(cfg.retention_days, 90)
            self.assertEqual(cfg.language, "ar")
            self.assertFalse(cfg.enable_app_tracking)

    def test_a_chosen_meeting_window_is_kept(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            cfg_path = Path(tmp_dir) / "config.json"
            cfg_path.write_text(
                '{"meeting_min_seconds": 45, "meeting_end_grace_seconds": 90}',
                encoding="utf-8",
            )
            cfg = load_config(cfg_path)
            self.assertEqual(cfg.meeting_min_seconds, 45)
            self.assertEqual(cfg.meeting_end_grace_seconds, 90)


class TestDatabase(unittest.TestCase):
    def test_remote_work_session_snapshot_round_trip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            db = Database(Path(tmp_dir) / "data.db")
            db.save_remote_work_session(
                attendance_id="123",
                project_id="25",
                project_name="ERP Project",
                check_in_utc="2026-11-27T07:00:00.000Z",
                is_open=True,
                tracker_allowed=True,
                source="hello",
            )

            active = db.get_active_remote_work_session()
            self.assertIsNotNone(active)
            assert active is not None
            self.assertEqual(active["attendance_id"], "123")
            self.assertEqual(active["project_id"], "25")
            self.assertEqual(active["project_name"], "ERP Project")
            self.assertEqual(active["is_open"], 1)

            db.clear_active_remote_work_sessions(source="signalr")
            self.assertIsNone(db.get_active_remote_work_session())

    def test_input_event_keeps_remote_session_and_project_separate_from_local_project(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            db = Database(Path(tmp_dir) / "data.db")
            # Cached Server projects are keyed on remote_id; the local row id is
            # only the storage key used by sessions.
            db.replace_projects_cache([{"remote_id": "25", "name": "ERP Project"}])
            local_project = int(db.get_project_by_remote_id("25")["id"])

            db.record_input_event(
                1_700_000_000,
                app_name="chrome.exe",
                source="input",
                project_id=local_project,
                remote_attendance_id="123",
                remote_project_id="25",
                remote_project_name="ERP Project",
            )

            rows = db.get_input_events_with_remote_details(
                1_699_999_000,
                1_700_001_000,
            )
            self.assertEqual(
                rows,
                [
                    (
                        1_700_000_000,
                        "chrome.exe",
                        "input",
                        local_project,
                        "123",
                        "25",
                        "ERP Project",
                        "",
                    )
                ],
            )

    def test_input_events_and_sessions(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            db_path = Path(tmp_dir) / "data.db"
            db = Database(db_path)

            # Insert input events
            db.record_input_event(100)
            db.record_input_event(100)  # duplicate, should be ignored
            db.record_input_event(200)
            events = db.get_input_events_between(50, 250)
            self.assertEqual(events, [100, 200])

            # Session lifecycle
            sid = db.start_session(session_type="meeting", source="tray", start_ts=100)
            open_s = db.get_open_session("meeting")
            self.assertIsNotNone(open_s)
            self.assertEqual(open_s["id"], sid)

            # Ending session
            closed = db.end_session("meeting", end_ts=300)
            self.assertEqual(len(closed), 1)
            self.assertEqual(closed[0]["duration"], 200)
            self.assertIsNone(db.get_open_session("meeting"))

            # Past session (retroactive meeting)
            past_id = db.add_past_session(
                session_type="meeting",
                start_ts=500,
                end_ts=900,
                source="manual",
                note="Client Review",
                reason="",
            )
            self.assertGreater(past_id, 0)

            # Database backup
            backup_file = db.backup_database(Path(tmp_dir))
            self.assertTrue(backup_file.exists())
            self.assertGreater(backup_file.stat().st_size, 0)

            # Close all on quit
            db.start_session("overtime", "auto", 400)
            count = db.close_all_open_sessions(end_ts=500)
            self.assertEqual(count, 1)
            self.assertEqual(len(db.get_all_open_sessions()), 0)

            # Test get_recorded_dates
            dates = db.get_recorded_dates()
            self.assertIsInstance(dates, list)
            self.assertGreaterEqual(len(dates), 1)

    def test_remote_segment_outbox_is_durable_and_deduplicates_by_segment_id(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            db = Database(Path(tmp_dir) / "data.db")
            segment_id = db.save_remote_activity_segment(
                attendance_id="123",
                project_id="25",
                project_name="ERP",
                application="chrome.exe",
                start_utc="2026-11-27T07:00:00.000Z",
                end_utc="2026-11-27T07:30:00.000Z",
                original_start_epoch=1764226800,
                original_end_epoch=1764228600,
            )
            first_outbox_id = db.queue_remote_activity_segment(
                segment_id=segment_id,
                payload={"attendanceId": "123", "segmentId": segment_id},
            )
            second_outbox_id = db.queue_remote_activity_segment(
                segment_id=segment_id,
                payload={"attendanceId": "123", "segmentId": segment_id},
            )

            self.assertEqual(first_outbox_id, second_outbox_id)
            pending = db.get_pending_remote_segment_outbox()
            self.assertEqual(len(pending), 1)
            self.assertEqual(pending[0]["segment_id"], segment_id)
            self.assertEqual(pending[0]["state"], "pending")

            db.update_remote_segment_outbox_state(
                segment_id=segment_id,
                state="synced",
                server_ack_status="unchanged",
            )
            self.assertEqual(db.get_pending_remote_segment_outbox(), [])

    def test_retention_preserves_remote_attributed_raw_events(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            db = Database(Path(tmp_dir) / "data.db")
            db.record_input_event(
                1_700_000_000,
                app_name="chrome.exe",
                source="input",
                remote_attendance_id="123",
                remote_project_id="25",
                remote_project_name="ERP",
            )
            db.record_input_event(
                1_699_999_999,
                app_name="local.exe",
                source="input",
            )

            deleted = db.delete_input_events_before(1_700_000_000)
            self.assertEqual(deleted, 1)
            rows = db.get_input_events_with_remote_details(
                1_699_999_000,
                1_700_000_002,
            )
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0][4], "123")

    def test_orphan_session_cleanup_with_heartbeat(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            db_path = Path(tmp_dir) / "data.db"
            db = Database(db_path)

            # Start a meeting that is never cleanly closed (simulating crash)
            db.start_session("meeting", "tray", start_ts=1000, note="Sudden Crash Meeting")
            self.assertEqual(len(db.get_all_open_sessions()), 1)

            # Heartbeat was recorded at 1450
            db.record_heartbeat(1450)

            # Startup cleanup runs
            orphans_cleaned = db.cleanup_orphan_sessions()
            self.assertEqual(orphans_cleaned, 1)
            self.assertEqual(len(db.get_all_open_sessions()), 0)

            # Check that end_ts was assigned to heartbeat timestamp 1450
            sessions = db.get_sessions_between(900, 2000)
            self.assertEqual(len(sessions), 1)
            self.assertEqual(sessions[0]["end_ts"], 1450)
            self.assertIn("Recovered", sessions[0]["note"])

    def test_retention_cleanup(self) -> None:
        import time
        with tempfile.TemporaryDirectory() as tmp_dir:
            db_path = Path(tmp_dir) / "data.db"
            db = Database(db_path)

            now_ts = int(time.time())
            old_ts = now_ts - (100 * 86400)  # 100 days old
            recent_ts = now_ts - (10 * 86400)  # 10 days old

            db.record_input_event(old_ts, "old_app.exe")
            db.record_input_event(recent_ts, "recent_app.exe")

            # Clean events older than 90 days
            deleted = db.cleanup_old_events(retention_days=90)
            self.assertEqual(deleted, 1)

            events = db.get_input_events_between(0, now_ts + 1000)
            self.assertEqual(events, [recent_ts])


if __name__ == "__main__":
    unittest.main()


class TestClientSessionOutbox(unittest.TestCase):
    """INT-002: the v11 Outbox that uploads closed sessions to client-sessions.

    Breaks are local-only since 2026-12-12 (the product reports active work
    only), so these tests drive the machinery with ``meeting`` sessions and one
    test pins the break exclusion.
    """

    def test_schema_v11_creates_the_client_session_outbox(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            db = Database(Path(tmp_dir) / "data.db")
            row = db._execute_with_retry(
                lambda conn: conn.execute(
                    "SELECT version FROM schema_version ORDER BY rowid DESC LIMIT 1"
                ).fetchone()
            )
            self.assertIsNotNone(row)
            self.assertGreaterEqual(int(row["version"]), 11)
            tables = {
                r["name"]
                for r in db._execute_with_retry(
                    lambda conn: conn.execute(
                        "SELECT name FROM sqlite_master WHERE type='table'"
                    ).fetchall()
                )
            }
            self.assertIn("remote_client_session_outbox", tables)
            self.assertIn("idx_remote_client_session_outbox_state", {
                r["name"]
                for r in db._execute_with_retry(
                    lambda conn: conn.execute(
                        "SELECT name FROM sqlite_master WHERE type='index'"
                    ).fetchall()
                )
            })

    def test_sync_enqueues_closed_sessions_once_and_skips_open_ones(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            db = Database(Path(tmp_dir) / "data.db")
            base = 1_764_000_000
            open_id = db.start_session(session_type="meeting", source="tray", start_ts=base)
            # An open session has no end yet: nothing to report.
            self.assertEqual(db.sync_client_session_outbox(), 0)
            db.end_session("meeting", base + 5)
            self.assertEqual(db.sync_client_session_outbox(), 1)
            row = db.get_client_session_outbox_row(open_id)
            self.assertIsNotNone(row)
            self.assertEqual(row["state"], "pending")
            # INT-020: the key is ``<installation>:<rowId>``, never the bare row
            # id — two PCs, or a reinstall, both start at 1 and would overwrite
            # each other's sessions on the Server.
            client_session_id = str(row["client_session_id"])
            prefix, _, row_part = client_session_id.partition(":")
            self.assertTrue(prefix, "the installation prefix must not be empty")
            self.assertLessEqual(len(client_session_id), 64)
            self.assertEqual(row_part, str(open_id))
            payload = json.loads(row["payload_json"])
            self.assertEqual(
                payload,
                {
                    "clientSessionId": client_session_id,
                    "type": "meeting",
                    "source": "tray",
                    "startTs": base,
                    "endTs": base + 5,
                    "note": None,
                    "reason": None,
                    "isPause": False,
                },
            )

            closed_id = db.start_session(session_type="meeting", source="auto", start_ts=base + 10, reason="standup")
            db.end_session("meeting", base + 700)
            self.assertNotEqual(closed_id, open_id)
            # Only the newly closed session is queued; the first is already stored.
            self.assertEqual(db.sync_client_session_outbox(), 1)
            payload_two = json.loads(db.get_client_session_outbox_row(closed_id)["payload_json"])
            self.assertEqual(payload_two["reason"], "standup")
            self.assertEqual(payload_two["isPause"], False)
            # Idempotent: a third scan queues nothing new.
            self.assertEqual(db.sync_client_session_outbox(), 0)

    def test_a_closed_break_is_never_queued(self) -> None:
        """Break/pause stays on this PC: the Server is never told about it."""
        with tempfile.TemporaryDirectory() as tmp_dir:
            db = Database(Path(tmp_dir) / "data.db")
            base = 1_764_000_000
            break_id = db.start_session(session_type="break", source="tray", start_ts=base)
            db.end_session("break", base + 600)

            self.assertEqual(db.sync_client_session_outbox(), 0)
            self.assertIsNone(db.get_client_session_outbox_row(break_id))

    def test_a_break_queued_by_an_older_build_is_dropped(self) -> None:
        """A pending break row left in the Outbox must not leak after upgrade."""
        import sqlite3

        with tempfile.TemporaryDirectory() as tmp_dir:
            db = Database(Path(tmp_dir) / "data.db")
            base = 1_764_000_000
            break_id = db.start_session(session_type="break", source="tray", start_ts=base)
            db.end_session("break", base + 600)
            # Simulate the row an older build would have queued.
            conn = sqlite3.connect(db.db_path)
            try:
                conn.execute(
                    "INSERT INTO remote_client_session_outbox "
                    "(outbox_id, local_session_id, client_session_id, payload_json, state, "
                    " attempt_count, created_at_utc, updated_at_utc) "
                    "VALUES ('o1', ?, 'legacy:1', '{}', 'pending', 0, 'x', 'x')",
                    (break_id,),
                )
                conn.commit()
            finally:
                conn.close()

            self.assertEqual(db.sync_client_session_outbox(), 0)
            self.assertIsNone(db.get_client_session_outbox_row(break_id))

    def test_two_installations_never_share_a_client_session_id(self) -> None:
        """INT-020: the same row id on two PCs used to overwrite each other."""
        import sqlite3

        keys: list[str] = []
        for name in ("pc1.db", "pc2.db"):
            with tempfile.TemporaryDirectory() as tmp_dir:
                db = Database(Path(tmp_dir) / name)
                session_id = db.start_session(session_type="meeting", source="tray", start_ts=1_764_000_000)
                db.end_session("meeting", 1_764_000_060)
                self.assertEqual(db.sync_client_session_outbox(), 1)
                conn = sqlite3.connect(db.db_path)
                try:
                    keys.append(
                        json.loads(
                            conn.execute(
                                "SELECT payload_json FROM remote_client_session_outbox"
                            ).fetchone()[0]
                        )["clientSessionId"]
                    )
                finally:
                    conn.close()
                self.assertEqual(session_id, 1, "both installations start at row 1")
        self.assertEqual(len(set(keys)), 2, f"both PCs sent the same key: {keys}")

    def test_sessions_past_the_scan_limit_are_still_queued(self) -> None:
        """INT-032: 500 synced rows used to hide session 501 from the scan."""
        import sqlite3

        with tempfile.TemporaryDirectory() as tmp_dir:
            db = Database(Path(tmp_dir) / "data.db")
            base = 1_764_000_000
            for index in range(500):
                db.start_session(session_type="meeting", source="tray", start_ts=base + index * 100)
                db.end_session("meeting", base + index * 100 + 60)
            self.assertEqual(db.sync_client_session_outbox(), 500)
            conn = sqlite3.connect(db.db_path)
            try:
                conn.execute("UPDATE remote_client_session_outbox SET state = 'synced'")
                conn.commit()
            finally:
                conn.close()
            newest = db.start_session(session_type="meeting", source="tray", start_ts=base + 500 * 100)
            db.end_session("meeting", base + 500 * 100 + 60)

            self.assertEqual(db.sync_client_session_outbox(), 1)
            row = db.get_client_session_outbox_row(newest)
            self.assertIsNotNone(row)
            self.assertEqual(row["state"], "pending")

    def test_closed_meetings_and_overtime_are_queued_too(self) -> None:
        """INT-019: only ``break`` was queued, so the dashboard showed 0/0."""
        with tempfile.TemporaryDirectory() as tmp_dir:
            db = Database(Path(tmp_dir) / "data.db")
            base = 1_764_000_000
            meeting = db.start_session(session_type="meeting", source="auto", start_ts=base)
            db.end_session("meeting", base + 600)
            overtime = db.start_session(session_type="overtime", source="auto", start_ts=base + 700)
            db.end_session("overtime", base + 1_300)

            self.assertEqual(db.sync_client_session_outbox(), 2)
            types = {
                json.loads(row["payload_json"])["type"]
                for row in (
                    db.get_client_session_outbox_row(meeting),
                    db.get_client_session_outbox_row(overtime),
                )
            }
            self.assertEqual(types, {"meeting", "overtime"})

    def test_an_already_synced_row_keeps_the_key_it_was_created_with(self) -> None:
        """A resend must not re-key a row the Server already stores."""
        import sqlite3

        with tempfile.TemporaryDirectory() as tmp_dir:
            db = Database(Path(tmp_dir) / "data.db")
            session_id = db.start_session(session_type="meeting", source="tray", start_ts=1_764_000_000)
            db.end_session("meeting", 1_764_000_060)
            db.sync_client_session_outbox()
            original = db.get_client_session_outbox_row(session_id)["client_session_id"]
            conn = sqlite3.connect(db.db_path)
            try:
                conn.execute("UPDATE remote_client_session_outbox SET state = 'synced'")
                conn.commit()
            finally:
                conn.close()

            db.update_session_note_or_reason(session_id, note="late lunch")

            self.assertEqual(db.sync_client_session_outbox(), 1)
            row = db.get_client_session_outbox_row(session_id)
            self.assertEqual(row["client_session_id"], original)
            self.assertEqual(json.loads(row["payload_json"])["clientSessionId"], original)

    def test_call_start_project_choice_is_uploaded_and_resends_the_same_key(self) -> None:
        """meetingProjectId comes from the call-start prompt, not the legacy local id."""
        import sqlite3

        with tempfile.TemporaryDirectory() as tmp_dir:
            db = Database(Path(tmp_dir) / "data.db")
            base = 1_764_000_000
            meeting = db.start_session(session_type="meeting", source="auto", start_ts=base)
            self.assertTrue(
                db.set_meeting_project_choice(
                    base, meeting_project_id=12, remote_project_id=7
                )
            )
            db.end_session("meeting", base + 600)
            self.assertEqual(db.sync_client_session_outbox(), 1)
            row = db.get_client_session_outbox_row(meeting)
            key = str(row["client_session_id"])
            payload = json.loads(row["payload_json"])
            self.assertEqual(payload["remoteProjectId"], 7)
            self.assertEqual(payload["meetingProjectId"], 12)
            # The legacy local project id stays untouched: dashboards read it.
            conn = sqlite3.connect(db.db_path)
            try:
                self.assertIsNone(
                    conn.execute("SELECT project_id FROM sessions WHERE id = ?", (meeting,)).fetchone()[0]
                )
            finally:
                conn.close()

            # "Unlisted project" is a late answer after the row was synced:
            # the field is omitted and the SAME clientSessionId is re-queued.
            conn = sqlite3.connect(db.db_path)
            try:
                conn.execute("UPDATE remote_client_session_outbox SET state = 'synced'")
                conn.commit()
            finally:
                conn.close()
            self.assertTrue(
                db.set_meeting_project_choice(
                    base, meeting_project_id=None, remote_project_id=7
                )
            )
            self.assertEqual(db.sync_client_session_outbox(), 1)
            row = db.get_client_session_outbox_row(meeting)
            self.assertEqual(row["client_session_id"], key)
            resent = json.loads(row["payload_json"])
            self.assertNotIn("meetingProjectId", resent)
            self.assertEqual(resent["remoteProjectId"], 7)
            self.assertEqual(resent["startTs"], base)
            self.assertEqual(resent["endTs"], base + 600)

    def test_non_meeting_rows_never_carry_meeting_project_id(self) -> None:
        import sqlite3

        with tempfile.TemporaryDirectory() as tmp_dir:
            db = Database(Path(tmp_dir) / "data.db")
            base = 1_764_000_000
            overtime = db.start_session(session_type="overtime", source="tray", start_ts=base)
            conn = sqlite3.connect(db.db_path)
            try:
                conn.execute(
                    "UPDATE sessions SET meeting_project_id = 12, remote_project_id = 7 WHERE id = ?",
                    (overtime,),
                )
                conn.commit()
            finally:
                conn.close()
            db.end_session("overtime", base + 600)
            db.sync_client_session_outbox()
            payload = json.loads(db.get_client_session_outbox_row(overtime)["payload_json"])
            self.assertNotIn("meetingProjectId", payload)
            self.assertEqual(payload["remoteProjectId"], 7)
