"""Tests for the Server-keyed project cache and report attribution.

Phase 1 (BRD FR-16.10 / FR-03.5): projects are owned by the TTS Server. The
Desktop keeps a read-only cache keyed on the Server project id and attributes
tracked time through `input_events.remote_project_id`; the legacy local
`project_id` survives only for historical rows.
"""

from __future__ import annotations

import sqlite3
import tempfile
import unittest
from datetime import date, datetime, time, timedelta
from pathlib import Path

from time_tracker.core.calculator import (
    calculate_project_usage,
    normalize_event_records,
    project_usage_key,
)
from time_tracker.core.config import Config
from time_tracker.core.database import SCHEMA_VERSION, Database
from time_tracker.core.retention import project_breakdown, project_usage_dict
from time_tracker.system.tts_api import TrackerProject, parse_project, parse_projects


def _ts(d: date, hour: int, minute: int = 0) -> int:
    return int(datetime.combine(d, time(hour, minute)).timestamp())


def _proj(remote_id, name, active=True, **kw):
    return {"remote_id": str(remote_id), "name": name, "active": active, **kw}


class TestProjectCache(unittest.TestCase):
    """The cache is the only project storage the app writes."""

    def setUp(self) -> None:
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.db = Database(Path(self.tmp_dir.name) / "data.db")

    def tearDown(self) -> None:
        self.db.close()
        self.tmp_dir.cleanup()

    def test_schema_has_no_name_unique_constraint(self) -> None:
        """Two Server projects may share a name; the old UNIQUE(name) must be gone.

        Server uniqueness is per organization/BU, so a global name constraint
        would make the second insert raise IntegrityError and abort the whole
        sync.
        """
        sql = self.db._execute_with_retry(
            lambda c: c.execute(
                "SELECT sql FROM sqlite_master WHERE type='table' AND name='projects'"
            ).fetchone()[0]
        )
        self.assertNotIn("UNIQUE", sql.upper())
        self.assertIn("remote_id", sql)

    def test_same_name_projects_coexist(self) -> None:
        counts = self.db.replace_projects_cache(
            [_proj(1, "Website"), _proj(2, "Website")]
        )
        self.assertEqual(counts["received"], 2)
        rows = self.db.list_projects(include_archived=True)
        self.assertEqual(len(rows), 2)
        self.assertEqual({r["remote_id"] for r in rows}, {"1", "2"})

    def test_upsert_is_keyed_on_remote_id_not_name(self) -> None:
        self.db.replace_projects_cache([_proj(42, "Old name")])
        first = self.db.get_project_by_remote_id("42")

        counts = self.db.replace_projects_cache([_proj(42, "New name")])
        second = self.db.get_project_by_remote_id("42")

        self.assertEqual(first["id"], second["id"], "the row must be reused")
        self.assertEqual(second["name"], "New name")
        self.assertEqual(counts["inserted"], 0)
        self.assertEqual(len(self.db.list_projects(include_archived=True)), 1)

    def test_archived_flag_follows_active(self) -> None:
        self.db.replace_projects_cache([_proj(7, "Live", active=True)])
        self.assertEqual(len(self.db.list_projects()), 1)

        self.db.replace_projects_cache([_proj(7, "Live", active=False)])
        self.assertEqual(self.db.list_projects(), [])
        archived = self.db.list_projects(include_archived=True)
        self.assertEqual(len(archived), 1)
        self.assertEqual(int(archived[0]["archived"]), 1)

    def test_disappeared_projects_are_orphaned_not_deleted(self) -> None:
        """A project missing from a later sync must not lose its history."""
        self.db.replace_projects_cache([_proj(1, "Stays"), _proj(2, "Goes")])
        counts = self.db.replace_projects_cache([_proj(1, "Stays")])

        self.assertEqual(counts["orphaned"], 1)
        self.assertIsNotNone(self.db.get_project_by_remote_id("2"))
        self.assertEqual(len(self.db.list_projects(include_archived=True)), 1)
        self.assertEqual(
            len(self.db.list_projects(include_archived=True, include_orphaned=True)), 2
        )

    def test_accepts_dto_objects_and_mappings(self) -> None:
        """The dialog passes DTOs; tests and fixtures pass dicts. Both work."""
        self.db.replace_projects_cache(
            [TrackerProject(project_id="5", name="From DTO", active=True)]
        )
        self.assertEqual(self.db.get_project_by_remote_id("5")["name"], "From DTO")
        # project_id is accepted as an alias for remote_id.
        self.db.replace_projects_cache([{"project_id": "6", "name": "Aliased"}])
        self.assertEqual(self.db.get_project_by_remote_id("6")["name"], "Aliased")

    def test_legacy_rows_are_never_merged_with_server_rows(self) -> None:
        """Same name, different owner -> two rows (deliberate, not a bug)."""
        legacy_id = self.db.add_project("Website")  # deprecated, still inserts
        self.db.replace_projects_cache([_proj(42, "Website")])

        rows = self.db.list_projects(include_archived=True)
        self.assertEqual(len(rows), 2)
        legacy = [r for r in rows if r["remote_id"] is None]
        self.assertEqual(len(legacy), 1)
        self.assertEqual(int(legacy[0]["id"]), legacy_id)

        # The Server-only view used by Settings hides the legacy row.
        server_only = self.db.list_projects(include_archived=True, include_legacy=False)
        self.assertEqual([r["remote_id"] for r in server_only], ["42"])


