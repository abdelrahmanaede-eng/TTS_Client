"""SQLite Database manager for TimeTracker.

Handles input event logs, meeting/break sessions, persistent settings,
and safe atomic backups to %LOCALAPPDATA%\\TimeTracker\\Backups.

The database file and every backup are encrypted at rest with Windows DPAPI
(see :mod:`time_tracker.core.crypto`): the file is decrypted while the app is
running and re-encrypted on close, so a copied database, a backup or another
Windows account cannot read the stored activity data.
Thread-safe with a single write lock and automatic retry with backoff.
"""

from __future__ import annotations

import atexit
import json
import logging
import os
import sqlite3
import sys
import tempfile
import threading
import time
import uuid
import weakref
from collections.abc import Mapping
from contextlib import contextmanager
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Callable, TypeVar

from time_tracker.core import crypto
from time_tracker.core.config import get_app_dir, resolve_writable_dir

logger = logging.getLogger(__name__)

#: Suffix ``cleanup_orphan_sessions`` appends to a row it had to close at
#: startup. ``reopen_recent_meeting_session`` strips it again when the same
#: meeting is resumed after a quick restart.
ORPHAN_RECOVERY_NOTE_SUFFIX = " [Recovered after unexpected shutdown]"

T = TypeVar("T")


@contextmanager
def _atomic(conn: sqlite3.Connection):
    """Run the block in one explicit transaction on an autocommit connection.

    The connection is opened with ``isolation_level=None`` (autocommit), so a
    multi-statement write is only atomic if it says ``BEGIN`` itself. Nested
    use is safe: a block that finds a transaction already open joins it and
    leaves the commit/rollback to the outer block.
    """
    started = not conn.in_transaction
    if started:
        conn.execute("BEGIN IMMEDIATE")
    try:
        yield
    except BaseException:
        if started and conn.in_transaction:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:  # pragma: no cover - handle already gone
                logger.debug("Rollback failed inside _atomic", exc_info=True)
        raise
    else:
        if started:
            conn.execute("COMMIT")

# Schema version written to the schema_version table. Bump it whenever a
# migration is added; migrations themselves stay idempotent.
SCHEMA_VERSION = 15  # v15: a closed Remote Work session keeps its `check_out_utc`

SCHEMA = """
CREATE TABLE IF NOT EXISTS schema_version (
    version INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS input_events (
    ts INTEGER PRIMARY KEY,
    app_name TEXT,
    source TEXT DEFAULT 'input',
    day TEXT,
    remote_attendance_id TEXT,
    remote_project_id TEXT,
    remote_project_name TEXT,
    -- v13: label of the foreground surface: the browser page title (capped at
    -- 80 chars) or a meeting provider, never a URL (2026-12-11 decision 75).
    -- Uploaded only when the Server advertises activityContextEnabled.
    context TEXT
);

CREATE TABLE IF NOT EXISTS sessions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    start_ts INTEGER NOT NULL,
    end_ts INTEGER,
    session_type TEXT NOT NULL CHECK(session_type IN ('meeting', 'overtime', 'break')),
    source TEXT NOT NULL CHECK(source IN ('auto', 'tray', 'manual')),
    note TEXT,
    reason TEXT,
    is_pause INTEGER NOT NULL DEFAULT 0,
    day TEXT,
    change_day TEXT
);

CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS projects (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    remote_id TEXT,
    name TEXT NOT NULL,
    archived INTEGER NOT NULL DEFAULT 0,
    created_ts INTEGER,
    color TEXT,
    remote_updated_at TEXT,
    orphaned_at INTEGER,
    tracker_allowed INTEGER,
    remote_eligible INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS remote_work_sessions (
    attendance_id TEXT PRIMARY KEY,
    project_id TEXT,
    project_name TEXT,
    check_in_utc TEXT,
    check_out_utc TEXT,
    is_open INTEGER NOT NULL DEFAULT 0,
    tracker_allowed INTEGER NOT NULL DEFAULT 0,
    first_seen_utc TEXT,
    last_seen_utc TEXT,
    source TEXT NOT NULL,
    reconciled_utc TEXT
);

CREATE TABLE IF NOT EXISTS remote_activity_segments (
    segment_id TEXT PRIMARY KEY,
    attendance_id TEXT NOT NULL,
    project_id TEXT,
    project_name TEXT,
    application TEXT,
    context TEXT,
    start_utc TEXT NOT NULL,
    end_utc TEXT NOT NULL,
    original_start_epoch INTEGER NOT NULL,
    original_end_epoch INTEGER NOT NULL,
    payload_hash TEXT,
    created_at_utc TEXT NOT NULL,
    updated_at_utc TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS remote_segment_outbox (
    outbox_id TEXT PRIMARY KEY,
    segment_id TEXT NOT NULL UNIQUE,
    batch_id TEXT,
    payload_json TEXT NOT NULL,
    state TEXT NOT NULL CHECK(state IN ('pending', 'uploading', 'synced', 'failed', 'terminal_outside', 'terminal_refused', 'conflict')),
    attempt_count INTEGER NOT NULL DEFAULT 0,
    next_attempt_at_utc TEXT,
    last_attempt_at_utc TEXT,
    last_error_code TEXT,
    last_error_message TEXT,
    server_ack_status TEXT,
    server_ack_at_utc TEXT,
    tenant TEXT,
    user_id TEXT,
    created_at_utc TEXT NOT NULL,
    updated_at_utc TEXT NOT NULL,
    FOREIGN KEY(segment_id) REFERENCES remote_activity_segments(segment_id) ON DELETE RESTRICT
);

CREATE TABLE IF NOT EXISTS remote_event_outbox (
    event_ts INTEGER PRIMARY KEY,
    attendance_id TEXT NOT NULL,
    batch_id TEXT,
    payload_json TEXT NOT NULL,
    state TEXT NOT NULL CHECK(state IN ('pending', 'uploading', 'synced', 'failed', 'terminal_outside', 'terminal_refused')),
    attempt_count INTEGER NOT NULL DEFAULT 0,
    next_attempt_at_utc TEXT,
    last_attempt_at_utc TEXT,
    last_error_code TEXT,
    server_ack_status TEXT,
    tenant TEXT,
    user_id TEXT,
    created_at_utc TEXT NOT NULL,
    updated_at_utc TEXT NOT NULL
);

-- Client-session Outbox (INT-002): transport state for uploading closed meeting
-- sessions to POST api/Attendance/tracker/client-sessions. Break sessions are
-- local-only and are never queued here. ``client_session_id``
-- is the sessions row id as text (protocol: "a resend updates"), and the
-- payload bytes are built once and stored so a retry sends identical data.
-- Unlike the Segment/Event outboxes, terminal rows are KEPT (state 'synced' /
-- 'terminal_refused'): they are the durable "already reported" marker for the
-- enqueue scan, so a reported break is never re-enqueued with the same payload.
CREATE TABLE IF NOT EXISTS remote_client_session_outbox (
    outbox_id TEXT PRIMARY KEY,
    local_session_id INTEGER NOT NULL UNIQUE,
    client_session_id TEXT NOT NULL,
    batch_id TEXT,
    payload_json TEXT NOT NULL,
    state TEXT NOT NULL CHECK(state IN ('pending', 'uploading', 'synced', 'failed', 'terminal_refused')),
    attempt_count INTEGER NOT NULL DEFAULT 0,
    next_attempt_at_utc TEXT,
    last_attempt_at_utc TEXT,
    last_error_code TEXT,
    server_ack_status TEXT,
    server_ack_at_utc TEXT,
    tenant TEXT,
    user_id TEXT,
    created_at_utc TEXT NOT NULL,
    updated_at_utc TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS daily_summary (
    date TEXT PRIMARY KEY,
    worked_sec INTEGER NOT NULL DEFAULT 0,
    overtime_sec INTEGER NOT NULL DEFAULT 0,
    meeting_sec INTEGER NOT NULL DEFAULT 0,
    break_sec INTEGER NOT NULL DEFAULT 0,
    target_sec INTEGER NOT NULL DEFAULT 0,
    app_secs TEXT NOT NULL DEFAULT '{}',
    project_secs TEXT NOT NULL DEFAULT '{}',
    unclassified_meeting_sec INTEGER NOT NULL DEFAULT 0,
    updated_ts INTEGER,
    data_version INTEGER NOT NULL DEFAULT 0
);

CREATE INDEX IF NOT EXISTS idx_sessions_start_end ON sessions (start_ts, end_ts);
CREATE INDEX IF NOT EXISTS idx_sessions_open ON sessions (session_type, end_ts);
CREATE INDEX IF NOT EXISTS idx_events_ts ON input_events (ts);
CREATE INDEX IF NOT EXISTS idx_remote_work_sessions_open ON remote_work_sessions (is_open, attendance_id);
CREATE INDEX IF NOT EXISTS idx_remote_segments_attendance ON remote_activity_segments (attendance_id, start_utc);
CREATE INDEX IF NOT EXISTS idx_remote_outbox_state ON remote_segment_outbox (state, next_attempt_at_utc);
CREATE INDEX IF NOT EXISTS idx_remote_event_outbox_state ON remote_event_outbox (state, next_attempt_at_utc);
CREATE INDEX IF NOT EXISTS idx_remote_client_session_outbox_state ON remote_client_session_outbox (state, next_attempt_at_utc);
-- PERF-06 day indexes are created in _init_db() after the column migrations,
-- because legacy tables gain the columns later in this same function.
"""


def get_default_db_path() -> Path:
    return get_app_dir() / "data.db"


def get_backups_dir() -> Path:
    """Return the backup directory, with a fallback chain for restricted environments.

    Priority:
    0. ``TIMETRACKER_BACKUPS_DIR`` (explicit override: a locked-down PC, a
       portable install, or a test run that must not touch the user's profile).
       Ignored in the frozen (installed) build: backups contain the employee's
       activity data and an environment variable must not be able to move them
       into a synced or shared folder.
    1. %LOCALAPPDATA%\\TimeTracker\\Backups            (private per-user folder)
    2. %USERPROFILE%\\Documents\\TimeTracker\\Backups  (legacy location)
    3. %TEMP%\\TimeTracker\\Backups                    (last resort temp folder)

    ``%LOCALAPPDATA%`` comes first because ``Documents`` may be redirected to
    OneDrive: a backup there would leave the PC through cloud sync.
    """
    override = os.environ.get("TIMETRACKER_BACKUPS_DIR", "").strip()
    if override:
        if getattr(sys, "frozen", False):
            logger.warning(
                "Ignoring TIMETRACKER_BACKUPS_DIR in the installed build; "
                "backups stay in %LOCALAPPDATA%\\TimeTracker\\Backups."
            )
        else:
            try:
                return Path(override).expanduser()
            except (OSError, ValueError):
                logger.warning("Ignoring an unusable TIMETRACKER_BACKUPS_DIR: %r", override)
    candidates = [
        get_app_dir() / "Backups",
        Path.home() / "Documents" / "TimeTracker" / "Backups",
        Path(tempfile.gettempdir()) / "TimeTracker" / "Backups",
    ]
    fallback = Path(tempfile.gettempdir()) / "TimeTracker" / "Backups"
    return resolve_writable_dir(candidates, fallback)


#: Server project ``status`` values that mean "this project no longer takes
#: attendance". Mirrors ``time_tracker.system.tts_api.CLOSED_PROJECT_STATUSES``
#: (kept here so the DB layer never imports the HTTP layer).
_CLOSED_PROJECT_STATUSES: frozenset[str] = frozenset({"ProjectArchived", "ProjectEnded"})

#: Every live ``Database`` so a caller can close the ones that live inside a
#: directory it is about to delete (tests use throw-away directories, and
#: Windows refuses to delete a file that a cached connection still holds).
_live_databases: "weakref.WeakSet[Database]" = weakref.WeakSet()


def _close_and_encrypt_live_databases() -> None:  # pragma: no cover - atexit
    """Close every open database on interpreter exit so it is encrypted at rest."""
    for db in list(_live_databases):
        try:
            db.close()
        except (sqlite3.Error, OSError):
            pass


atexit.register(_close_and_encrypt_live_databases)


def close_databases_under(directory: str | os.PathLike[str]) -> int:
    """Close every open ``Database`` whose file sits inside ``directory``.

    Returns how many were closed. A closed database reopens on its next
    operation, so this is safe to call at any time.
    """
    try:
        root = os.path.abspath(os.fspath(directory))
    except (TypeError, ValueError):
        return 0
    prefix = root.rstrip("\\/") + os.sep
    closed = 0
    for db in list(_live_databases):
        try:
            path = os.path.abspath(db.db_path)
        except (AttributeError, TypeError, ValueError):
            continue
        if path == root or path.startswith(prefix):
            db.close()
            closed += 1
    return closed


class Database:
    #: Keep one connection per database instead of opening one per operation.
    #: A fresh connection to a WAL database costs ~12 ms here (SQLite has to
    #: open the file, the ``-wal`` and the ``-shm`` index), while a statement on
    #: a reused connection costs ~0.01 ms — and every one of those 12 ms was
    #: spent holding :attr:`_lock`, blocking the other threads.
    #: A cached handle keeps the file open, so anything that deletes the
    #: database must call :meth:`close` first (``close_databases_under`` does it
    #: for a whole directory; the test suite calls it from ``conftest``).
    persistent_connections = True

    def __init__(self, db_path: Path | str | None = None) -> None:
        self.db_path = str(db_path or get_default_db_path())
        self._lock = threading.Lock()
        # PRAGMA journal_mode is persistent in the file, so it only has to be set
        # once per database instead of on every statement (P1-3).
        self._wal_enabled = False
        self._conn: sqlite3.Connection | None = None
        # Parsed attendance snapshots for worked-time parity with the Server.
        # Invalidated whenever a snapshot is saved or closed.
        self._remote_session_spans_cache: list[tuple[int, int | None, bool]] | None = None
        # INT-015: the account whose Remote Work rows may be queued and sent.
        # Empty until a session is known, which keeps the previous behaviour for
        # a caller that never sets one.
        self._outbox_tenant = ""
        self._outbox_user_id = ""
        _live_databases.add(self)
        # The file on disk may be DPAPI-encrypted from a previous run: unlock
        # it before reading the schema or taking a pre-migration copy.
        self._unlock_data_file()
        # Item 3: never migrate an existing database without a copy of it.
        self._backup_before_migration()
        self._init_db()

    def _unlock_data_file(self) -> None:
        """Decrypt the database file if it is encrypted at rest."""
        try:
            crypto.decrypt_file_in_place(self.db_path)
        except crypto.DataProtectionError as exc:
            logger.error("Database file %s cannot be decrypted: %s", self.db_path, exc)
            raise
        except OSError as exc:
            logger.warning("Could not unlock database file %s: %s", self.db_path, exc)

    def _lock_data_file(self) -> bool:
        """Encrypt the database file at rest after a clean close.

        The WAL is checkpointed first; if any un-checkpointed WAL bytes remain
        the main file is left untouched so no committed data can be lost.
        """
        path = Path(self.db_path)
        if os.name != "nt" or not path.is_file():
            return False
        wal = Path(self.db_path + "-wal")
        try:
            if wal.exists() and wal.stat().st_size > 0:
                logger.warning(
                    "Skipping at-rest encryption of %s: un-checkpointed WAL remains.", path
                )
                return False
        except OSError:
            return False
        try:
            return crypto.encrypt_file_in_place(path)
        except (OSError, crypto.DataProtectionError) as exc:  # pragma: no cover - best effort
            logger.debug("Could not encrypt database at rest: %s", exc)
            return False

    def _existing_schema_version(self) -> int:
        """Return the schema version on disk (-1 when there is no database yet)."""
        if not Path(self.db_path).exists():
            return -1
        try:
            conn = sqlite3.connect(self.db_path, timeout=10.0)
            try:
                row = conn.execute("SELECT version FROM schema_version LIMIT 1").fetchone()
            finally:
                conn.close()
        except sqlite3.Error:
            return -1
        if not row or row[0] is None:
            return 0
        return int(row[0])

    def _backup_before_migration(self) -> Path | None:
        """Copy the database before any schema change (item 3).

        The copy uses SQLite's online backup API and lands in
        ``Documents\\TimeTracker\\Backups`` as
        ``pre_migration_v<old>_to_v<new>_<timestamp>.db``. If the copy fails the
        migration is aborted with :class:`RuntimeError`, so an unbacked database
        is never modified.
        """
        old_version = self._existing_schema_version()
        if old_version < 0 or old_version >= SCHEMA_VERSION:
            return None

        target: Path | None = None
        try:
            target_dir = get_backups_dir()
            stamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
            target = target_dir / f"pre_migration_v{old_version}_to_v{SCHEMA_VERSION}_{stamp}.db"
            target_dir.mkdir(parents=True, exist_ok=True)
            try:
                target.unlink(missing_ok=True)
            except OSError:
                pass
            source = sqlite3.connect(self.db_path, timeout=10.0)
            try:
                dest = sqlite3.connect(str(target))
                try:
                    source.backup(dest)
                finally:
                    dest.close()
            finally:
                source.close()
        except (sqlite3.Error, OSError) as exc:
            raise RuntimeError(
                f"Could not back up the database before the v{old_version} -> "
                f"v{SCHEMA_VERSION} migration ({exc}). The migration was aborted "
                "and no data was changed."
            ) from exc

        # The pre-migration copy is as sensitive as the live database: encrypt
        # it at rest like every other backup.
        crypto.encrypt_file_in_place(target)
        logger.info("Pre-migration backup written to %s", target)
        Database.prune_pre_migration_backups(target_dir)
        return target

    @staticmethod
    def prune_pre_migration_backups(backup_dir: Path, max_age_days: int = 30) -> int:
        """Delete pre-migration backups older than ``max_age_days`` (item 3).

        These copies are deliberately excluded from ``backup_keep_count`` pruning
        so a migration can always be rolled back.
        """
        cutoff = time.time() - max_age_days * 86400
        removed = 0
        try:
            files = list(backup_dir.glob("pre_migration_*.db"))
        except OSError:
            return 0
        for path in files:
            try:
                if path.stat().st_mtime < cutoff:
                    path.unlink()
                    removed += 1
            except OSError as exc:
                logger.debug("Could not remove old pre-migration backup %s: %s", path, exc)
        return removed

    def _get_connection(self) -> sqlite3.Connection:
        """Return the open connection, opening it on first use (PERF-02)."""
        if not self.persistent_connections:
            return self._open_connection()
        conn = self._conn
        if conn is None:
            conn = self._open_connection()
            self._conn = conn
        return conn

    def _open_connection(self) -> sqlite3.Connection:
        self._unlock_data_file()
        conn = sqlite3.connect(
            self.db_path,
            timeout=10.0,
            check_same_thread=False,
            isolation_level=None,
        )
        conn.row_factory = sqlite3.Row
        if not self._wal_enabled:
            conn.execute("PRAGMA journal_mode = WAL;")
            self._wal_enabled = True
        conn.execute("PRAGMA synchronous = NORMAL;")
        conn.execute("PRAGMA busy_timeout = 10000;")
        return conn

    def _discard_connection(self) -> None:
        """Close and forget the cached connection (it is reopened on demand)."""
        conn, self._conn = self._conn, None
        if conn is None:
            return
        try:
            conn.close()
        except sqlite3.Error:  # pragma: no cover - closing a broken handle
            logger.debug("Could not close the cached SQLite connection", exc_info=True)

    @staticmethod
    def _rollback_quietly(conn: sqlite3.Connection) -> None:
        """Undo an unfinished transaction so the next statement starts clean."""
        try:
            if conn.in_transaction:
                conn.rollback()
        except sqlite3.Error:  # pragma: no cover - a handle that is already gone
            logger.debug("Rollback failed on a closed connection", exc_info=True)

    def close(self) -> None:
        """Close the cached connection and encrypt the file at rest.

        The next operation transparently decrypts it again, so callers see no
        difference other than the file being unreadable on disk while idle.
        """
        with self._lock:
            conn = self._conn
            if conn is not None:
                try:
                    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                except sqlite3.Error:
                    logger.debug("WAL checkpoint before close failed", exc_info=True)
            self._discard_connection()
            self._lock_data_file()

    def __del__(self) -> None:  # pragma: no cover - exercised by the GC
        try:
            conn, self._conn = getattr(self, "_conn", None), None
            if conn is not None:
                conn.close()
        except (sqlite3.Error, OSError):
            pass

    def _execute_with_retry(self, func: Callable[[sqlite3.Connection], T]) -> T:
        """Run ``func`` under the write lock, retrying a busy database 3 times.

        The 200 ms backoff happens **outside** the lock: sleeping while holding
        it stopped every other thread for the whole retry window.
        """
        retries = 3
        backoff_seconds = 0.2
        last_error: sqlite3.OperationalError | None = None

        for attempt in range(1, retries + 1):
            with self._lock:
                conn = self._get_connection()
                transient = not self.persistent_connections
                try:
                    return func(conn)
                except sqlite3.OperationalError as exc:
                    message = str(exc).lower()
                    if "locked" not in message and "busy" not in message:
                        self._rollback_quietly(conn)
                        raise
                    last_error = exc
                    self._rollback_quietly(conn)
                    if attempt >= retries:
                        raise
                except sqlite3.DatabaseError:
                    # A corrupt or unusable handle must not be reused.
                    self._discard_connection()
                    raise
                except BaseException:
                    self._rollback_quietly(conn)
                    raise
                finally:
                    if transient:
                        try:
                            conn.close()
                        except sqlite3.Error:  # pragma: no cover
                            pass
            time.sleep(backoff_seconds)

        raise last_error or RuntimeError("database operation failed")  # pragma: no cover

    def _init_db(self) -> None:
        def op(conn: sqlite3.Connection) -> None:
            # Base schema first: executescript() cannot run inside a transaction.
            conn.executescript(SCHEMA)
            cursor = conn.cursor()
            cursor.execute("INSERT INTO schema_version (version) SELECT 0 WHERE NOT EXISTS (SELECT 1 FROM schema_version)")

            # Every migration below runs in one transaction and is idempotent, so
            # an interrupted upgrade can simply be retried (B10).
            conn.execute("BEGIN IMMEDIATE")
            try:
                # 1. Automatic column migration for input_events
                cursor.execute("PRAGMA table_info(input_events)")
                ev_cols = {row["name"] for row in cursor.fetchall()}
                if "app_name" not in ev_cols:
                    cursor.execute("ALTER TABLE input_events ADD COLUMN app_name TEXT")
                if "source" not in ev_cols:
                    cursor.execute("ALTER TABLE input_events ADD COLUMN source TEXT DEFAULT 'input'")
                if "project_id" not in ev_cols:
                    cursor.execute("ALTER TABLE input_events ADD COLUMN project_id INTEGER")
                if "day" not in ev_cols:
                    cursor.execute("ALTER TABLE input_events ADD COLUMN day TEXT")
                    cursor.execute(
                        "UPDATE input_events SET day = strftime('%Y-%m-%d', ts, 'unixepoch', 'localtime') "
                        "WHERE day IS NULL"
                    )
                if "remote_attendance_id" not in ev_cols:
                    cursor.execute("ALTER TABLE input_events ADD COLUMN remote_attendance_id TEXT")
                if "remote_project_id" not in ev_cols:
                    cursor.execute("ALTER TABLE input_events ADD COLUMN remote_project_id TEXT")
                if "remote_project_name" not in ev_cols:
                    cursor.execute("ALTER TABLE input_events ADD COLUMN remote_project_name TEXT")
                if "context" not in ev_cols:
                    cursor.execute("ALTER TABLE input_events ADD COLUMN context TEXT")

                # 1b. v14: the Segment carries the same short surface label so an
                # uploaded Segment can say ``chrome.exe · YouTube`` — and so a
                # re-split Segment keeps the label it was created with.
                cursor.execute("PRAGMA table_info(remote_activity_segments)")
                seg_cols = {row["name"] for row in cursor.fetchall()}
                if "context" not in seg_cols:
                    cursor.execute("ALTER TABLE remote_activity_segments ADD COLUMN context TEXT")

                # 1c. INT-015: the Outboxes carry the account that queued each
                # row. Without it, A's unsent events were uploaded as B's time
                # after a sign-out on the same Windows profile.
                for outbox_table in (
                    "remote_segment_outbox",
                    "remote_event_outbox",
                    "remote_client_session_outbox",
                ):
                    cursor.execute(f"PRAGMA table_info({outbox_table})")
                    outbox_cols = {row["name"] for row in cursor.fetchall()}
                    if "tenant" not in outbox_cols:
                        cursor.execute(f"ALTER TABLE {outbox_table} ADD COLUMN tenant TEXT")
                    if "user_id" not in outbox_cols:
                        cursor.execute(f"ALTER TABLE {outbox_table} ADD COLUMN user_id TEXT")

                # 2. Add the new columns first so the constraint migration below
                # can copy them even on very old databases.
                cursor.execute("PRAGMA table_info(sessions)")
                pre_cols = {row["name"] for row in cursor.fetchall()}
                if "note" not in pre_cols:
                    cursor.execute("ALTER TABLE sessions ADD COLUMN note TEXT")
                if "reason" not in pre_cols:
                    cursor.execute("ALTER TABLE sessions ADD COLUMN reason TEXT")
                if "is_pause" not in pre_cols:
                    cursor.execute("ALTER TABLE sessions ADD COLUMN is_pause INTEGER NOT NULL DEFAULT 0")
                if "day" not in pre_cols:
                    cursor.execute("ALTER TABLE sessions ADD COLUMN day TEXT")
                if "change_day" not in pre_cols:
                    cursor.execute("ALTER TABLE sessions ADD COLUMN change_day TEXT")
                # Backfill in one pass; strftime is fine in UPDATE, just not in an index.
                cursor.execute(
                    "UPDATE sessions SET day = strftime('%Y-%m-%d', start_ts, 'unixepoch', 'localtime') "
                    "WHERE day IS NULL"
                )
                cursor.execute(
                    "UPDATE sessions SET change_day = strftime('%Y-%m-%d', COALESCE(end_ts, start_ts), 'unixepoch', 'localtime') "
                    "WHERE change_day IS NULL"
                )

                # 3. Check CHECK constraints on sessions table (old versions
                # only allowed a narrower set of session types and sources).
                cursor.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='sessions'")
                row = cursor.fetchone()
                if row and row["sql"] and ("'break'" not in row["sql"] or "'manual'" not in row["sql"]):
                    logger.info("Migrating sessions table schema...")
                    conn.execute("DROP TABLE IF EXISTS sessions_new")
                    conn.execute("""
                        CREATE TABLE sessions_new (
                            id INTEGER PRIMARY KEY AUTOINCREMENT,
                            start_ts INTEGER NOT NULL,
                            end_ts INTEGER,
                            session_type TEXT NOT NULL CHECK(session_type IN ('meeting', 'overtime', 'break')),
                            source TEXT NOT NULL CHECK(source IN ('auto', 'tray', 'manual')),
                            note TEXT,
                            reason TEXT,
                            is_pause INTEGER NOT NULL DEFAULT 0,
                            project_id INTEGER,
                            meeting_project_id INTEGER,
                            remote_project_id INTEGER,
                            day TEXT,
                            change_day TEXT
                        );
                    """)
                    # Copy existing data safely. project_id only exists on newer
                    # schemas, so select it conditionally to support oldest DBs.
                    # The two server-only ids are the call-start choice; they
                    # are additive and never affect local project attribution.
                    old_cols = {r["name"] for r in conn.execute("PRAGMA table_info(sessions)").fetchall()}
                    project_col = "project_id" if "project_id" in old_cols else "NULL"
                    meeting_col = "meeting_project_id" if "meeting_project_id" in old_cols else "NULL"
                    remote_col = "remote_project_id" if "remote_project_id" in old_cols else "NULL"
                    insert_sql = f"""
                        INSERT INTO sessions_new (id, start_ts, end_ts, session_type, source, note, reason, is_pause, project_id, meeting_project_id, remote_project_id, day, change_day)
                        SELECT id, start_ts, end_ts, session_type, source,
                               COALESCE(note, ''), COALESCE(reason, ''), COALESCE(is_pause, 0),
                               {project_col}, {meeting_col}, {remote_col}, day, change_day
                        FROM sessions;
                    """
                    conn.execute(insert_sql)
                    conn.execute("DROP TABLE sessions;")
                    conn.execute("ALTER TABLE sessions_new RENAME TO sessions;")
                    conn.execute("CREATE INDEX IF NOT EXISTS idx_sessions_start_end ON sessions (start_ts, end_ts);")
                    conn.execute("CREATE INDEX IF NOT EXISTS idx_sessions_open ON sessions (session_type, end_ts);")
                    logger.info("Sessions table migration complete.")

                # 4. Column migrations for sessions (project attribution)
                cursor.execute("PRAGMA table_info(sessions)")
                s_cols = {row["name"] for row in cursor.fetchall()}
                if "note" not in s_cols:
                    cursor.execute("ALTER TABLE sessions ADD COLUMN note TEXT")
                if "reason" not in s_cols:
                    cursor.execute("ALTER TABLE sessions ADD COLUMN reason TEXT")
                if "project_id" not in s_cols:
                    cursor.execute("ALTER TABLE sessions ADD COLUMN project_id INTEGER")
                # Call-start project choice (client-sessions contract). Kept
                # separate from the legacy LOCAL `project_id`: a Server project
                # id stored there would be misread as a local one by
                # retention/dashboard attribution.
                if "meeting_project_id" not in s_cols:
                    cursor.execute("ALTER TABLE sessions ADD COLUMN meeting_project_id INTEGER")
                if "remote_project_id" not in s_cols:
                    cursor.execute("ALTER TABLE sessions ADD COLUMN remote_project_id INTEGER")
                if "is_pause" not in s_cols:
                    cursor.execute("ALTER TABLE sessions ADD COLUMN is_pause INTEGER NOT NULL DEFAULT 0")

                # 5. Indexes for the attribution columns
                conn.execute("CREATE INDEX IF NOT EXISTS idx_events_project ON input_events (project_id)")
                conn.execute("CREATE INDEX IF NOT EXISTS idx_events_ts ON input_events (ts)")
                conn.execute("CREATE INDEX IF NOT EXISTS idx_events_remote_session ON input_events (remote_attendance_id)")
                conn.execute("CREATE INDEX IF NOT EXISTS idx_events_remote_project ON input_events (remote_project_id)")
                conn.execute("CREATE INDEX IF NOT EXISTS idx_remote_segments_attendance ON remote_activity_segments (attendance_id, start_utc)")
                conn.execute("CREATE INDEX IF NOT EXISTS idx_remote_outbox_state ON remote_segment_outbox (state, next_attempt_at_utc)")
                conn.execute("CREATE INDEX IF NOT EXISTS idx_sessions_project ON sessions (project_id)")
                conn.execute("CREATE INDEX IF NOT EXISTS idx_daily_summary_date ON daily_summary (date)")
                conn.execute("CREATE INDEX IF NOT EXISTS idx_events_day ON input_events (day)")
                conn.execute("CREATE INDEX IF NOT EXISTS idx_sessions_day ON sessions (day)")
                conn.execute("CREATE INDEX IF NOT EXISTS idx_sessions_change_day ON sessions (change_day)")

                # 5b. Column migrations for daily_summary (v4): unclassified
                # meeting seconds keep D3 auditable after the purge.
                cursor.execute("PRAGMA table_info(daily_summary)")
                ds_cols = {row["name"] for row in cursor.fetchall()}
                if "unclassified_meeting_sec" not in ds_cols:
                    cursor.execute(
                        "ALTER TABLE daily_summary ADD COLUMN "
                        "unclassified_meeting_sec INTEGER NOT NULL DEFAULT 0"
                    )
                if "data_version" not in ds_cols:
                    cursor.execute(
                        "ALTER TABLE daily_summary ADD COLUMN "
                        "data_version INTEGER NOT NULL DEFAULT 0"
                    )

                # 6. Projects cache (v10): `projects` is now a read-only cache of the
                # Server's projects, keyed by `remote_id`. Two different Server
                # projects may legitimately share a name (name is only unique per
                # organization/business unit on the Server), so the legacy
                # `UNIQUE COLLATE NOCASE` constraint must go. SQLite cannot drop a
                # constraint with ALTER TABLE, so the table is recreated with the
                # documented recreate-and-copy strategy. No row is ever dropped:
                # the copy keeps the original `id` values and the row count is
                # verified before the original table is replaced.
                projects_migrated = self._migrate_projects_to_cache(conn, cursor)
                if projects_migrated:
                    logger.info("Projects table migrated to the Server-keyed cache schema.")

                # 7. Closed Remote Work sessions keep their end (v15). A
                # clock-out used to only flip `is_open`, leaving
                # `check_out_utc` NULL — and the window builder skips a closed
                # session without an end, so every clock-out erased that
                # session from the day's worked total. `last_seen_utc` was
                # written at the moment of the close, so it is the right
                # repair value. Idempotent: only NULL ends are touched.
                cursor.execute(
                    """
                    UPDATE remote_work_sessions
                    SET check_out_utc = last_seen_utc
                    WHERE is_open = 0
                      AND check_out_utc IS NULL
                      AND last_seen_utc IS NOT NULL
                      AND last_seen_utc >= check_in_utc
                    """
                )
                if cursor.rowcount:
                    logger.info(
                        "Repaired %d closed Remote Work session(s) with a missing clock-out.",
                        cursor.rowcount,
                    )

                # MAX, not assignment: a build that is older than the database
                # (an update that kept an old process around, or a downgrade)
                # must never stamp its own lower version back onto a schema it
                # has just re-migrated, which forced every later launch to
                # re-run the migration and take another full backup.
                conn.execute(
                    "UPDATE schema_version SET version = MAX(version, ?)", (SCHEMA_VERSION,)
                )
                conn.execute("COMMIT")
            except sqlite3.Error:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                raise

        self._execute_with_retry(op)

    def _migrate_projects_to_cache(self, conn: sqlite3.Connection, cursor: sqlite3.Cursor) -> bool:
        """Bring ``projects`` to the v10 Server-keyed cache schema (idempotent).

        Two independent steps, both safe to re-run after an interrupted upgrade:

        1. Add the ``remote_id`` / ``remote_updated_at`` / ``orphaned_at`` columns
           (plain ``ALTER TABLE`` when missing — it never touches a row).
        2. Drop the legacy ``UNIQUE COLLATE NOCASE`` constraint on ``name`` by
           recreating the table. This is the approach SQLite documents for
           schema changes ``ALTER TABLE`` cannot express.

        Nothing is deleted: the copy lists the columns explicitly (so ``id`` is
        preserved and ``AUTOINCREMENT`` never renumbers), and the row count is
        compared **before** the original table is replaced. The whole thing runs
        inside the caller's ``BEGIN IMMEDIATE`` transaction, so a failure leaves
        the previous schema and rows untouched.

        Returns ``True`` when the table had to be recreated.
        """
        cursor.execute("PRAGMA table_info(projects)")
        columns = {row["name"] for row in cursor.fetchall()}
        for column, ddl in (
            ("remote_id", "TEXT"),
            ("remote_updated_at", "TEXT"),
            ("orphaned_at", "INTEGER"),
            # v12: the two Server flags the remote-only Settings list needs.
            # `tracker_allowed` is NULL when the Server did not say (a project
            # cached before v12, or a build that omits the field).
            ("tracker_allowed", "INTEGER"),
            ("remote_eligible", "INTEGER NOT NULL DEFAULT 0"),
        ):
            if column not in columns:
                cursor.execute(f"ALTER TABLE projects ADD COLUMN {column} {ddl}")

        row = cursor.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='projects'"
        ).fetchone()
        table_sql = (row["sql"] if row else "") or ""
        # Only the column-level UNIQUE triggers a recreate: `UNIQUE` may also
        # legitimately appear inside an index name in future revisions.
        if "UNIQUE" not in table_sql.upper():
            self._create_project_indexes(conn)
            return False

        before = int(cursor.execute("SELECT COUNT(*) FROM projects").fetchone()[0])

        conn.execute("DROP TABLE IF EXISTS projects_new")
        conn.execute(
            """
            CREATE TABLE projects_new (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                remote_id TEXT,
                name TEXT NOT NULL,
                archived INTEGER NOT NULL DEFAULT 0,
                created_ts INTEGER,
                color TEXT,
                remote_updated_at TEXT,
                orphaned_at INTEGER,
                tracker_allowed INTEGER,
                remote_eligible INTEGER NOT NULL DEFAULT 0
            );
            """
        )
        conn.execute(
            """
            INSERT INTO projects_new
                (id, remote_id, name, archived, created_ts, color, remote_updated_at, orphaned_at,
                 tracker_allowed, remote_eligible)
            SELECT id, remote_id, name, archived, created_ts, color, remote_updated_at, orphaned_at,
                   tracker_allowed, remote_eligible
            FROM projects;
            """
        )

        after = int(conn.execute("SELECT COUNT(*) FROM projects_new").fetchone()[0])
        if after != before:
            raise RuntimeError(
                f"projects migration row-count mismatch ({before} -> {after}); "
                "aborted before the original table was replaced"
            )

        conn.execute("DROP TABLE projects;")
        conn.execute("ALTER TABLE projects_new RENAME TO projects;")
        self._create_project_indexes(conn)
        return True

    @staticmethod
    def _create_project_indexes(conn: sqlite3.Connection) -> None:
        """Recreate the cache indexes (``remote_id`` is the new natural key)."""
        conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_projects_remote "
            "ON projects (remote_id) WHERE remote_id IS NOT NULL"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_projects_name ON projects (name COLLATE NOCASE)"
        )

    # ---------------------------------------------------------
    # Input Events
    # ---------------------------------------------------------
    def record_input_event(
        self,
        ts: int,
        app_name: str | None = None,
        source: str = "input",
        project_id: int | None = None,
        remote_attendance_id: str | None = None,
        remote_project_id: str | None = None,
        remote_project_name: str | None = None,
        context: str | None = None,
    ) -> bool:
        """Record a single timestamp, active app, source, and project into input_events.

        ``context`` is the label of the foreground surface: the browser page
        title (capped at 80 characters) or a meeting provider, never a URL
        (2026-12-11 decision 75). The Server receives it only when it
        advertises ``activityContextEnabled``.
        """
        def op(conn: sqlite3.Connection) -> bool:
            cursor = conn.cursor()
            # Audit F7: the event row, its raw-event Outbox row and the day's
            # data-version bump are one write. Without an explicit transaction
            # (autocommit connection) a crash between them left an event that
            # was never queued for upload.
            with _atomic(conn):
                cursor.execute(
                    """
                    INSERT INTO input_events (
                        ts, app_name, source, project_id, day, context,
                        remote_attendance_id, remote_project_id, remote_project_name
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(ts) DO UPDATE SET
                        app_name = COALESCE(excluded.app_name, input_events.app_name),
                        context = COALESCE(excluded.context, input_events.context),
                        project_id = COALESCE(excluded.project_id, input_events.project_id),
                        remote_attendance_id = COALESCE(excluded.remote_attendance_id, input_events.remote_attendance_id),
                        remote_project_id = COALESCE(excluded.remote_project_id, input_events.remote_project_id),
                        remote_project_name = COALESCE(excluded.remote_project_name, input_events.remote_project_name),
                        source = CASE WHEN excluded.source = 'confirm' THEN 'confirm' ELSE input_events.source END
                    """,
                    (
                        int(ts),
                        app_name or "Unknown",
                        source,
                        project_id,
                        self._day_from_ts(int(ts)),
                        (context or None),
                        remote_attendance_id,
                        remote_project_id,
                        remote_project_name,
                    ),
                )
                recorded = cursor.rowcount > 0
                self._bump_day_data_version(conn, self._day_from_ts(ts))
                if remote_attendance_id:
                    # Durable raw-event Outbox: the event keeps its exact instant and
                    # is retried with identical bytes until the Server answers.
                    now_utc = datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")
                    payload = json.dumps(
                        {"ts": int(ts), "app": app_name or "Unknown", "source": source},
                        ensure_ascii=False,
                        separators=(",", ":"),
                    )
                    cursor.execute(
                        """
                        INSERT INTO remote_event_outbox (
                            event_ts, attendance_id, payload_json, state,
                            attempt_count, tenant, user_id, created_at_utc, updated_at_utc
                        )
                        VALUES (?, ?, ?, 'pending', 0, ?, ?, ?, ?)
                        ON CONFLICT(event_ts) DO UPDATE SET
                            attendance_id = excluded.attendance_id,
                            payload_json = excluded.payload_json,
                            tenant = excluded.tenant,
                            user_id = excluded.user_id,
                            state = CASE WHEN remote_event_outbox.state = 'uploading'
                                         THEN remote_event_outbox.state ELSE 'pending' END,
                            next_attempt_at_utc = NULL,
                            updated_at_utc = excluded.updated_at_utc
                        """,
                        (
                            int(ts),
                            str(remote_attendance_id),
                            payload,
                            self._outbox_tenant,
                            self._outbox_user_id,
                            now_utc,
                            now_utc,
                        ),
                    )
            return recorded

        return self._execute_with_retry(op)

    def get_input_events_with_remote_details(
        self, start_ts: int, end_ts: int
    ) -> list[tuple[int, str, str, int | None, str | None, str | None, str | None, str]]:
        """Return local and Server Remote Work attribution for activity evidence.

        The trailing element is the local ``context`` label (browser tab /
        meeting provider). It is last on purpose: every existing caller unpacks
        the first seven positions and keeps working unchanged.
        """
        def op(conn: sqlite3.Connection) -> list[tuple[int, str, str, int | None, str | None, str | None, str | None, str]]:
            cursor = conn.cursor()
            cursor.execute(
                """
                SELECT ts, COALESCE(app_name, 'Unknown') AS app,
                       COALESCE(source, 'input') AS src,
                       project_id, remote_attendance_id,
                       remote_project_id, remote_project_name,
                       COALESCE(context, '') AS context
                FROM input_events
                WHERE ts >= ? AND ts < ?
                ORDER BY ts ASC
                """,
                (int(start_ts), int(end_ts)),
            )
            rows = []
            for row in cursor.fetchall():
                pid = row["project_id"]
                rows.append(
                    (
                        int(row["ts"]),
                        str(row["app"]),
                        str(row["src"]),
                        int(pid) if pid is not None else None,
                        str(row["remote_attendance_id"]) if row["remote_attendance_id"] is not None else None,
                        str(row["remote_project_id"]) if row["remote_project_id"] is not None else None,
                        str(row["remote_project_name"]) if row["remote_project_name"] is not None else None,
                        str(row["context"] or ""),
                    )
                )
            return rows

        return self._execute_with_retry(op)

    def record_input_events_batch(
        self,
        events: list[int]
        | list[tuple[int, str]]
        | list[tuple[int, str, str]]
        | list[tuple[int, str, str, int | None]]
        | list[tuple[int, str, str, int | None, str | None]],
    ) -> int:
        """Batch insert timestamps, optional app names, sources, and project ids.

        A 5-tuple may carry the Server project id as its last element, so a
        batched capture keeps the canonical attribution just like the
        single-event path.
        """
        if not events:
            return 0

        formatted: list[tuple[int, str, str, int | None, str | None]] = []
        for item in events:
            if isinstance(item, tuple):
                project_id = None
                remote_project_id = None
                if len(item) >= 4 and item[3] is not None:
                    try:
                        project_id = int(item[3])
                    except (TypeError, ValueError):
                        project_id = None
                if len(item) >= 5 and item[4] is not None:
                    remote_project_id = str(item[4]).strip() or None
                if len(item) == 2:
                    formatted.append((int(item[0]), str(item[1]), "input", None, None))
                elif len(item) >= 3:
                    formatted.append(
                        (int(item[0]), str(item[1]), str(item[2]), project_id, remote_project_id)
                    )
                else:
                    formatted.append((int(item[0]), "Unknown", "input", None, None))
            else:
                formatted.append((int(item), "Unknown", "input", None, None))

        # PERF-06: precompute the local day once per row for the indexed column.
        formatted = [(*item, self._day_from_ts(item[0])) for item in formatted]

        def op(conn: sqlite3.Connection) -> int:
            cursor = conn.cursor()
            cursor.executemany(
                """
                INSERT INTO input_events (ts, app_name, source, project_id, remote_project_id, day)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(ts) DO UPDATE SET
                    app_name = COALESCE(excluded.app_name, input_events.app_name),
                    project_id = COALESCE(excluded.project_id, input_events.project_id),
                    remote_project_id = COALESCE(excluded.remote_project_id, input_events.remote_project_id),
                    source = CASE WHEN excluded.source = 'confirm' THEN 'confirm' ELSE input_events.source END
                """,
                formatted,
            )
            for _day in {self._day_from_ts(e[0]) for e in formatted}:
                self._bump_day_data_version(conn, _day)
            return cursor.rowcount

        return self._execute_with_retry(op)

    def get_input_events_between(self, start_ts: int, end_ts: int) -> list[int]:
        """Return sorted timestamps in the half-open range [start_ts, end_ts)."""
        def op(conn: sqlite3.Connection) -> list[int]:
            cursor = conn.cursor()
            cursor.execute(
                "SELECT ts FROM input_events WHERE ts >= ? AND ts < ? ORDER BY ts ASC",
                (int(start_ts), int(end_ts)),
            )
            return [row["ts"] for row in cursor.fetchall()]

        return self._execute_with_retry(op)

    def get_input_events_with_apps(self, start_ts: int, end_ts: int) -> list[tuple[int, str]]:
        """Return sorted list of (timestamp, app_name) tuples between start_ts and end_ts."""
        def op(conn: sqlite3.Connection) -> list[tuple[int, str]]:
            cursor = conn.cursor()
            cursor.execute(
                """
                SELECT ts, COALESCE(app_name, 'Unknown') AS app
                FROM input_events
                WHERE ts >= ? AND ts < ?
                ORDER BY ts ASC
                """,
                (int(start_ts), int(end_ts)),
            )
            return [(int(row["ts"]), str(row["app"])) for row in cursor.fetchall()]

        return self._execute_with_retry(op)

    def get_input_events_with_sources(self, start_ts: int, end_ts: int) -> list[tuple[int, str, str]]:
        """Return sorted list of (timestamp, app_name, source) tuples between start_ts and end_ts."""
        def op(conn: sqlite3.Connection) -> list[tuple[int, str, str]]:
            cursor = conn.cursor()
            cursor.execute(
                """
                SELECT ts, COALESCE(app_name, 'Unknown') AS app, COALESCE(source, 'input') AS src
                FROM input_events
                WHERE ts >= ? AND ts < ?
                ORDER BY ts ASC
                """,
                (int(start_ts), int(end_ts)),
            )
            return [(int(row["ts"]), str(row["app"]), str(row["src"])) for row in cursor.fetchall()]

        return self._execute_with_retry(op)

    def get_input_events_with_details(
        self, start_ts: int, end_ts: int
    ) -> list[tuple[int, str, str, int | None, str | None]]:
        """Return ``(timestamp, app, source, project_id, remote_project_id)`` tuples.

        ``project_id`` is the legacy local id (``projects.id``); the fifth
        element is the Server project id the event was recorded under. The
        reports prefer the Server id and only fall back to the local one for
        events written before Remote Work attribution existed.
        """
        def op(conn: sqlite3.Connection) -> list[tuple[int, str, str, int | None, str | None]]:
            cursor = conn.cursor()
            cursor.execute(
                """
                SELECT ts, COALESCE(app_name, 'Unknown') AS app,
                       COALESCE(source, 'input') AS src,
                       project_id, remote_project_id
                FROM input_events
                WHERE ts >= ? AND ts < ?
                ORDER BY ts ASC
                """,
                (int(start_ts), int(end_ts)),
            )
            rows = []
            for row in cursor.fetchall():
                pid = row["project_id"]
                rid = row["remote_project_id"]
                rows.append(
                    (
                        int(row["ts"]),
                        str(row["app"]),
                        str(row["src"]),
                        int(pid) if pid is not None else None,
                        str(rid) if rid is not None and str(rid).strip() else None,
                    )
                )
            return rows

        return self._execute_with_retry(op)

    def get_input_events_with_context(
        self, start_ts: int, end_ts: int
    ) -> list[tuple[int, str, str, int | None, str | None, str]]:
        """Like :meth:`get_input_events_with_details` plus the local ``context``.

        The extra sixth element is the browser-tab / meeting label. It is a
        separate method so the documented five-element contract of
        ``get_input_events_with_details`` stays intact for every existing caller.
        """
        def op(conn: sqlite3.Connection) -> list[tuple[int, str, str, int | None, str | None, str]]:
            cursor = conn.cursor()
            cursor.execute(
                """
                SELECT ts, COALESCE(app_name, 'Unknown') AS app,
                       COALESCE(source, 'input') AS src,
                       project_id, remote_project_id, context
                FROM input_events
                WHERE ts >= ? AND ts < ?
                ORDER BY ts ASC
                """,
                (int(start_ts), int(end_ts)),
            )
            rows = []
            for row in cursor.fetchall():
                pid = row["project_id"]
                rid = row["remote_project_id"]
                rows.append(
                    (
                        int(row["ts"]),
                        str(row["app"]),
                        str(row["src"]),
                        int(pid) if pid is not None else None,
                        str(rid) if rid is not None and str(rid).strip() else None,
                        str(row["context"] or ""),
                    )
                )
            return rows

        return self._execute_with_retry(op)

    def get_context_counts_by_day(
        self, start_day: str, end_day: str
    ) -> dict[str, dict[str, dict[str, int]]]:
        """Return ``{day: {app: {context: sample_count}}}`` for local events.

        Display-only helper for the dashboard's tab labels: it lets the page
        name the browser tabs captured locally on days whose Server payload
        predates ``activityContextEnabled`` (or simply omitted the context).
        """
        def op(conn: sqlite3.Connection) -> dict[str, dict[str, dict[str, int]]]:
            cursor = conn.cursor()
            cursor.execute(
                """
                SELECT day, COALESCE(app_name, 'Unknown') AS app,
                       context, COUNT(*) AS n
                FROM input_events
                WHERE day >= ? AND day <= ?
                  AND context IS NOT NULL AND TRIM(context) != ''
                GROUP BY day, COALESCE(app_name, 'Unknown'), context
                """,
                (str(start_day), str(end_day)),
            )
            result: dict[str, dict[str, dict[str, int]]] = {}
            for row in cursor.fetchall():
                day = str(row["day"] or "")
                app = str(row["app"] or "").strip()
                context = str(row["context"] or "").strip()
                if not day or not app or not context:
                    continue
                result.setdefault(day, {}).setdefault(app, {})[context] = int(row["n"] or 0)
            return result

        return self._execute_with_retry(op)

    # ---------------------------------------------------------
    # Remote Work Session Snapshots
    # ---------------------------------------------------------
    def save_remote_work_session(
        self,
        *,
        attendance_id: str,
        project_id: str | None,
        project_name: str | None,
        check_in_utc: str | None,
        is_open: bool,
        tracker_allowed: bool,
        source: str,
        check_out_utc: str | None = None,
    ) -> None:
        """Persist the latest server-authoritative Remote Work snapshot."""
        now_utc = datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")

        def op(conn: sqlite3.Connection) -> None:
            cursor = conn.cursor()
            cursor.execute("SELECT first_seen_utc FROM remote_work_sessions WHERE attendance_id = ?", (attendance_id,))
            existing = cursor.fetchone()
            first_seen = str(existing["first_seen_utc"]) if existing and existing["first_seen_utc"] else now_utc
            cursor.execute(
                """
                INSERT INTO remote_work_sessions (
                    attendance_id, project_id, project_name, check_in_utc, check_out_utc,
                    is_open, tracker_allowed, first_seen_utc, last_seen_utc, source, reconciled_utc
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(attendance_id) DO UPDATE SET
                    project_id = excluded.project_id,
                    project_name = excluded.project_name,
                    check_in_utc = excluded.check_in_utc,
                    check_out_utc = COALESCE(excluded.check_out_utc, remote_work_sessions.check_out_utc),
                    is_open = excluded.is_open,
                    tracker_allowed = excluded.tracker_allowed,
                    last_seen_utc = excluded.last_seen_utc,
                    source = excluded.source,
                    reconciled_utc = excluded.reconciled_utc
                """,
                (
                    attendance_id,
                    project_id,
                    project_name,
                    check_in_utc,
                    check_out_utc,
                    1 if is_open else 0,
                    1 if tracker_allowed else 0,
                    first_seen,
                    now_utc,
                    source,
                    now_utc,
                ),
            )

        self._execute_with_retry(op)
        self._remote_session_spans_cache = None

    def clear_active_remote_work_sessions(
        self, *, source: str, check_out_utc: str | None = None
    ) -> None:
        """Mark server snapshots as closed; keep historical snapshots for audit/reconciliation.

        ``check_out_utc`` is the Server's own close time when it reported one and
        falls back to now, which is when this client learned the session ended.
        A closed session with no end is skipped by
        :meth:`get_remote_work_session_windows`, so leaving it NULL erased the
        session from the day's worked total on every clock-out.
        """
        now_utc = datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")
        closed_at = str(check_out_utc or now_utc)

        def op(conn: sqlite3.Connection) -> None:
            cursor = conn.cursor()
            cursor.execute(
                """
                UPDATE remote_work_sessions
                SET is_open = 0,
                    check_out_utc = COALESCE(check_out_utc, ?),
                    last_seen_utc = ?,
                    source = ?,
                    reconciled_utc = ?
                WHERE is_open = 1
                """,
                (closed_at, now_utc, source, now_utc),
            )

        self._execute_with_retry(op)
        self._remote_session_spans_cache = None

    def set_remote_work_session_checkout(
        self, attendance_id: str, check_out_utc: str | None
    ) -> bool:
        """Record the Server's own close time for one session (idempotent).

        Returns ``True`` when a row was updated. An existing value always wins:
        the Server's ``clock_out_utc`` is authoritative, and a later
        "clear the open sessions" pass must not overwrite it with "now".
        """
        text = str(check_out_utc or "").strip()
        if not text:
            return False
        now_utc = datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")

        def op(conn: sqlite3.Connection) -> bool:
            cursor = conn.cursor()
            cursor.execute(
                """
                UPDATE remote_work_sessions
                SET check_out_utc = COALESCE(check_out_utc, ?),
                    reconciled_utc = ?
                WHERE attendance_id = ?
                """,
                (text, now_utc, str(attendance_id)),
            )
            return cursor.rowcount > 0

        updated = self._execute_with_retry(op)
        self._remote_session_spans_cache = None
        return bool(updated)

    def get_remote_work_session_tracker_allowed(self, attendance_id: str) -> bool | None:
        """Return the persisted trackerAllowed snapshot, or None if unknown."""
        def op(conn: sqlite3.Connection) -> bool | None:
            row = conn.execute(
                """
                SELECT tracker_allowed
                FROM remote_work_sessions
                WHERE attendance_id = ?
                """,
                (str(attendance_id),),
            ).fetchone()
            if row is None:
                return None
            return bool(int(row["tracker_allowed"]))

        return self._execute_with_retry(op)

    def get_active_remote_work_session(self) -> dict[str, Any] | None:
        def op(conn: sqlite3.Connection) -> dict[str, Any] | None:
            row = conn.execute(
                """
                SELECT attendance_id, project_id, project_name, check_in_utc, check_out_utc,
                       is_open, tracker_allowed, first_seen_utc, last_seen_utc, source, reconciled_utc
                FROM remote_work_sessions
                WHERE is_open = 1
                ORDER BY check_in_utc DESC
                LIMIT 1
                """
            ).fetchone()
            return dict(row) if row is not None else None

        return self._execute_with_retry(op)

    def get_remote_work_session_windows(self, start_ts: int, end_ts: int) -> list[tuple[int, int]]:
        """Attendance session windows (clock-in → clock-out/now) overlapping a range.

        The TTS Server only counts activity inside an attendance session, so the
        client needs the same span to report the same worked total. An open
        session is bounded by "now"; a closed session without a usable
        ``check_out_utc`` is skipped rather than guessed. Callers treat an empty
        result as "unknown" and keep the day-boundary behaviour.

        The parsed snapshots are cached per connection lifetime: this is called
        on every metrics refresh (and once per day in reports), while the table
        only changes when the Server reports a new session. Open sessions are
        still bounded by the current time on every call, so a live total keeps
        growing.
        """
        now_ts = int(datetime.now(timezone.utc).timestamp())
        windows: list[tuple[int, int]] = []
        for start, end, is_open in self._remote_work_session_spans():
            resolved_end = end if end is not None else (now_ts if is_open else None)
            if resolved_end is None or resolved_end <= start:
                continue
            if start < end_ts and resolved_end > start_ts:
                windows.append((max(start, start_ts), min(resolved_end, end_ts)))
        return windows

    def _remote_work_session_spans(self) -> list[tuple[int, int | None, bool]]:
        """Cached ``(check_in_ts, check_out_ts|None, is_open)`` snapshots."""
        cached = self._remote_session_spans_cache
        if cached is not None:
            return cached

        def parse_utc(value: Any) -> int | None:
            text = str(value or "").strip()
            if not text:
                return None
            if text.endswith(("Z", "z")):
                text = text[:-1] + "+00:00"
            try:
                parsed = datetime.fromisoformat(text)
            except ValueError:
                return None
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            return int(parsed.timestamp())

        def op(conn: sqlite3.Connection) -> list[tuple[int, int | None, bool]]:
            rows = conn.execute(
                """
                SELECT check_in_utc, check_out_utc, is_open
                FROM remote_work_sessions
                WHERE check_in_utc IS NOT NULL
                ORDER BY check_in_utc
                """
            ).fetchall()
            spans: list[tuple[int, int | None, bool]] = []
            for row in rows:
                start = parse_utc(row["check_in_utc"])
                if start is None:
                    continue
                spans.append((start, parse_utc(row["check_out_utc"]), bool(int(row["is_open"]))))
            return spans

        spans = self._execute_with_retry(op)
        self._remote_session_spans_cache = spans
        return spans

    def save_remote_activity_segment(
        self,
        *,
        attendance_id: str,
        project_id: str | None,
        project_name: str | None,
        application: str | None,
        start_utc: str,
        end_utc: str,
        original_start_epoch: int,
        original_end_epoch: int,
        segment_id: str | None = None,
        payload_hash: str | None = None,
    ) -> str:
        """Persist an immutable local Remote Work Segment candidate."""
        stable_id = segment_id or str(uuid.uuid4())
        now_utc = datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")

        def op(conn: sqlite3.Connection) -> str:
            conn.execute(
                """
                INSERT INTO remote_activity_segments (
                    segment_id, attendance_id, project_id, project_name, application,
                    start_utc, end_utc, original_start_epoch, original_end_epoch,
                    payload_hash, created_at_utc, updated_at_utc
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(segment_id) DO NOTHING
                """,
                (
                    stable_id,
                    attendance_id,
                    project_id,
                    project_name,
                    application,
                    start_utc,
                    end_utc,
                    int(original_start_epoch),
                    int(original_end_epoch),
                    payload_hash,
                    now_utc,
                    now_utc,
                ),
            )
            return stable_id

        return self._execute_with_retry(op)

    def persist_remote_segment(
        self,
        *,
        segment_id: str,
        attendance_id: str,
        project_id: str | None,
        project_name: str | None,
        application: str | None,
        start_utc: str,
        end_utc: str,
        original_start_epoch: int,
        original_end_epoch: int,
        payload: dict[str, Any],
        context: str | None = None,
    ) -> str:
        """Store a Segment and queue it in one transaction (no crash window)."""
        now_utc = datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")
        outbox_id = str(uuid.uuid4())
        payload_json = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))

        def op(conn: sqlite3.Connection) -> str:
            with _atomic(conn):
                conn.execute(
                    """
                    INSERT INTO remote_activity_segments (
                        segment_id, attendance_id, project_id, project_name, application,
                        context, start_utc, end_utc, original_start_epoch, original_end_epoch,
                        payload_hash, created_at_utc, updated_at_utc
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, ?)
                    ON CONFLICT(segment_id) DO NOTHING
                    """,
                    (
                        str(segment_id),
                        str(attendance_id),
                        project_id,
                        project_name,
                        application,
                        context or None,
                        start_utc,
                        end_utc,
                        int(original_start_epoch),
                        int(original_end_epoch),
                        now_utc,
                        now_utc,
                    ),
                )
                conn.execute(
                    """
                    INSERT INTO remote_segment_outbox (
                        outbox_id, segment_id, batch_id, payload_json, state,
                        attempt_count, tenant, user_id, created_at_utc, updated_at_utc
                    )
                    VALUES (?, ?, NULL, ?, 'pending', 0, ?, ?, ?, ?)
                    ON CONFLICT(segment_id) DO NOTHING
                    """,
                    (
                        outbox_id,
                        str(segment_id),
                        payload_json,
                        self._outbox_tenant,
                        self._outbox_user_id,
                        now_utc,
                        now_utc,
                    ),
                )
            return str(segment_id)

        return self._execute_with_retry(op)

    def queue_remote_activity_segment(
        self,
        *,
        segment_id: str,
        payload: dict[str, Any],
    ) -> str:
        """Create or preserve one durable Outbox row for a Segment."""
        outbox_id = str(uuid.uuid4())
        now_utc = datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")

        def op(conn: sqlite3.Connection) -> str:
            existing = conn.execute(
                "SELECT outbox_id FROM remote_segment_outbox WHERE segment_id = ?",
                (segment_id,),
            ).fetchone()
            if existing:
                return str(existing["outbox_id"])
            conn.execute(
                """
                INSERT INTO remote_segment_outbox (
                    outbox_id, segment_id, batch_id, payload_json, state,
                    attempt_count, tenant, user_id, created_at_utc, updated_at_utc
                )
                VALUES (?, ?, NULL, ?, 'pending', 0, ?, ?, ?, ?)
                """,
                (
                    outbox_id,
                    segment_id,
                    json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
                    self._outbox_tenant,
                    self._outbox_user_id,
                    now_utc,
                    now_utc,
                ),
            )
            return outbox_id

        return self._execute_with_retry(op)

    def get_pending_remote_segment_outbox(self, limit: int = 500) -> list[dict[str, Any]]:
        def op(conn: sqlite3.Connection) -> list[dict[str, Any]]:
            rows = conn.execute(
                """
                SELECT o.*, s.attendance_id, s.project_id, s.project_name,
                       s.application, s.start_utc, s.end_utc
                FROM remote_segment_outbox o
                JOIN remote_activity_segments s ON s.segment_id = o.segment_id
                WHERE o.state IN ('pending', 'failed')
                ORDER BY o.created_at_utc ASC
                LIMIT ?
                """,
                (int(limit),),
            ).fetchall()
            return [dict(row) for row in rows]

        return self._execute_with_retry(op)

    def update_remote_segment_outbox_state(
        self,
        *,
        segment_id: str,
        state: str,
        error_code: str | None = None,
        error_message: str | None = None,
        server_ack_status: str | None = None,
        batch_id: str | None = None,
        retry_after_utc: str | None = None,
    ) -> None:
        allowed = {
            "pending",
            "uploading",
            "synced",
            "failed",
            "terminal_outside",
            "terminal_refused",
            "conflict",
        }
        if state not in allowed:
            raise ValueError(f"Invalid Remote Work Outbox state: {state}")
        now_utc = datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")

        def op(conn: sqlite3.Connection) -> None:
            conn.execute(
                """
                UPDATE remote_segment_outbox
                SET state = ?,
                    attempt_count = CASE WHEN ? = 'failed' THEN attempt_count + 1 ELSE attempt_count END,
                    next_attempt_at_utc = COALESCE(
                        ?,
                        CASE WHEN ? = 'failed' THEN next_attempt_at_utc ELSE NULL END
                    ),
                    last_attempt_at_utc = ?,
                    last_error_code = ?,
                    last_error_message = ?,
                    server_ack_status = COALESCE(?, server_ack_status),
                    server_ack_at_utc = CASE WHEN ? IN ('synced', 'terminal_outside', 'terminal_refused', 'conflict')
                                             THEN ? ELSE server_ack_at_utc END,
                    batch_id = COALESCE(?, batch_id),
                    updated_at_utc = ?
                WHERE segment_id = ?
                """,
                (
                    state,
                    state,
                    retry_after_utc,
                    state,
                    now_utc,
                    error_code,
                    error_message,
                    server_ack_status,
                    state,
                    now_utc,
                    batch_id,
                    now_utc,
                    segment_id,
                ),
            )

        self._execute_with_retry(op)

    def get_due_remote_segment_outbox(
        self, limit: int = 200, now_utc: str | None = None, *, ignore_backoff: bool = False
    ) -> list[dict[str, Any]]:
        """Return pending/failed Segments whose retry time has arrived."""
        due_at = now_utc or datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")

        def op(conn: sqlite3.Connection) -> list[dict[str, Any]]:
            scope_sql, scope_params = self._outbox_scope_clause("o")
            if ignore_backoff:
                rows = conn.execute(
                    f"""
                    SELECT o.*, s.attendance_id, s.project_id, s.project_name,
                           s.application, s.start_utc, s.end_utc,
                           s.original_start_epoch, s.original_end_epoch
                    FROM remote_segment_outbox o
                    JOIN remote_activity_segments s ON s.segment_id = o.segment_id
                    WHERE o.state IN ('pending', 'failed'){scope_sql}
                    ORDER BY o.created_at_utc ASC
                    LIMIT ?
                    """,
                    (*scope_params, int(limit)),
                ).fetchall()
            else:
                rows = conn.execute(
                    f"""
                    SELECT o.*, s.attendance_id, s.project_id, s.project_name,
                           s.application, s.start_utc, s.end_utc,
                           s.original_start_epoch, s.original_end_epoch
                    FROM remote_segment_outbox o
                    JOIN remote_activity_segments s ON s.segment_id = o.segment_id
                    WHERE o.state IN ('pending', 'failed'){scope_sql}
                      AND (o.next_attempt_at_utc IS NULL OR o.next_attempt_at_utc <= ?)
                    ORDER BY o.created_at_utc ASC
                    LIMIT ?
                    """,
                    (*scope_params, due_at, int(limit)),
                ).fetchall()
            return [dict(row) for row in rows]

        return self._execute_with_retry(op)

    def get_remote_segment(self, segment_id: str) -> dict[str, Any] | None:
        def op(conn: sqlite3.Connection) -> dict[str, Any] | None:
            row = conn.execute(
                """
                SELECT segment_id, attendance_id, project_id, project_name, application,
                       context, start_utc, end_utc, original_start_epoch, original_end_epoch
                FROM remote_activity_segments WHERE segment_id = ?
                """,
                (str(segment_id),),
            ).fetchone()
            return dict(row) if row is not None else None

        return self._execute_with_retry(op)

    def delete_remote_segment(self, segment_id: str) -> None:
        """Remove a Segment and its Outbox row after a final Server answer."""
        def op(conn: sqlite3.Connection) -> None:
            conn.execute("DELETE FROM remote_segment_outbox WHERE segment_id = ?", (str(segment_id),))
            conn.execute("DELETE FROM remote_activity_segments WHERE segment_id = ?", (str(segment_id),))

        self._execute_with_retry(op)

    def get_due_remote_event_outbox(
        self, limit: int = 2000, now_utc: str | None = None, *, ignore_backoff: bool = False
    ) -> list[dict[str, Any]]:
        due_at = now_utc or datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")

        def op(conn: sqlite3.Connection) -> list[dict[str, Any]]:
            scope_sql, scope_params = self._outbox_scope_clause()
            if ignore_backoff:
                rows = conn.execute(
                    f"""
                    SELECT event_ts, attendance_id, batch_id, payload_json, state, attempt_count
                    FROM remote_event_outbox
                    WHERE state IN ('pending', 'failed'){scope_sql}
                    ORDER BY event_ts ASC
                    LIMIT ?
                    """,
                    (*scope_params, int(limit)),
                ).fetchall()
            else:
                rows = conn.execute(
                    f"""
                    SELECT event_ts, attendance_id, batch_id, payload_json, state, attempt_count
                    FROM remote_event_outbox
                    WHERE state IN ('pending', 'failed'){scope_sql}
                      AND (next_attempt_at_utc IS NULL OR next_attempt_at_utc <= ?)
                    ORDER BY event_ts ASC
                    LIMIT ?
                    """,
                    (*scope_params, due_at, int(limit)),
                ).fetchall()
            return [dict(row) for row in rows]

        return self._execute_with_retry(op)

    def has_failed_remote_outbox(self) -> bool:
        """Return True if any Segment, Event or client-session outbox item is currently in failed state."""
        def op(conn: sqlite3.Connection) -> bool:
            seg = conn.execute(
                "SELECT 1 FROM remote_segment_outbox WHERE state = 'failed' LIMIT 1"
            ).fetchone()
            if seg is not None:
                return True
            evt = conn.execute(
                "SELECT 1 FROM remote_event_outbox WHERE state = 'failed' LIMIT 1"
            ).fetchone()
            if evt is not None:
                return True
            sess = conn.execute(
                "SELECT 1 FROM remote_client_session_outbox WHERE state = 'failed' LIMIT 1"
            ).fetchone()
            return sess is not None

        return self._execute_with_retry(op)

    def get_outbox_status(self) -> dict[str, Any]:
        """Summarise the Remote Work upload queue for the UI (A3).

        Returns ``waiting`` (pending + uploading + failed across the three
        Outbox tables), ``failed`` (the failed subset), ``conflict`` (Segment
        rows kept for support), ``oldest_created_utc`` (the oldest item still
        waiting) and ``last_error_code`` (the most recent failure code).
        Scoped to the signed-in account like every other Outbox read.
        """
        def op(conn: sqlite3.Connection) -> dict[str, Any]:
            waiting = 0
            failed = 0
            oldest: str | None = None
            last_code: str | None = None
            last_error_at: str | None = None
            for table in (
                "remote_segment_outbox",
                "remote_event_outbox",
                "remote_client_session_outbox",
            ):
                scope_sql, scope_params = self._outbox_scope_clause()
                row = conn.execute(
                    f"""
                    SELECT
                        COALESCE(SUM(CASE WHEN state IN ('pending', 'uploading', 'failed') THEN 1 ELSE 0 END), 0) AS waiting,
                        COALESCE(SUM(CASE WHEN state = 'failed' THEN 1 ELSE 0 END), 0) AS failed,
                        MIN(CASE WHEN state IN ('pending', 'uploading', 'failed') THEN created_at_utc END) AS oldest
                    FROM {table}
                    WHERE 1=1{scope_sql}
                    """,
                    scope_params,
                ).fetchone()
                waiting += int(row["waiting"] or 0)
                failed += int(row["failed"] or 0)
                row_oldest = row["oldest"]
                if row_oldest and (oldest is None or str(row_oldest) < oldest):
                    oldest = str(row_oldest)
                err = conn.execute(
                    f"""
                    SELECT last_error_code, updated_at_utc FROM {table}
                    WHERE state = 'failed' AND last_error_code IS NOT NULL{scope_sql}
                    ORDER BY updated_at_utc DESC LIMIT 1
                    """,
                    scope_params,
                ).fetchone()
                if err is not None:
                    code = str(err["last_error_code"] or "").strip()
                    when = str(err["updated_at_utc"] or "")
                    if code and (last_error_at is None or when > last_error_at):
                        last_error_at = when
                        last_code = code
            scope_sql, scope_params = self._outbox_scope_clause()
            conflict_row = conn.execute(
                f"SELECT COUNT(*) AS c FROM remote_segment_outbox WHERE state = 'conflict'{scope_sql}",
                scope_params,
            ).fetchone()
            return {
                "waiting": waiting,
                "failed": failed,
                "conflict": int(conflict_row["c"] or 0),
                "oldest_created_utc": oldest,
                "last_error_code": last_code,
            }

        return self._execute_with_retry(op)

    def update_remote_event_outbox_state(
        self,
        *,
        event_ts: int,
        state: str,
        error_code: str | None = None,
        retry_after_utc: str | None = None,
        server_ack_status: str | None = None,
        batch_id: str | None = None,
    ) -> None:
        allowed = {
            "pending",
            "uploading",
            "synced",
            "failed",
            "terminal_outside",
            "terminal_refused",
        }
        if state not in allowed:
            raise ValueError(f"Invalid Remote Work event Outbox state: {state}")
        now_utc = datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")

        def op(conn: sqlite3.Connection) -> None:
            conn.execute(
                """
                UPDATE remote_event_outbox
                SET state = ?,
                    attempt_count = CASE WHEN ? IN ('uploading', 'failed')
                                         THEN attempt_count + 1 ELSE attempt_count END,
                    next_attempt_at_utc = COALESCE(
                        ?,
                        CASE WHEN ? = 'failed' THEN next_attempt_at_utc ELSE NULL END
                    ),
                    last_attempt_at_utc = ?,
                    last_error_code = ?,
                    server_ack_status = COALESCE(?, server_ack_status),
                    batch_id = COALESCE(?, batch_id),
                    updated_at_utc = ?
                WHERE event_ts = ?
                """,
                (
                    state,
                    state,
                    retry_after_utc,
                    state,
                    now_utc,
                    error_code,
                    server_ack_status,
                    batch_id,
                    now_utc,
                    int(event_ts),
                ),
            )

        self._execute_with_retry(op)

    def delete_remote_event_outbox(self, event_ts: int) -> None:
        def op(conn: sqlite3.Connection) -> None:
            conn.execute("DELETE FROM remote_event_outbox WHERE event_ts = ?", (int(event_ts),))

        self._execute_with_retry(op)

    # ------------------------------------------------------------------
    # Client-session Outbox (INT-002): closed meetings -> POST client-sessions
    # ------------------------------------------------------------------

    @staticmethod
    def _client_session_wire_payload(
        row: sqlite3.Row | dict[str, Any],
        client_session_id: str,
    ) -> dict[str, Any]:
        """Build the Server item for one closed session (protocol: SendSessions).

        ``clientSessionId`` is the key the Server stores the item under, scoped
        to the user: a resend of the same id is "unchanged", or overwrites when
        the payload changed. It is therefore ``<installation>:<rowId>`` and
        never the bare row id — two PCs, or a reinstall, both start at row 1 and
        used to overwrite each other's breaks (INT-020). The caller passes the
        stored id for a row that was already reported, so a resend keeps the
        key it was created with.

        ``startTs``/``endTs`` are Unix seconds and ``source`` is the stored
        auto/tray/manual value.

        Project ids are additive. ``remoteProjectId`` is the project of the
        remote session that covered the call when it started. On ``meeting``
        rows ``meetingProjectId`` is the project picked in the call-start
        prompt; the Server uses it instead of the covering remote session's
        project. "Unlisted project" stores null, so the field is omitted and
        the Server falls back to the remote session's project as before.
        Other session types carry no project field.
        """
        end_ts = row["end_ts"]
        note = str(row["note"] or "").strip()
        reason = str(row["reason"] or "").strip()
        payload: dict[str, Any] = {
            "clientSessionId": client_session_id,
            "type": str(row["session_type"]),
            "source": str(row["source"]),
            "startTs": int(row["start_ts"]),
            "endTs": int(end_ts) if end_ts is not None else None,
            "note": note or None,
            "reason": reason or None,
            "isPause": bool(row["is_pause"]),
        }
        remote_pid = row["remote_project_id"] if "remote_project_id" in row.keys() else None
        if remote_pid is not None:
            payload["remoteProjectId"] = int(remote_pid)
        if str(row["session_type"]) == "meeting":
            meeting_pid = row["meeting_project_id"] if "meeting_project_id" in row.keys() else None
            if meeting_pid is not None:
                payload["meetingProjectId"] = int(meeting_pid)
        return payload

    @staticmethod
    def _client_session_prefix(conn: sqlite3.Connection) -> str:
        """The per-installation prefix of a ``clientSessionId``.

        Stored in ``settings`` so it is stable for the life of this database —
        including across restarts — and unique per installation, which is what
        makes ``<prefix>:<rowId>`` collision-free between two PCs and between a
        reinstall and the copy it replaced. A GUID hex string (32 chars) plus
        the row id stays well inside the Server's 64-character limit.
        """
        row = conn.execute(
            "SELECT value FROM settings WHERE key = 'client_session_id_prefix'"
        ).fetchone()
        if row is not None and str(row["value"] or "").strip():
            return str(row["value"]).strip()
        prefix = uuid.uuid4().hex
        conn.execute(
            "INSERT INTO settings (key, value) VALUES ('client_session_id_prefix', ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (prefix,),
        )
        return prefix

    #: Session types the Server builds a dashboard figure from. It used to be
    #: ``break`` alone, which is why the dashboard reported 0 meetings and no
    #: meeting was ever linked to a phone meeting log (INT-019). ``break`` is
    #: deliberately absent now: the product reports active work only, so a
    #: break/pause session stays local and is never uploaded.
    _UPLOADED_CLIENT_SESSION_TYPES = ("meeting",)

    #: Types this build keeps to itself. They are not queued, and anything an
    #: older build already queued is dropped before the drain (see
    #: :meth:`sync_client_session_outbox`), so a break or a legacy row cannot
    #: leak out after the change just because it was sitting in the Outbox.
    _LOCAL_ONLY_CLIENT_SESSION_TYPES = ("break", "overtime")

    def sync_client_session_outbox(self, limit: int = 500) -> int:
        """Queue closed sessions that the Server has not accepted yet.

        A session is enqueued once its ``end_ts`` is set: sessions with no
        Outbox row become ``pending``, and terminal rows
        ('synced'/'terminal_refused') are re-queued only when the stored payload
        no longer matches the session (an edited note/reason/end must be
        re-reported; the Server overwrites on resend). Rows whose session no
        longer exists are dropped, and so are rows for a local-only type
        (``break``), which this build never reports. Returns the number of rows
        queued or
        re-queued.

        The unsent scan and the changed-row scan are **two queries** on purpose:
        one shared ``LIMIT`` over both used to stop queueing after 500 already
        synced rows, because they are the oldest (INT-032).
        """
        now_utc = datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")
        type_placeholders = ",".join("?" for _ in self._UPLOADED_CLIENT_SESSION_TYPES)
        type_params = tuple(self._UPLOADED_CLIENT_SESSION_TYPES)

        def op(conn: sqlite3.Connection) -> int:
            cursor = conn.cursor()
            cursor.execute(
                """
                DELETE FROM remote_client_session_outbox
                WHERE local_session_id NOT IN (SELECT id FROM sessions)
                """
            )
            orphaned = max(0, cursor.rowcount)
            if orphaned:
                logger.info("Dropped %d client-session Outbox rows with no session.", orphaned)

            # 2. Rows an older build queued for a type this build keeps local
            #    (break). They are deleted rather than left pending: a pending
            #    row would be drained by the very next cycle and would report a
            #    break the product no longer sends.
            local_only_placeholders = ",".join("?" for _ in self._LOCAL_ONLY_CLIENT_SESSION_TYPES)
            cursor.execute(
                f"""
                DELETE FROM remote_client_session_outbox
                WHERE local_session_id IN (
                    SELECT id FROM sessions WHERE session_type IN ({local_only_placeholders})
                )
                """,
                tuple(self._LOCAL_ONLY_CLIENT_SESSION_TYPES),
            )
            dropped_local_only = max(0, cursor.rowcount)
            if dropped_local_only:
                logger.info(
                    "Dropped %d queued local-only (break) client session(s).",
                    dropped_local_only,
                )

            prefix = self._client_session_prefix(conn)

            # 1. Never reported: no Outbox row yet.
            unsent = cursor.execute(
                f"""
                SELECT s.id, s.start_ts, s.end_ts, s.session_type, s.source,
                       s.note, s.reason, s.is_pause,
                       s.meeting_project_id, s.remote_project_id
                FROM sessions s
                WHERE s.session_type IN ({type_placeholders})
                  AND s.end_ts IS NOT NULL
                  AND NOT EXISTS (
                      SELECT 1 FROM remote_client_session_outbox o
                      WHERE o.local_session_id = s.id
                  )
                ORDER BY s.start_ts ASC
                LIMIT ?
                """,
                (*type_params, int(limit)),
            ).fetchall()
            # 2. Already reported: only re-queue when the session itself changed.
            reported = cursor.execute(
                f"""
                SELECT s.id, s.start_ts, s.end_ts, s.session_type, s.source,
                       s.note, s.reason, s.is_pause,
                       s.meeting_project_id, s.remote_project_id,
                       o.outbox_id, o.client_session_id, o.payload_json
                FROM sessions s
                JOIN remote_client_session_outbox o ON o.local_session_id = s.id
                WHERE s.session_type IN ({type_placeholders})
                  AND s.end_ts IS NOT NULL
                  AND o.state IN ('synced', 'terminal_refused')
                ORDER BY s.start_ts ASC
                LIMIT ?
                """,
                (*type_params, int(limit)),
            ).fetchall()

            changed = 0
            for row in unsent:
                client_session_id = f"{prefix}:{int(row['id'])}"
                payload = json.dumps(
                    self._client_session_wire_payload(row, client_session_id),
                    separators=(",", ":"),
                    ensure_ascii=False,
                )
                cursor.execute(
                    """
                    INSERT OR IGNORE INTO remote_client_session_outbox
                        (outbox_id, local_session_id, client_session_id, payload_json,
                         state, attempt_count, tenant, user_id, created_at_utc, updated_at_utc)
                    VALUES (?, ?, ?, ?, 'pending', 0, ?, ?, ?, ?)
                    """,
                    (
                        str(uuid.uuid4()),
                        int(row["id"]),
                        client_session_id,
                        payload,
                        self._outbox_tenant,
                        self._outbox_user_id,
                        now_utc,
                        now_utc,
                    ),
                )
                changed += 1

            for row in reported:
                # The key a row was created with is never regenerated: it is
                # what the Server already stores this session under.
                client_session_id = str(row["client_session_id"] or f"{prefix}:{int(row['id'])}")
                payload = json.dumps(
                    self._client_session_wire_payload(row, client_session_id),
                    separators=(",", ":"),
                    ensure_ascii=False,
                )
                if str(row["payload_json"]) == payload:
                    continue  # already reported with identical bytes
                cursor.execute(
                    """
                    UPDATE remote_client_session_outbox
                    SET payload_json = ?, state = 'pending', attempt_count = 0,
                        next_attempt_at_utc = NULL, last_attempt_at_utc = NULL,
                        last_error_code = NULL, server_ack_status = NULL,
                        server_ack_at_utc = NULL, batch_id = NULL, updated_at_utc = ?
                    WHERE outbox_id = ?
                    """,
                    (payload, now_utc, row["outbox_id"]),
                )
                logger.info(
                    "Re-queued edited %s %s for client-sessions upload.",
                    row["session_type"],
                    row["id"],
                )
                changed += 1
            return changed

        return self._execute_with_retry(op)

    def update_client_session_outbox_state(
        self,
        *,
        outbox_id: str,
        state: str,
        error_code: str | None = None,
        retry_after_utc: str | None = None,
        server_ack_status: str | None = None,
        batch_id: str | None = None,
    ) -> None:
        allowed = {"pending", "uploading", "synced", "failed", "terminal_refused"}
        if state not in allowed:
            raise ValueError(f"Invalid client-session Outbox state: {state}")
        now_utc = datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")

        def op(conn: sqlite3.Connection) -> None:
            conn.execute(
                """
                UPDATE remote_client_session_outbox
                SET state = ?,
                    attempt_count = CASE WHEN ? IN ('uploading', 'failed')
                                         THEN attempt_count + 1 ELSE attempt_count END,
                    next_attempt_at_utc = COALESCE(
                        ?,
                        CASE WHEN ? = 'failed' THEN next_attempt_at_utc ELSE NULL END
                    ),
                    last_attempt_at_utc = ?,
                    last_error_code = COALESCE(?, last_error_code),
                    server_ack_status = COALESCE(?, server_ack_status),
                    server_ack_at_utc = CASE WHEN ? IN ('synced', 'terminal_refused')
                                             THEN ? ELSE server_ack_at_utc END,
                    batch_id = COALESCE(?, batch_id),
                    updated_at_utc = ?
                WHERE outbox_id = ?
                """,
                (
                    state,
                    state,
                    retry_after_utc,
                    state,
                    now_utc,
                    error_code,
                    server_ack_status,
                    state,
                    now_utc,
                    batch_id,
                    now_utc,
                    str(outbox_id),
                ),
            )

        self._execute_with_retry(op)

    def get_due_client_session_outbox(
        self, limit: int = 200, now_utc: str | None = None, *, ignore_backoff: bool = False
    ) -> list[dict[str, Any]]:
        """Return pending/failed client-session rows whose retry time has arrived."""
        due_at = now_utc or datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")

        def op(conn: sqlite3.Connection) -> list[dict[str, Any]]:
            backoff_clause = "" if ignore_backoff else "AND (next_attempt_at_utc IS NULL OR next_attempt_at_utc <= ?)"
            scope_sql, scope_params = self._outbox_scope_clause("o")
            params: list[Any] = [] if ignore_backoff else [due_at]
            params.extend(scope_params)
            params.append(int(limit))
            rows = conn.execute(
                f"""
                SELECT o.*, s.end_ts IS NOT NULL AS session_closed
                FROM remote_client_session_outbox o
                LEFT JOIN sessions s ON s.id = o.local_session_id
                WHERE o.state IN ('pending', 'failed') {backoff_clause}{scope_sql}
                ORDER BY o.created_at_utc ASC
                LIMIT ?
                """,
                params,
            ).fetchall()
            return [dict(row) for row in rows]

        return self._execute_with_retry(op)

    def get_client_session_outbox_row(self, local_session_id: int) -> dict[str, Any] | None:
        """Return one client-session Outbox row in any state (support/telemetry)."""

        def op(conn: sqlite3.Connection) -> dict[str, Any] | None:
            row = conn.execute(
                """
                SELECT outbox_id, local_session_id, client_session_id, batch_id, payload_json,
                       state, attempt_count, next_attempt_at_utc, last_error_code,
                       server_ack_status, server_ack_at_utc
                FROM remote_client_session_outbox WHERE local_session_id = ?
                """,
                (int(local_session_id),),
            ).fetchone()
            return dict(row) if row is not None else None

        return self._execute_with_retry(op)

    # ------------------------------------------------------------------
    # Remote Work Outbox scope (INT-015)
    # ------------------------------------------------------------------

    @property
    def outbox_scope(self) -> tuple[str, str]:
        """``(tenant, user_id)`` the queued Remote Work rows belong to."""
        return self._outbox_tenant, self._outbox_user_id

    def set_outbox_scope(self, tenant: str | None, user_id: str | None) -> None:
        """Tie queued Remote Work rows to the signed-in account.

        The Outboxes had no account column, so signing out with unsent rows and
        signing in as somebody else on the same Windows profile uploaded A's
        events as B's time — and stored A's application names and break notes
        under B. Rows are stamped with the account that queued them and only
        rows matching the signed-in account are sent.

        Rows queued before this version carry no scope. They are adopted once,
        by the first account that signs in after the upgrade: at that moment
        they can only belong to the person using this machine, and after the
        adoption they are filtered like any other row. Doing nothing would
        strand them for ever.
        """
        self._outbox_tenant = str(tenant or "").strip()
        self._outbox_user_id = str(user_id or "").strip()
        if not self._outbox_user_id:
            return
        try:
            self._adopt_unscoped_outbox_rows()
        except sqlite3.Error as exc:  # pragma: no cover - defensive
            logger.warning("Could not adopt unscoped Remote Work Outbox rows: %s", exc)

    def _adopt_unscoped_outbox_rows(self) -> None:
        """Stamp pre-INT-015 rows with the account signing in now (once only)."""
        tenant = self._outbox_tenant
        user_id = self._outbox_user_id
        now_utc = datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")

        def op(conn: sqlite3.Connection) -> None:
            adopted = conn.execute(
                "SELECT value FROM settings WHERE key = 'outbox_scope_adopted'"
            ).fetchone()
            if adopted is not None:
                return
            total = 0
            for table in (
                "remote_segment_outbox",
                "remote_event_outbox",
                "remote_client_session_outbox",
            ):
                cursor = conn.execute(
                    f"UPDATE {table} SET tenant = ?, user_id = ?, updated_at_utc = ? "
                    "WHERE COALESCE(user_id, '') = ''",
                    (tenant, user_id, now_utc),
                )
                total += max(0, cursor.rowcount)
            conn.execute(
                "INSERT INTO settings (key, value) VALUES ('outbox_scope_adopted', ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (now_utc,),
            )
            if total:
                logger.info(
                    "Adopted %d pre-existing Remote Work Outbox row(s) for %s.",
                    total,
                    user_id,
                )

        self._execute_with_retry(op)

    def _outbox_scope_clause(self, alias: str = "") -> tuple[str, tuple[Any, ...]]:
        """SQL fragment limiting an Outbox read to the signed-in account.

        Empty when no account is known (a caller that never set a scope keeps
        the previous, unfiltered behaviour).
        """
        if not self._outbox_user_id:
            return "", ()
        prefix = f"{alias}." if alias else ""
        return (
            f" AND COALESCE({prefix}user_id, '') = ? AND COALESCE({prefix}tenant, '') = ?",
            (self._outbox_user_id, self._outbox_tenant),
        )

    def reset_stale_remote_uploads(self) -> int:
        """Return crash-interrupted uploads to a retryable state (same IDs/bytes)."""
        now_utc = datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")

        def op(conn: sqlite3.Connection) -> int:
            cursor = conn.cursor()
            cursor.execute(
                "UPDATE remote_segment_outbox SET state = 'failed', updated_at_utc = ? WHERE state = 'uploading'",
                (now_utc,),
            )
            segments = max(0, cursor.rowcount)
            cursor.execute(
                "UPDATE remote_event_outbox SET state = 'failed', updated_at_utc = ? WHERE state = 'uploading'",
                (now_utc,),
            )
            events = max(0, cursor.rowcount)
            cursor.execute(
                "UPDATE remote_client_session_outbox SET state = 'failed', updated_at_utc = ? WHERE state = 'uploading'",
                (now_utc,),
            )
            return segments + events + max(0, cursor.rowcount)

        return self._execute_with_retry(op)

    def clear_remote_outbox_holds(
        self, keep_codes: frozenset[str] | set[str] = frozenset()
    ) -> int:
        """Release held rows so the next cycle sends them (INT-033).

        A refused batch (401/403) parks every row in it for a while; once the
        sign-in or the Hello succeeds, the cause is gone and the wait is
        pointless — the day-final deadline is nearer than the hold. Rows whose
        ``last_error_code`` is in ``keep_codes`` stay parked: those are this
        client's own verdicts (an unreadable stored payload), which a fresh
        connection cannot change.

        Returns the number of rows released.
        """
        keep = tuple(str(code) for code in keep_codes)
        keep_clause = (
            " AND (last_error_code IS NULL OR last_error_code NOT IN ("
            + ",".join("?" for _ in keep)
            + "))"
            if keep
            else ""
        )
        now_utc = datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")

        def op(conn: sqlite3.Connection) -> int:
            cursor = conn.cursor()
            released = 0
            for table in (
                "remote_segment_outbox",
                "remote_event_outbox",
                "remote_client_session_outbox",
            ):
                cursor.execute(
                    f"UPDATE {table} SET next_attempt_at_utc = NULL, updated_at_utc = ? "
                    f"WHERE state = 'failed'{keep_clause}",
                    (now_utc, *keep),
                )
                released += max(0, cursor.rowcount)
            return released

        return self._execute_with_retry(op)

    def discard_remote_activity(
        self,
        attendance_id: str,
    ) -> int:
        """Discard local and queued activity held for a prohibited session."""
        def op(conn: sqlite3.Connection) -> int:
            cursor = conn.cursor()
            removed = 0
            cursor.execute("DELETE FROM remote_event_outbox WHERE attendance_id = ?", (str(attendance_id),))
            removed += max(0, cursor.rowcount)
            cursor.execute(
                """
                DELETE FROM remote_segment_outbox
                WHERE segment_id IN (
                    SELECT segment_id FROM remote_activity_segments WHERE attendance_id = ?
                )
                """,
                (str(attendance_id),),
            )
            removed += max(0, cursor.rowcount)
            cursor.execute("DELETE FROM remote_activity_segments WHERE attendance_id = ?", (str(attendance_id),))
            removed += max(0, cursor.rowcount)
            event_days = [
                str(row["day"])
                for row in conn.execute(
                    "SELECT DISTINCT day FROM input_events WHERE remote_attendance_id = ? AND day IS NOT NULL",
                    (str(attendance_id),),
                ).fetchall()
            ]
            cursor.execute("DELETE FROM input_events WHERE remote_attendance_id = ?", (str(attendance_id),))
            removed += max(0, cursor.rowcount)
            for event_day in event_days:
                self._bump_day_data_version(conn, event_day)
            return removed

        return self._execute_with_retry(op)

    # ---------------------------------------------------------
    # Sessions
    # ---------------------------------------------------------
    def start_session(
        self,
        session_type: str,
        source: str,
        start_ts: int,
        note: str = "",
        reason: str = "",
        project_id: int | None = None,
        is_pause: bool = False,
    ) -> int:
        """Start a new session (meeting or break)."""
        if session_type not in ("meeting", "break"):
            raise ValueError(f"Invalid session_type: {session_type}")
        if source not in ("auto", "tray", "manual"):
            raise ValueError(f"Invalid source: {source}")

        def op(conn: sqlite3.Connection) -> int:
            cursor = conn.cursor()
            cursor.execute(
                "SELECT id FROM sessions WHERE session_type = ? AND end_ts IS NULL LIMIT 1",
                (session_type,),
            )
            row = cursor.fetchone()
            if row:
                return int(row["id"])

            cursor.execute(
                """
                INSERT INTO sessions (start_ts, end_ts, session_type, source, note, reason, project_id, is_pause, day, change_day)
                VALUES (?, NULL, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    int(start_ts), session_type, source, note or "", reason or "", project_id,
                    1 if is_pause else 0, self._day_from_ts(start_ts), self._day_from_ts(start_ts),
                ),
            )
            self._bump_day_data_version(conn, self._day_from_ts(start_ts))
            return int(cursor.lastrowid)

        return self._execute_with_retry(op)

    def add_past_session(
        self,
        session_type: str,
        start_ts: int,
        end_ts: int,
        source: str = "manual",
        note: str = "",
        reason: str = "",
        project_id: int | None = None,
    ) -> int:
        """Add a completed past session retroactively."""
        if session_type not in ("meeting", "break"):
            raise ValueError(f"Invalid session_type: {session_type}")
        if end_ts <= start_ts:
            raise ValueError("End time must be after start time")

        def op(conn: sqlite3.Connection) -> int:
            cursor = conn.cursor()
            cursor.execute(
                """
                INSERT INTO sessions (start_ts, end_ts, session_type, source, note, reason, project_id, day, change_day)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    int(start_ts), int(end_ts), session_type, source, note or "", reason or "",
                    project_id, self._day_from_ts(start_ts), self._day_from_ts(end_ts),
                ),
            )
            self._bump_day_data_version(conn, self._day_from_ts(start_ts))
            self._bump_day_data_version(conn, self._day_from_ts(end_ts))
            return int(cursor.lastrowid)

        return self._execute_with_retry(op)

    def update_session_note_or_reason(
        self,
        session_id: int,
        note: str | None = None,
        reason: str | None = None,
    ) -> None:
        """Update note or reason for a given session."""
        def op(conn: sqlite3.Connection) -> None:
            cursor = conn.cursor()
            if note is not None and reason is not None:
                cursor.execute("UPDATE sessions SET note = ?, reason = ? WHERE id = ?", (note, reason, session_id))
            elif note is not None:
                cursor.execute("UPDATE sessions SET note = ? WHERE id = ?", (note, session_id))
            elif reason is not None:
                cursor.execute("UPDATE sessions SET reason = ? WHERE id = ?", (reason, session_id))
            if note is not None or reason is not None:
                cursor.execute("SELECT start_ts FROM sessions WHERE id = ?", (session_id,))
                _row = cursor.fetchone()
                _ts = int(_row["start_ts"]) if _row and _row["start_ts"] is not None else 0
                self._bump_day_data_version(conn, self._day_from_ts(_ts))

        self._execute_with_retry(op)

    def set_meeting_project_choice(
        self,
        start_ts: int,
        meeting_project_id: int | None,
        remote_project_id: int | None,
    ) -> bool:
        """Store the call-start choice on the meeting recorded at ``start_ts``.

        The Server project ids are kept out of the legacy ``project_id``
        column, which is a *local* id used by the dashboard's project
        attribution. A late answer (after the meeting closed and was queued)
        still updates the row: the Outbox rebuilds the payload and re-sends it
        under the same ``clientSessionId``. ``None`` for the meeting project
        means "Unlisted project" — the field is omitted on the wire and the
        Server falls back to the remote session's project.
        """
        def op(conn: sqlite3.Connection) -> bool:
            cursor = conn.cursor()
            cursor.execute(
                """
                SELECT id FROM sessions
                WHERE session_type = 'meeting' AND start_ts = ?
                ORDER BY (end_ts IS NOT NULL) ASC, id DESC
                LIMIT 1
                """,
                (int(start_ts),),
            )
            row = cursor.fetchone()
            if row is None:
                return False
            cursor.execute(
                "UPDATE sessions SET meeting_project_id = ?, remote_project_id = ? WHERE id = ?",
                (
                    int(meeting_project_id) if meeting_project_id is not None else None,
                    int(remote_project_id) if remote_project_id is not None else None,
                    int(row["id"]),
                ),
            )
            return True

        return bool(self._execute_with_retry(op))

    def end_session(self, session_type: str, end_ts: int, note: str | None = None) -> list[dict[str, Any]]:
        """Close any open sessions of session_type at end_ts."""
        def op(conn: sqlite3.Connection) -> list[dict[str, Any]]:
            cursor = conn.cursor()
            cursor.execute(
                "SELECT id, start_ts, session_type, source, note, reason, project_id, is_pause FROM sessions WHERE session_type = ? AND end_ts IS NULL",
                (session_type,),
            )
            rows = cursor.fetchall()
            closed = []
            for row in rows:
                sid = int(row["id"])
                sts = int(row["start_ts"])
                actual_end = max(sts, int(end_ts))
                new_note = note if note is not None else row["note"]
                cursor.execute(
                    "UPDATE sessions SET end_ts = ?, note = ?, change_day = ? WHERE id = ?",
                    (actual_end, new_note or "", self._day_from_ts(actual_end), sid),
                )
                closed.append({
                    "id": sid,
                    "start_ts": sts,
                    "end_ts": actual_end,
                    "duration": actual_end - sts,
                    "session_type": row["session_type"],
                    "source": row["source"],
                    "note": new_note,
                    "reason": row["reason"],
                    "project_id": row["project_id"],
                })
            if closed:
                for _s in closed:
                    self._bump_day_data_version(conn, self._day_from_ts(int(_s.get("start_ts") or 0)))
            return closed

        return self._execute_with_retry(op)

    def get_open_session(self, session_type: str) -> dict[str, Any] | None:
        """Return the current open session of session_type, or None."""
        def op(conn: sqlite3.Connection) -> dict[str, Any] | None:
            cursor = conn.cursor()
            cursor.execute(
                """
                SELECT id, start_ts, end_ts, session_type, source, note, reason, project_id, is_pause
                FROM sessions
                WHERE session_type = ? AND end_ts IS NULL
                ORDER BY start_ts DESC LIMIT 1
                """,
                (session_type,),
            )
            row = cursor.fetchone()
            if row:
                return dict(row)
            return None

        return self._execute_with_retry(op)

    def get_recorded_dates(self) -> list[str]:
        """Return a sorted list of unique YYYY-MM-DD dates that have events or sessions."""
        def op(conn: sqlite3.Connection) -> list[str]:
            cursor = conn.cursor()
            # PERF-06: use the precomputed, indexed day columns instead of
            # strftime() over the whole events/sessions tables on every poll.
            cursor.execute("""
                SELECT DISTINCT day AS d FROM input_events WHERE day IS NOT NULL
                UNION
                SELECT DISTINCT day AS d FROM sessions WHERE day IS NOT NULL
                UNION
                SELECT date AS d FROM daily_summary
                ORDER BY d DESC
            """)
            return [row["d"] for row in cursor.fetchall() if row["d"]]

        return self._execute_with_retry(op)

    def get_all_open_sessions(self) -> list[dict[str, Any]]:
        """Return all sessions that have not ended yet."""
        def op(conn: sqlite3.Connection) -> list[dict[str, Any]]:
            cursor = conn.cursor()
            cursor.execute(
                """
                SELECT id, start_ts, end_ts, session_type, source, note, reason, project_id, is_pause
                FROM sessions
                WHERE end_ts IS NULL
                ORDER BY start_ts ASC
                """
            )
            return [dict(row) for row in cursor.fetchall()]

        return self._execute_with_retry(op)

    def close_all_open_sessions(self, end_ts: int, auto_end_ts: int | None = None) -> int:
        """Close any remaining open sessions on quit/shutdown.

        ``auto_end_ts`` (P1-10) is used for ``source='auto'`` sessions so an
        abandoned meeting session does not inflate to the quit time; tray and
        manual sessions keep closing at ``end_ts``.
        """
        def op(conn: sqlite3.Connection) -> int:
            cursor = conn.cursor()
            cursor.execute("SELECT id, start_ts, source FROM sessions WHERE end_ts IS NULL")
            rows = cursor.fetchall()
            for row in rows:
                sid = int(row["id"])
                sts = int(row["start_ts"])
                target = int(end_ts)
                if auto_end_ts is not None and str(row["source"]) == "auto":
                    target = int(auto_end_ts)
                actual_end = max(sts, target)
                cursor.execute(
                    "UPDATE sessions SET end_ts = ?, change_day = ? WHERE id = ?",
                    (actual_end, self._day_from_ts(actual_end), sid),
                )
            if rows:
                for _r in rows:
                    self._bump_day_data_version(conn, self._day_from_ts(int(_r["start_ts"])))
            return len(rows)

        return self._execute_with_retry(op)

    def cleanup_orphan_sessions(self, reference_ts: int | None = None) -> int:
        """Close any orphan sessions left open from an unexpected shutdown/crash.

        Uses reference_ts if provided; otherwise determines the most recent activity timestamp
        from the last recorded heartbeat in settings or the latest event in input_events.
        """
        def op(conn: sqlite3.Connection) -> int:
            cursor = conn.cursor()
            cursor.execute("SELECT id, start_ts, session_type, note FROM sessions WHERE end_ts IS NULL")
            orphans = cursor.fetchall()
            if not orphans:
                return 0

            fallback_ts = reference_ts
            if fallback_ts is None:
                cursor.execute("SELECT value FROM settings WHERE key = 'last_heartbeat_ts'")
                hb_row = cursor.fetchone()
                hb_ts = int(hb_row["value"]) if hb_row and hb_row["value"] and hb_row["value"].isdigit() else 0

                cursor.execute("SELECT MAX(ts) AS max_ts FROM input_events")
                ev_row = cursor.fetchone()
                ev_ts = int(ev_row["max_ts"]) if ev_row and ev_row["max_ts"] is not None else 0

                fallback_ts = max(hb_ts, ev_ts)

            closed_count = 0
            for row in orphans:
                sid = int(row["id"])
                sts = int(row["start_ts"])
                actual_end = max(sts, int(fallback_ts) if fallback_ts else sts)
                existing_note = row["note"] or ""
                recovery_note = f"{existing_note}{ORPHAN_RECOVERY_NOTE_SUFFIX}".strip()
                cursor.execute(
                    "UPDATE sessions SET end_ts = ?, note = ?, change_day = ? WHERE id = ?",
                    (actual_end, recovery_note, self._day_from_ts(actual_end), sid),
                )
                closed_count += 1
            if closed_count:
                for _row in orphans:
                    self._bump_day_data_version(conn, self._day_from_ts(int(_row["start_ts"])))
            return closed_count

        return self._execute_with_retry(op)

    def reopen_recent_meeting_session(
        self,
        *,
        provider: str,
        now_ts: int,
        max_gap_seconds: int,
    ) -> dict[str, Any] | None:
        """Re-open an auto meeting session that a quick restart closed.

        A restart (update, reinstall, crash recovery) used to close the open
        meeting as an orphan at its last heartbeat and then start a second row
        seconds later, so one call appeared as several short meetings. When the
        same provider is detected again within ``max_gap_seconds`` of the
        closed row's ``end_ts``, this clears ``end_ts`` again — keeping the
        original ``start_ts`` — and drops any queued closed-session upload for
        it so the final closed row is what the Server receives.

        Returns the re-opened row, or ``None`` when there is nothing to resume.
        """
        provider_text = str(provider or "").strip()
        if not provider_text or max_gap_seconds <= 0:
            return None
        now = int(now_ts)
        earliest = now - int(max_gap_seconds)

        def op(conn: sqlite3.Connection) -> dict[str, Any] | None:
            cursor = conn.cursor()
            cursor.execute(
                """
                SELECT id, start_ts, end_ts, note, reason
                FROM sessions
                WHERE session_type = 'meeting' AND source = 'auto'
                  AND end_ts IS NOT NULL AND end_ts >= ? AND end_ts <= ?
                ORDER BY end_ts DESC
                LIMIT 10
                """,
                (earliest, now),
            )
            rows = cursor.fetchall()
            target = None
            for row in rows:
                if provider_text in str(row["note"] or ""):
                    target = row
                    break
            if target is None:
                return None
            sid = int(target["id"])
            start_ts = int(target["start_ts"])
            end_ts = int(target["end_ts"])
            if start_ts <= 0 or start_ts > now:
                return None
            note = str(target["note"] or "")
            if ORPHAN_RECOVERY_NOTE_SUFFIX.strip() in note:
                note = note.replace(ORPHAN_RECOVERY_NOTE_SUFFIX.strip(), "").strip()
            cursor.execute(
                "UPDATE sessions SET end_ts = NULL, note = ?, change_day = day WHERE id = ?",
                (note, sid),
            )
            cursor.execute(
                "DELETE FROM remote_client_session_outbox WHERE local_session_id = ?",
                (sid,),
            )
            self._bump_day_data_version(conn, self._day_from_ts(start_ts))
            self._bump_day_data_version(conn, self._day_from_ts(end_ts))
            return {
                "id": sid,
                "start_ts": start_ts,
                "note": note,
                "reason": target["reason"],
                "resumed_from_end_ts": end_ts,
            }

        return self._execute_with_retry(op)

    def record_heartbeat(self, ts: int) -> None:
        """Record current timestamp as heartbeat in settings."""
        self.set_setting("last_heartbeat_ts", str(int(ts)))

    def cleanup_old_events(self, retention_days: int = 90) -> int:
        """Delete input events older than retention_days (defaults to 90 days).

        This is the raw purge primitive.  Normal operation goes through
        :func:`retention.purge_old_data`, which aggregates the affected days into
        ``daily_summary`` first so long-term reports keep their totals.
        """
        cutoff_ts = int(time.time()) - (retention_days * 86400)
        return self.delete_input_events_before(cutoff_ts)

    def delete_input_events_before(self, cutoff_ts: int) -> int:
        """Delete input events strictly older than ``cutoff_ts``. Returns rows removed."""
        def op(conn: sqlite3.Connection) -> int:
            cursor = conn.cursor()
            cursor.execute(
                """
                DELETE FROM input_events
                WHERE ts < ?
                  AND remote_attendance_id IS NULL
                """,
                (int(cutoff_ts),),
            )
            return max(0, cursor.rowcount)

        return self._execute_with_retry(op)

    def get_sessions_between(self, start_ts: int, end_ts: int) -> list[dict[str, Any]]:
        """Return all sessions overlapping [start_ts, end_ts]."""
        def op(conn: sqlite3.Connection) -> list[dict[str, Any]]:
            cursor = conn.cursor()
            cursor.execute(
                """
                SELECT id, start_ts, end_ts, session_type, source, note, reason, project_id, is_pause
                FROM sessions
                WHERE start_ts <= ? AND (end_ts IS NULL OR end_ts >= ?)
                ORDER BY start_ts ASC
                """,
                (int(end_ts), int(start_ts)),
            )
            return [dict(row) for row in cursor.fetchall()]

        return self._execute_with_retry(op)

    # ---------------------------------------------------------
    # Projects — Server-owned read-only cache (v10)
    # ---------------------------------------------------------
    # The Server is the single source of truth (BRD FR-16.10 / FR-03.5): the
    # Employee Portal and the ERP own project creation, renaming and archiving.
    # The Desktop keeps a local cache so Settings and the reports can name a
    # project while offline, but it never *decides* anything about a project.
    #
    # Two kinds of rows live in `projects`:
    #   * cache rows  -> `remote_id` holds the Server project id (the canonical
    #                    reference). Written only by `_cache_upsert_project`.
    #   * legacy rows -> `remote_id IS NULL`. Created by the removed local CRUD
    #                    before v10. They are never merged with a cache row and
    #                    never deleted, because `input_events.project_id` still
    #                    points at them (historical reports).
    def add_project(self, name: str, color: str | None = None, created_ts: int | None = None) -> int:
        """DEPRECATED — projects are created in the ERP/Employee Portal.

        Kept only so legacy callers fail loudly instead of crashing; new rows
        created here belong to the pre-v10 "local project" world and will never
        be linked to a Server project. Use :meth:`_cache_upsert_project`.
        """
        logger.warning(
            "add_project() is deprecated: projects are managed by the TTS Server. "
            "Using it creates a legacy (remote_id IS NULL) row."
        )
        clean_name = (name or "").strip()
        if not clean_name:
            raise ValueError("Project name must not be empty")

        def op(conn: sqlite3.Connection) -> int:
            cursor = conn.cursor()
            cursor.execute(
                "INSERT INTO projects (remote_id, name, archived, created_ts, color) "
                "VALUES (NULL, ?, 0, ?, ?)",
                (clean_name, int(created_ts or time.time()), color),
            )
            return int(cursor.lastrowid)

        return self._execute_with_retry(op)

    def rename_project(self, project_id: int, new_name: str) -> None:
        """DEPRECATED — project names are owned by the TTS Server."""
        logger.warning("rename_project() is deprecated: project names are owned by the TTS Server.")
        clean_name = (new_name or "").strip()
        if not clean_name:
            raise ValueError("Project name must not be empty")

        def op(conn: sqlite3.Connection) -> None:
            cursor = conn.cursor()
            cursor.execute("UPDATE projects SET name = ? WHERE id = ?", (clean_name, int(project_id)))

        self._execute_with_retry(op)

    def set_project_archived(self, project_id: int, archived: bool = True) -> None:
        """DEPRECATED — archiving is `active = false` on the TTS Server."""
        logger.warning("set_project_archived() is deprecated: archiving is Server-owned (`active`).")

        def op(conn: sqlite3.Connection) -> None:
            conn.execute(
                "UPDATE projects SET archived = ? WHERE id = ?",
                (1 if archived else 0, int(project_id)),
            )

        self._execute_with_retry(op)

    # -- cache writers (the only project writes the app performs) -----------
    def _cache_upsert_project(
        self,
        *,
        remote_id: str | int,
        name: str,
        active: bool = True,
        updated_at: str | None = None,
        color: str | None = None,
        orphaned: bool = False,
        status: str | None = None,
        tracker_allowed: bool | None = None,
    ) -> int:
        """Insert or refresh ONE Server project in the cache.

        The upsert key is ``remote_id`` — never the name. Legacy rows
        (``remote_id IS NULL``) are never matched, so a Server project that
        happens to share a name with an old local project stays a separate row.

        ``tracker_allowed`` is the project's tracker flag (W10). ``None`` keeps
        the stored value: an older Server build that omits the field must not
        erase what the last one said.
        """
        clean_remote = str(remote_id).strip()
        if not clean_remote:
            raise ValueError("remote_id must not be empty")
        clean_name = (name or "").strip() or f"Project #{clean_remote}"
        # `active` is the contract, but a Server build that has not deployed
        # the `Project.Active` check yet still answers `active: true` for a
        # project it archived and only flags it through `status`. Treating both
        # signals as archived keeps the Settings list honest instead of showing
        # a closed project as live.
        closed_by_status = str(status or "").strip() in _CLOSED_PROJECT_STATUSES
        archived = 0 if (active and not closed_by_status) else 1
        orphaned_at = int(time.time()) if orphaned else None
        tracker_value = None if tracker_allowed is None else (1 if tracker_allowed else 0)

        def op(conn: sqlite3.Connection) -> int:
            cursor = conn.cursor()
            cursor.execute(
                """
                UPDATE projects
                   SET name = ?, archived = ?, remote_updated_at = COALESCE(?, remote_updated_at),
                       color = COALESCE(?, color), orphaned_at = ?,
                       tracker_allowed = COALESCE(?, tracker_allowed)
                 WHERE remote_id = ?
                """,
                (clean_name, archived, updated_at, color, orphaned_at, tracker_value, clean_remote),
            )
            if cursor.rowcount > 0:
                row = cursor.execute(
                    "SELECT id FROM projects WHERE remote_id = ?", (clean_remote,)
                ).fetchone()
                return int(row["id"])

            cursor.execute(
                """
                INSERT INTO projects
                    (remote_id, name, archived, created_ts, color, remote_updated_at, orphaned_at,
                     tracker_allowed)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    clean_remote, clean_name, archived, int(time.time()), color, updated_at,
                    orphaned_at, tracker_value,
                ),
            )
            return int(cursor.lastrowid)

        return self._execute_with_retry(op)

    def replace_projects_cache(self, projects: list[Any]) -> dict[str, int]:
        """Refresh the cache from a full Server project list.

        Each item is either the DTO produced by
        :func:`time_tracker.system.tts_api.parse_project` (a ``TrackerProject``)
        or a plain mapping with the same field names (``project_id``/
        ``remote_id``, ``name``, ``active``, ``updated_at``, ``color``). Both
        are accepted so the DB layer never has to import the HTTP layer.

        Server rows that disappeared from the response are marked orphaned
        rather than deleted — their `id` may still be referenced by historical
        sessions. Legacy rows are never touched.
        """

        def _field(item: Any, *names: str) -> Any:
            for name in names:
                if isinstance(item, Mapping):
                    if name in item:
                        return item[name]
                elif hasattr(item, name):
                    return getattr(item, name)
            return None

        seen: list[str] = []
        inserted = 0
        for item in projects or []:
            remote_id = str(_field(item, "remote_id", "project_id") or "").strip()
            if not remote_id:
                continue
            seen.append(remote_id)
            existing = self._cache_project_id(remote_id)
            active = _field(item, "active")
            tracker_allowed = _field(item, "tracker_allowed")
            self._cache_upsert_project(
                remote_id=remote_id,
                name=str(_field(item, "name") or ""),
                active=True if active is None else bool(active),
                updated_at=_field(item, "updated_at"),
                color=_field(item, "color"),
                status=_field(item, "status"),
                tracker_allowed=None if tracker_allowed is None else bool(tracker_allowed),
            )
            if existing is None:
                inserted += 1

        orphaned = self._mark_missing_projects_orphaned(seen)
        return {"received": len(seen), "inserted": inserted, "orphaned": orphaned}

    def mark_remote_eligible_projects(self, remote_ids: list[str | int]) -> int:
        """Record which cached Server projects can start a remote session now.

        The Server owns this answer: ``GET api/Attendance/clock-in/options``
        lists the projects the member may clock in to remotely, and a project
        whose ``trackerAllowed`` is false can never be recorded on. Settings
        shows only the rows flagged here, so the list matches what the phone
        offers instead of every project the employee is a member of.

        Every id not in ``remote_ids`` is cleared, so a project that stopped
        allowing work from home (or was archived) disappears on the next
        refresh. Legacy rows (``remote_id IS NULL``) are never touched.

        Returns the number of projects currently flagged as remote-eligible.
        """
        eligible = {str(value).strip() for value in remote_ids if str(value).strip()}

        def op(conn: sqlite3.Connection) -> int:
            cursor = conn.cursor()
            rows = cursor.execute(
                "SELECT id, remote_id FROM projects WHERE remote_id IS NOT NULL"
            ).fetchall()
            on = [int(row["id"]) for row in rows if str(row["remote_id"]) in eligible]
            off = [int(row["id"]) for row in rows if str(row["remote_id"]) not in eligible]
            if on:
                placeholders = ",".join("?" for _ in on)
                cursor.execute(
                    f"UPDATE projects SET remote_eligible = 1 WHERE id IN ({placeholders})",
                    on,
                )
            if off:
                placeholders = ",".join("?" for _ in off)
                cursor.execute(
                    f"UPDATE projects SET remote_eligible = 0 WHERE id IN ({placeholders})",
                    off,
                )
            return len(on)

        return self._execute_with_retry(op)

    def _cache_project_id(self, remote_id: str) -> int | None:
        clean = str(remote_id).strip()
        if not clean:
            return None

        def op(conn: sqlite3.Connection) -> int | None:
            row = conn.execute(
                "SELECT id FROM projects WHERE remote_id = ?", (clean,)
            ).fetchone()
            return int(row["id"]) if row else None

        return self._execute_with_retry(op)

    def _mark_missing_projects_orphaned(self, present_remote_ids: list[str]) -> int:
        """Flag cache rows the Server no longer returns (never deletes them)."""
        present = {str(value).strip() for value in present_remote_ids if str(value).strip()}

        def op(conn: sqlite3.Connection) -> int:
            cursor = conn.cursor()
            cursor.execute(
                "SELECT id, remote_id FROM projects "
                "WHERE remote_id IS NOT NULL AND orphaned_at IS NULL"
            )
            missing = [
                int(row["id"])
                for row in cursor.fetchall()
                if str(row["remote_id"]) not in present
            ]
            if not missing:
                return 0
            placeholders = ",".join("?" for _ in missing)
            cursor.execute(
                f"UPDATE projects SET orphaned_at = ? WHERE id IN ({placeholders})",
                (int(time.time()), *missing),
            )
            return len(missing)

        return self._execute_with_retry(op)

    def backfill_project_cache_from_events(self) -> dict[str, int]:
        """Seed the project cache from historical ``remote_project_id`` values.

        Remote sessions recorded a Server project id on every event long before
        the cache learned about ``remote_id``, so the reports can already name
        those projects without a Server round-trip.

        Idempotent: a ``remote_id`` that is already cached is skipped. Legacy
        rows are never matched (the ``NOT EXISTS`` clause is on ``remote_id``),
        so a historical project whose name collides with an old local project
        produces a separate cache row — the same "no silent merging" rule the
        live sync follows.
        """
        def op(conn: sqlite3.Connection) -> dict[str, int]:
            cursor = conn.cursor()
            rows = cursor.execute(
                """
                SELECT e.remote_project_id AS remote_id,
                       MAX(NULLIF(TRIM(COALESCE(e.remote_project_name, '')), '')) AS name,
                       COUNT(*) AS events
                  FROM input_events e
                 WHERE e.remote_project_id IS NOT NULL
                   AND TRIM(e.remote_project_id) <> ''
                   AND NOT EXISTS (
                         SELECT 1 FROM projects p WHERE p.remote_id = e.remote_project_id
                       )
                 GROUP BY e.remote_project_id
                """
            ).fetchall()
            if not rows:
                return {"projects": 0, "events": 0}

            now = int(time.time())
            created = 0
            events = 0
            for row in rows:
                remote_id = str(row["remote_id"]).strip()
                if not remote_id:
                    continue
                name = (row["name"] or "").strip() or f"Project #{remote_id}"
                cursor.execute(
                    """
                    INSERT INTO projects
                        (remote_id, name, archived, created_ts, color, remote_updated_at, orphaned_at)
                    VALUES (?, ?, 0, ?, NULL, NULL, NULL)
                    """,
                    (remote_id, name, now),
                )
                created += 1
                events += int(row["events"] or 0)
            logger.info(
                "Project cache backfill created %d project(s) from %d historical event(s).",
                created,
                events,
            )
            return {"projects": created, "events": events}

        return self._execute_with_retry(op)

    # -- readers -----------------------------------------------------------
    def get_project(self, project_id: int | None) -> dict[str, Any] | None:
        if project_id is None:
            return None

        def op(conn: sqlite3.Connection) -> dict[str, Any] | None:
            cursor = conn.cursor()
            cursor.execute(
                "SELECT id, remote_id, name, archived, created_ts, color, remote_updated_at, orphaned_at "
                "FROM projects WHERE id = ?",
                (int(project_id),),
            )
            row = cursor.fetchone()
            return dict(row) if row else None

        return self._execute_with_retry(op)

    def get_project_by_remote_id(self, remote_id: str | int | None) -> dict[str, Any] | None:
        """Return the cache row for a Server project id, if it is cached."""
        if remote_id is None:
            return None
        clean = str(remote_id).strip()
        if not clean:
            return None

        def op(conn: sqlite3.Connection) -> dict[str, Any] | None:
            cursor = conn.cursor()
            cursor.execute(
                "SELECT id, remote_id, name, archived, created_ts, color, remote_updated_at, orphaned_at "
                "FROM projects WHERE remote_id = ?",
                (clean,),
            )
            row = cursor.fetchone()
            return dict(row) if row else None

        return self._execute_with_retry(op)

    def list_projects(
        self,
        include_archived: bool = False,
        *,
        include_legacy: bool = True,
        include_orphaned: bool = False,
        tracker_allowed_only: bool = False,
    ) -> list[dict[str, Any]]:
        """Return cached projects ordered by name (archived rows are optional).

        ``archived`` keeps the pre-v10 meaning (``1`` == not active) so every
        existing reader — including the reports — keeps working unchanged.
        ``include_legacy=False`` gives the Server-only view Settings needs.

        ``tracker_allowed_only`` keeps only the projects the last Server refresh
        flagged as recorder-enabled (``mark_remote_eligible_projects``; the
        column kept its old name). That is the Settings list: it answers "where
        does this computer record", and since DECISIONS §70 the answer is the
        project's ``trackerAllowed`` and nothing else.
        """
        clauses: list[str] = []
        if not include_archived:
            clauses.append("archived = 0")
        if not include_legacy:
            clauses.append("remote_id IS NOT NULL")
        if not include_orphaned:
            clauses.append("orphaned_at IS NULL")
        if tracker_allowed_only:
            clauses.append("remote_eligible = 1")
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        order = "ORDER BY name COLLATE NOCASE ASC, id ASC"

        def op(conn: sqlite3.Connection) -> list[dict[str, Any]]:
            cursor = conn.cursor()
            cursor.execute(
                "SELECT id, remote_id, name, archived, created_ts, color, "
                "remote_updated_at, orphaned_at, tracker_allowed, remote_eligible "
                f"FROM projects {where} {order}"
            )
            return [dict(row) for row in cursor.fetchall()]

        return self._execute_with_retry(op)

    # ---------------------------------------------------------
    # Daily Summary (long-term retention without losing reports)
    # ---------------------------------------------------------
    def upsert_daily_summary(
        self,
        summary_date: str | date,
        worked_sec: int,
        overtime_sec: int,
        meeting_sec: int,
        break_sec: int,
        target_sec: int,
        app_secs: dict[str, int] | None = None,
        project_secs: dict[str, int] | None = None,
        data_version: int | None = None,
    ) -> None:
        """Insert or replace the aggregated summary for a single day."""
        if data_version is None:
            _d = summary_date.isoformat() if hasattr(summary_date, "isoformat") else str(summary_date)
            data_version = self.get_day_data_version(_d)
        date_str = summary_date.isoformat() if isinstance(summary_date, date) else str(summary_date)
        payload = {
            "date": date_str,
            "worked_sec": int(worked_sec),
            "overtime_sec": int(overtime_sec),
            "meeting_sec": int(meeting_sec),
            "break_sec": int(break_sec),
            "target_sec": int(target_sec),
            "app_secs": json.dumps(app_secs or {}, ensure_ascii=False, sort_keys=True),
            "project_secs": json.dumps(project_secs or {}, ensure_ascii=False, sort_keys=True),
            "updated_ts": int(time.time()),
            "data_version": int(data_version),
        }

        def op(conn: sqlite3.Connection) -> None:
            conn.execute(
                """
                INSERT INTO daily_summary
                    (date, worked_sec, overtime_sec, meeting_sec, break_sec, target_sec, app_secs, project_secs, updated_ts, data_version)
                VALUES (:date, :worked_sec, :overtime_sec, :meeting_sec, :break_sec, :target_sec, :app_secs, :project_secs, :updated_ts, :data_version)
                ON CONFLICT(date) DO UPDATE SET
                    worked_sec = excluded.worked_sec,
                    overtime_sec = excluded.overtime_sec,
                    meeting_sec = excluded.meeting_sec,
                    break_sec = excluded.break_sec,
                    target_sec = excluded.target_sec,
                    app_secs = excluded.app_secs,
                    project_secs = excluded.project_secs,
                    updated_ts = excluded.updated_ts,
                    data_version = excluded.data_version
                """,
                payload,
            )

        self._execute_with_retry(op)

    @staticmethod
    def _decode_summary_row(row: sqlite3.Row) -> dict[str, Any]:
        result = dict(row)
        for key in ("app_secs", "project_secs"):
            raw = result.get(key)
            if isinstance(raw, str) and raw:
                try:
                    decoded = json.loads(raw)
                    result[key] = decoded if isinstance(decoded, dict) else {}
                except json.JSONDecodeError:
                    result[key] = {}
            else:
                result[key] = {}
        return result

    def set_summary_unclassified(self, summary_date: str | date, seconds: int) -> None:
        """Store the unclassified meeting seconds of an aggregated day."""
        date_str = summary_date.isoformat() if isinstance(summary_date, date) else str(summary_date)

        def op(conn: sqlite3.Connection) -> None:
            conn.execute(
                "UPDATE daily_summary SET unclassified_meeting_sec = ? WHERE date = ?",
                (int(seconds), date_str),
            )

        self._execute_with_retry(op)

    def get_last_data_change_by_day(self) -> dict[str, int]:
        """Newest data timestamp per local date, across events and sessions.

        Used to decide whether a ``daily_summary`` row is stale (item 1).
        """
        def op(conn: sqlite3.Connection) -> dict[str, int]:
            cursor = conn.cursor()
            result: dict[str, int] = {}
            # PERF-06: precomputed indexed columns replace the full strftime scans.
            cursor.execute(
                """
                SELECT day AS d, MAX(ts) AS last_ts
                FROM input_events WHERE day IS NOT NULL GROUP BY day
                """
            )
            for row in cursor.fetchall():
                if row["d"]:
                    result[str(row["d"])] = int(row["last_ts"] or 0)
            cursor.execute(
                """
                SELECT change_day AS d, MAX(COALESCE(end_ts, start_ts)) AS last_ts
                FROM sessions WHERE change_day IS NOT NULL GROUP BY change_day
                """
            )
            for row in cursor.fetchall():
                if not row["d"]:
                    continue
                key = str(row["d"])
                value = int(row["last_ts"] or 0)
                result[key] = max(result.get(key, 0), value)
            return result

        return self._execute_with_retry(op)

    @staticmethod
    def _day_from_ts(ts: int) -> str:
        from datetime import datetime

        try:
            return datetime.fromtimestamp(int(ts)).date().isoformat()
        except (OSError, OverflowError, ValueError):
            return ""

    def get_day_data_version(self, day_str: str) -> int:
        """Return the per-day data-version counter for ``day_str`` (increments on mutation)."""
        if not day_str:
            return 0
        val = self.get_setting(f"dayver:{day_str}")
        try:
            return int(val) if val is not None else 0
        except (TypeError, ValueError):
            return 0

    def _bump_day_data_version(self, conn: sqlite3.Connection, day_str: str) -> None:
        """Increment the per-day data-version counter within an existing connection."""
        if not day_str:
            return
        key = f"dayver:{day_str}"
        cursor = conn.cursor()
        cursor.execute(
            "INSERT INTO settings (key, value) VALUES (?, '1') "
            "ON CONFLICT(key) DO UPDATE SET value = CAST(CAST(value AS INTEGER) + 1 AS TEXT)",
            (key,),
        )

    def get_daily_summary(self, summary_date: str | date) -> dict[str, Any] | None:
        date_str = summary_date.isoformat() if isinstance(summary_date, date) else str(summary_date)

        def op(conn: sqlite3.Connection) -> dict[str, Any] | None:
            cursor = conn.cursor()
            cursor.execute("SELECT * FROM daily_summary WHERE date = ?", (date_str,))
            row = cursor.fetchone()
            return self._decode_summary_row(row) if row else None

        return self._execute_with_retry(op)

    def get_daily_summaries(self, start_date: date, end_date: date) -> list[dict[str, Any]]:
        """Return summaries for [start_date, end_date] ordered by date."""
        def op(conn: sqlite3.Connection) -> list[dict[str, Any]]:
            cursor = conn.cursor()
            cursor.execute(
                "SELECT * FROM daily_summary WHERE date >= ? AND date <= ? ORDER BY date ASC",
                (start_date.isoformat(), end_date.isoformat()),
            )
            return [self._decode_summary_row(row) for row in cursor.fetchall()]

        return self._execute_with_retry(op)

    # ---------------------------------------------------------
    # Backup Management
    # ---------------------------------------------------------
    def backup_database(self, backup_dir: Path | None = None, keep: int | None = None) -> Path:
        """Create a safe, atomic SQLite backup of data.db to the Backups folder."""
        target_dir = backup_dir or get_backups_dir()
        target_dir.mkdir(parents=True, exist_ok=True)
        backup_filename = f"TimeTracker_backup_{date.today().isoformat()}.db"
        target_path = target_dir / backup_filename

        with self._lock:
            source_conn = self._get_connection()
            # The connection is cached (PERF-02): never close it here, the next
            # operation would find a dead handle.
            # A same-day backup may already exist and be DPAPI-encrypted:
            # SQLite cannot open that as a destination, so start fresh.
            try:
                target_path.unlink(missing_ok=True)
                Path(str(target_path) + "-wal").unlink(missing_ok=True)
                Path(str(target_path) + "-shm").unlink(missing_ok=True)
            except OSError:
                pass
            dest_conn = sqlite3.connect(str(target_path))
            try:
                source_conn.backup(dest_conn)
            finally:
                dest_conn.close()

        logger.info("Database backup created successfully at %s", target_path)
        # Backups carry the same activity data as the live database: encrypt
        # them at rest (DPAPI) so a copied backup file is unreadable.
        crypto.encrypt_file_in_place(target_path)
        if keep is not None:
            removed = self.prune_backups(target_dir, keep)
            if removed:
                logger.info("Pruned %d old database backup(s), keeping %d.", removed, keep)
        return target_path

    @staticmethod
    def prune_backups(backup_dir: Path, keep: int) -> int:
        """Delete the oldest backups so at most ``keep`` remain (P1-11).

        Backup names embed an ISO date, so lexical order is chronological.
        """
        try:
            files = sorted(backup_dir.glob("TimeTracker_backup_*.db"), key=lambda p: p.name)
        except OSError as exc:
            logger.warning("Could not list backups in %s: %s", backup_dir, exc)
            return 0
        keep = max(1, int(keep))
        removed = 0
        for path in files[:-keep]:
            try:
                path.unlink()
                removed += 1
            except OSError as exc:
                logger.warning("Could not remove old backup %s: %s", path, exc)
        return removed

    # ---------------------------------------------------------
    # Settings Key/Value
    # ---------------------------------------------------------
    def get_setting(self, key: str, default: str | None = None) -> str | None:
        def op(conn: sqlite3.Connection) -> str | None:
            cursor = conn.cursor()
            cursor.execute("SELECT value FROM settings WHERE key = ?", (key,))
            row = cursor.fetchone()
            if row:
                return str(row["value"])
            return default

        return self._execute_with_retry(op)

    def set_setting(self, key: str, value: str) -> None:
        def op(conn: sqlite3.Connection) -> None:
            cursor = conn.cursor()
            cursor.execute(
                "INSERT INTO settings (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, str(value)),
            )

        self._execute_with_retry(op)