class TestLegacyWritesAreDeprecated(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.db = Database(Path(self.tmp_dir.name) / "data.db")

    def tearDown(self) -> None:
        self.db.close()
        self.tmp_dir.cleanup()

    def test_deprecated_writers_warn_and_do_not_raise_integrity_error(self) -> None:
        with self.assertLogs("time_tracker.core.database", level="WARNING") as log:
            pid = self.db.add_project("Legacy A")
            self.db.add_project("legacy a")  # same name, different case: allowed now
            self.db.rename_project(pid, "Renamed")
            self.db.set_project_archived(pid, True)

        joined = "\n".join(log.output)
        self.assertIn("deprecated", joined)
        rows = self.db.list_projects(include_archived=True)
        self.assertEqual(len(rows), 2)

    def test_empty_name_still_rejected(self) -> None:
        with self.assertRaises(ValueError):
            self.db.add_project("   ")


class TestBackfillFromEvents(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.db = Database(Path(self.tmp_dir.name) / "data.db")

    def tearDown(self) -> None:
        self.db.close()
        self.tmp_dir.cleanup()

    def test_backfill_creates_placeholder_cache_rows(self) -> None:
        base = _ts(date(2026, 11, 9), 9)
        self.db.record_input_events_batch(
            [
                (base, "chrome.exe", "input", None, "77"),
                (base + 60, "chrome.exe", "input", None, "77"),
                (base + 120, "excel.exe", "input", None, "88"),
            ]
        )
        counts = self.db.backfill_project_cache_from_events()
        self.assertEqual(counts["projects"], 2)
        self.assertEqual(counts["events"], 3)

        row = self.db.get_project_by_remote_id("77")
        self.assertIsNotNone(row)
        self.assertIn("77", str(row["name"]))  # placeholder carries the id

        # Idempotent.
        again = self.db.backfill_project_cache_from_events()
        self.assertEqual(again["projects"], 0)
        self.assertEqual(again["events"], 0)

    def test_backfill_does_not_overwrite_real_names(self) -> None:
        self.db.replace_projects_cache([_proj(77, "Real Project")])
        base = _ts(date(2026, 11, 9), 9)
        self.db.record_input_events_batch([(base, "a.exe", "input", None, "77")])
        self.db.backfill_project_cache_from_events()
        self.assertEqual(self.db.get_project_by_remote_id("77")["name"], "Real Project")


class TestRemoteAttribution(unittest.TestCase):
    """Reports key on the Server project id, with a legacy local fallback."""

    def setUp(self) -> None:
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.db = Database(Path(self.tmp_dir.name) / "data.db")
        self.config = Config()
        self.day = date(2026, 11, 9)  # Monday

        self.db.replace_projects_cache(
            [_proj(101, "Alpha"), _proj(102, "Beta")]
        )
        self.alpha_local = int(self.db.get_project_by_remote_id("101")["id"])
        self.beta_local = int(self.db.get_project_by_remote_id("102")["id"])

    def tearDown(self) -> None:
        self.db.close()
        self.tmp_dir.cleanup()

    def test_usage_key_scheme(self) -> None:
        self.assertEqual(project_usage_key("42", 7), "r:42")
        self.assertEqual(project_usage_key(None, 7), "l:7")
        self.assertEqual(project_usage_key("  ", 7), "l:7")
        self.assertEqual(project_usage_key(None, None), "")

    def test_events_carry_remote_project_id(self) -> None:
        base = _ts(self.day, 10)
        self.db.record_input_event(
            base, app_name="chrome.exe", project_id=None, remote_project_id="101"
        )
        details = self.db.get_input_events_with_details(base - 1, base + 1)
        self.assertEqual(len(details[0]), 5, "5-tuple (ts, app, src, pid, remote)")
        self.assertEqual(details[0][4], "101")

    def test_breakdown_groups_by_server_id_and_names_from_cache(self) -> None:
        base = _ts(self.day, 10)
        # 30 minutes on Alpha (server id), 15 on Beta, one untagged event.
        for i in range(31):
            self.db.record_input_event(
                base + i * 60, app_name="chrome.exe", remote_project_id="101"
            )
        for i in range(1, 16):
            self.db.record_input_event(
                base + 1800 + i * 60, app_name="excel.exe", remote_project_id="102"
            )
        self.db.record_input_event(_ts(self.day, 8), app_name="notepad.exe")

        rows = project_breakdown(self.db, self.config, self.day, self.day)
        by_remote = {r["remote_project_id"]: r for r in rows}

        self.assertIn("101", by_remote)
        self.assertIn("102", by_remote)
        self.assertEqual(by_remote["101"]["name"], "Alpha")
        self.assertEqual(by_remote["102"]["name"], "Beta")
        self.assertEqual(by_remote["101"]["project_id"], self.alpha_local)
        self.assertGreater(by_remote["101"]["worked_sec"], by_remote["102"]["worked_sec"])
        self.assertIn("Unassigned", {r["name"] for r in rows})

    def test_breakdown_falls_back_to_local_id_for_legacy_events(self) -> None:
        legacy_id = self.db.add_project("Old Local")
        base = _ts(self.day, 10)
        for i in range(20):
            self.db.record_input_event(
                base + i * 60, app_name="chrome.exe", project_id=legacy_id
            )
        rows = project_breakdown(self.db, self.config, self.day, self.day)
        named = {r["name"]: r for r in rows}
        self.assertIn("Old Local", named)
        self.assertIsNone(named["Old Local"]["remote_project_id"])
        self.assertEqual(named["Old Local"]["project_id"], legacy_id)

    def test_unknown_server_id_stays_traceable(self) -> None:
        """A pruned cache row must not collapse the project into 'Unassigned'."""
        base = _ts(self.day, 10)
        for i in range(10):
            self.db.record_input_event(
                base + i * 60, app_name="chrome.exe", remote_project_id="999"
            )
        rows = project_breakdown(self.db, self.config, self.day, self.day)
        labels = {r["name"] for r in rows}
        self.assertIn("Project #999", labels)
        self.assertNotIn("Unassigned", labels)

    def test_project_usage_dict_uses_remote_keys(self) -> None:
        base = _ts(self.day, 10)
        for i in range(10):
            self.db.record_input_event(
                base + i * 60, app_name="chrome.exe", remote_project_id="101"
            )
        usage = project_usage_dict(self.db, self.config, self.day)
        self.assertTrue(any(k.startswith("r:") for k in usage), usage)

    def test_calculate_project_usage_exposes_remote_id(self) -> None:
        base = _ts(self.day, 10)
        for i in range(10):
            self.db.record_input_event(
                base + i * 60, app_name="chrome.exe", remote_project_id="101"
            )
        records = self.db.get_input_events_with_details(base - 1, base + 1000)
        normalized = normalize_event_records(records)
        # (ts, app, source, project_id, remote_project_id, context) — the local
        # context label is the trailing sixth element.
        self.assertEqual(len(normalized[0]), 6)
        self.assertEqual(normalized[0][4], "101")
        self.assertEqual(normalized[0][5], "")
        usage = calculate_project_usage(records, grace_seconds=180)
        self.assertTrue(any(item.remote_project_id == "101" for item in usage))

    def test_breakdown_merges_session_time_into_server_row(self) -> None:
        """Meeting/overtime time must not split a Server project into 2 rows.

        Sessions only store the legacy local id. Before this was resolved
        through the cache, a project with worked time on ``r:101`` and a
        meeting on ``l:<local id>`` produced two report rows: one with the
        hours and one showing only meeting seconds.
        """
        base = _ts(self.day, 10)
        for i in range(31):
            self.db.record_input_event(
                base + i * 60, app_name="chrome.exe", remote_project_id="101"
            )
        self.db.add_past_session(
            session_type="meeting",
            start_ts=_ts(self.day, 14),
            end_ts=_ts(self.day, 15),
            source="manual",
            note="Sync",
            project_id=self.alpha_local,
        )

        rows = project_breakdown(self.db, self.config, self.day, self.day)
        alpha_rows = [r for r in rows if r["remote_project_id"] == "101"]
        self.assertEqual(len(alpha_rows), 1, f"expected one Alpha row, got {rows}")
        self.assertEqual(alpha_rows[0]["name"], "Alpha")
        self.assertGreater(alpha_rows[0]["worked_sec"], 0)
        self.assertGreater(alpha_rows[0]["meeting_sec"], 0)
        self.assertEqual(alpha_rows[0]["sessions"], 1)
        # No orphan `l:` row for the same project.
        self.assertFalse(
            [r for r in rows if r["remote_project_id"] is None and r["project_id"] == self.alpha_local]
        )

    def test_breakdown_keeps_local_only_session_project_in_l_namespace(self) -> None:
        """A session on a project with no Server id must stay in ``l:``."""
        legacy_id = self.db.add_project("Old Local")
        self.db.add_past_session(
            session_type="meeting",
            start_ts=_ts(self.day, 14),
            end_ts=_ts(self.day, 15),
            source="manual",
            note="Sync",
            project_id=legacy_id,
        )
        rows = project_breakdown(self.db, self.config, self.day, self.day)
        named = {r["name"]: r for r in rows}
        self.assertIn("Old Local", named)
        self.assertIsNone(named["Old Local"]["remote_project_id"])
        self.assertGreater(named["Old Local"]["meeting_sec"], 0)


class TestV9ToV10Migration(unittest.TestCase):
    """Build a genuine pre-v10 database and migrate it."""

    LEGACY_SCHEMA = """
    CREATE TABLE schema_version (version INTEGER NOT NULL);
    INSERT INTO schema_version (version) VALUES (9);
    CREATE TABLE projects (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        name TEXT NOT NULL UNIQUE,
        archived INTEGER NOT NULL DEFAULT 0,
        created_ts INTEGER,
        color TEXT
    );
    INSERT INTO projects (id, name, archived, created_ts) VALUES (1, 'Alpha', 0, 100);
    INSERT INTO projects (id, name, archived, created_ts) VALUES (2, 'Beta', 0, 200);
    INSERT INTO projects (id, name, archived, created_ts) VALUES (7, 'Gamma', 1, 300);
    CREATE TABLE input_events (
        ts INTEGER PRIMARY KEY,
        app_name TEXT,
        source TEXT,
        project_id INTEGER,
        remote_project_id TEXT,
        remote_project_name TEXT,
        remote_attendance_id TEXT
    );
    INSERT INTO input_events (ts, app_name, source, project_id) VALUES (1000, 'a.exe', 'input', 1);
    INSERT INTO input_events (ts, app_name, source, project_id) VALUES (1001, 'a.exe', 'input', 7);
    """

    def setUp(self) -> None:
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp_dir.name) / "legacy.db"
        conn = sqlite3.connect(self.path)
        conn.executescript(self.LEGACY_SCHEMA)
        conn.commit()
        conn.close()

    def tearDown(self) -> None:
        self.tmp_dir.cleanup()

    def test_migration_preserves_rows_and_ids(self) -> None:
        db = Database(self.path)
        try:
            rows = db.list_projects(include_archived=True)
            self.assertEqual(len(rows), 3)
            # Original primary keys survive: input_events.project_id still points
            # at the right rows.
            self.assertEqual(sorted(int(r["id"]) for r in rows), [1, 2, 7])
            self.assertEqual({r["name"] for r in rows}, {"Alpha", "Beta", "Gamma"})
            self.assertTrue(all(r["remote_id"] is None for r in rows))
            # Archived state is preserved.
            gamma = next(r for r in rows if r["name"] == "Gamma")
            self.assertEqual(int(gamma["archived"]), 1)
        finally:
            db.close()

    def test_migration_drops_unique_and_adds_columns(self) -> None:
        db = Database(self.path)
        try:
            sql = db._execute_with_retry(
                lambda c: c.execute(
                    "SELECT sql FROM sqlite_master WHERE type='table' AND name='projects'"
                ).fetchone()[0]
            )
            self.assertNotIn("UNIQUE", sql.upper())
            cols = {
                r[1]
                for r in db._execute_with_retry(
                    lambda c: c.execute("PRAGMA table_info(projects)").fetchall()
                )
            }
            self.assertTrue({"remote_id", "remote_updated_at", "orphaned_at"} <= cols)

            version = db._execute_with_retry(
                lambda c: c.execute("SELECT version FROM schema_version LIMIT 1").fetchone()[0]
            )
            self.assertEqual(int(version), SCHEMA_VERSION)
        finally:
            db.close()

    def test_migration_recreates_indexes(self) -> None:
        db = Database(self.path)
        try:
            indexes = {
                r[0]
                for r in db._execute_with_retry(
                    lambda c: c.execute(
                        "SELECT name FROM sqlite_master WHERE type='index' AND tbl_name='projects'"
                    ).fetchall()
                )
            }
            self.assertIn("idx_projects_remote", indexes)
            self.assertIn("idx_projects_name", indexes)
        finally:
            db.close()

    def test_migration_takes_a_backup_and_is_idempotent(self) -> None:
        """The pre-migration copy exists, holds the old data, and reopen is a no-op."""
        from unittest.mock import patch

        from time_tracker.core import database as db_mod

        backup_dir = Path(self.tmp_dir.name) / "Backups"
        with patch.object(db_mod, "get_backups_dir", return_value=backup_dir):
            db = Database(self.path)
            db.close()

        # The backup name carries the *current* schema version, so the glob
        # must follow SCHEMA_VERSION instead of hard-coding v10 (v11 exists
        # since the client-session Outbox, INT-002).
        backups = sorted(backup_dir.glob(f"pre_migration_v9_to_v{db_mod.SCHEMA_VERSION}_*.db"))
        self.assertEqual(len(backups), 1, f"expected one backup, found {backups}")

        # The backup is a faithful copy of the *pre*-migration schema.
        conn = sqlite3.connect(backups[0])
        try:
            version = conn.execute("SELECT version FROM schema_version LIMIT 1").fetchone()[0]
            self.assertEqual(int(version), 9)
            names = {r[0] for r in conn.execute("SELECT name FROM projects").fetchall()}
            self.assertEqual(names, {"Alpha", "Beta", "Gamma"})
        finally:
            conn.close()

        # Re-opening must not re-run the migration or duplicate data.
        with patch.object(db_mod, "get_backups_dir", return_value=backup_dir):
            db = Database(self.path)
            try:
                self.assertEqual(len(db.list_projects(include_archived=True)), 3)
                version = db._execute_with_retry(
                    lambda c: c.execute("SELECT version FROM schema_version LIMIT 1").fetchone()[0]
                )
                self.assertEqual(int(version), SCHEMA_VERSION)
            finally:
                db.close()
        # A second open must not produce a second backup.
        self.assertEqual(len(list(backup_dir.glob("pre_migration_*.db"))), 1)

    def test_after_migration_two_same_name_server_projects_fit(self) -> None:
        db = Database(self.path)
        try:
            counts = db.replace_projects_cache([_proj(1, "Alpha"), _proj(2, "Alpha")])
            self.assertEqual(counts["received"], 2)
            # Legacy "Alpha" stays separate from both.
            self.assertEqual(len(db.list_projects(include_archived=True)), 5)
        finally:
            db.close()


class TestProjectDtoParsing(unittest.TestCase):
    def test_parse_single_project(self) -> None:
        p = parse_project(
            {
                "id": 42,
                "name": " Website ",
                "active": False,
                "status": "Completed",
                "updatedAt": "2026-11-01T10:00:00Z",
            }
        )
        self.assertEqual(p.project_id, "42")
        self.assertEqual(p.name, "Website")
        self.assertFalse(p.active)
        self.assertEqual(p.status, "Completed")

    def test_missing_active_defaults_to_active(self) -> None:
        self.assertTrue(parse_project({"id": 1, "name": "X"}).active)

    def test_envelope_and_duplicates(self) -> None:
        projects = parse_projects(
            {"items": [{"id": 1, "name": "A"}, {"id": 1, "name": "A again"}]}
        )
        self.assertEqual(len(projects), 1)

    def test_rejects_missing_identity(self) -> None:
        from time_tracker.system.tts_api import TrackerApiError

        for bad in ([{"name": "no id"}], [{"id": 1}], "not a list"):
            with self.assertRaises(TrackerApiError):
                parse_projects(bad)


class TestArchivedProjectClockIn(unittest.TestCase):
    """Server PR #178 refuses attendance on an archived project.

    The Server answers ``success: false`` with ``status: "ProjectArchived"``.
    The Desktop must surface that as a terminal condition, not as the generic
    "clock-in blocked" — the employee cannot fix it by retrying.
    """

    def test_parse_clock_in_result_exposes_status(self) -> None:
        from time_tracker.system.tts_api import parse_clock_in_result

        result = parse_clock_in_result(
            {
                "success": False,
                "status": "ProjectArchived",
                "message": "Website is archived. It no longer takes attendance.",
            }
        )
        self.assertFalse(result.success)
        self.assertIsNone(result.attendance_id)
        self.assertEqual(result.status, "ProjectArchived")
        self.assertIn("archived", result.message or "")

    def test_parse_clock_in_result_status_is_optional(self) -> None:
        """Older servers omit `status`; parsing must not break."""
        from time_tracker.system.tts_api import parse_clock_in_result

        result = parse_clock_in_result({"success": True, "attendanceId": 9})
        self.assertTrue(result.success)
        self.assertIsNone(result.status)

    def test_closed_status_set_covers_archived_and_ended(self) -> None:
        from time_tracker.system.tts_api import CLOSED_PROJECT_STATUSES

        self.assertIn("ProjectArchived", CLOSED_PROJECT_STATUSES)
        self.assertIn("ProjectEnded", CLOSED_PROJECT_STATUSES)

    def test_project_closed_message_is_translated(self) -> None:
        """The new key must exist in both languages, or `t()` returns the key."""
        from time_tracker.localization.i18n import TRANSLATIONS

        for lang in ("en", "ar"):
            message = TRANSLATIONS[lang].get("overtime.project_closed")
            self.assertTrue(message, f"missing overtime.project_closed for {lang}")
            self.assertNotEqual(message, "overtime.project_closed")


    def test_project_closed_message_names_the_project(self) -> None:
        """The employee must see *which* project is archived, not a generic line."""
        from time_tracker.localization.i18n import TRANSLATIONS, t

        for lang in ("en", "ar"):
            raw = TRANSLATIONS[lang]["overtime.project_closed"]
            self.assertIn("{project}", raw, f"overtime.project_closed has no {{project}} in {lang}")
            rendered = t("overtime.project_closed", lang, project="Bussma ERP")
            self.assertIn("Bussma ERP", rendered)
            self.assertNotIn("{project}", rendered)


if __name__ == "__main__":
    unittest.main()
