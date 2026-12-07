"""Tests for the cached SQLite connection (PERF-02).

Opening a connection to a WAL database costs ~12 ms (the file, the ``-wal`` and
the ``-shm`` index), and the old code did it on every operation *while holding
the write lock*. The database now keeps one connection and retries a busy
database outside the lock. These tests pin that behaviour down.
"""

from __future__ import annotations

import sqlite3
import tempfile
import threading
import time
from pathlib import Path

import pytest

from time_tracker.core import database as database_module
from time_tracker.core.database import Database, close_databases_under


@pytest.fixture()
def db_path(tmp_path: Path) -> Path:
    return tmp_path / "data.db"


def test_one_connection_is_reused_for_every_operation(db_path: Path) -> None:
    db = Database(db_path)
    try:
        first = db._get_connection()
        db.record_input_event(1_700_000_000, app_name="chrome.exe")
        second = db._get_connection()
        assert first is second
        assert second.execute("SELECT count(*) FROM input_events").fetchone()[0] == 1
    finally:
        db.close()


def test_close_releases_the_file_and_the_next_operation_reopens(db_path: Path) -> None:
    db = Database(db_path)
    db.record_input_event(1_700_000_000, app_name="chrome.exe")

    db.close()
    # The handle is gone, so the file can be renamed: this is what makes a
    # throw-away directory removable on Windows.
    moved = db_path.with_name("moved.db")
    db_path.rename(moved)
    moved.rename(db_path)

    # A closed database is not a dead one: the next call reopens it.
    db.record_input_event(1_700_000_060, app_name="chrome.exe")
    assert db._get_connection().execute("SELECT count(*) FROM input_events").fetchone()[0] == 2
    db.close()


def test_an_exception_inside_an_operation_leaves_the_connection_usable(db_path: Path) -> None:
    db = Database(db_path)

    def op(conn: sqlite3.Connection) -> None:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("INSERT INTO input_events (ts, app_name) VALUES (?, ?)", (1, "x.exe"))
        raise RuntimeError("boom")

    with pytest.raises(RuntimeError):
        db._execute_with_retry(op)

    # The half-written row was rolled back and the connection still works.
    assert db._get_connection().execute("SELECT count(*) FROM input_events").fetchone()[0] == 0
    db.record_input_event(1_700_000_000, app_name="chrome.exe")
    assert db._get_connection().execute("SELECT count(*) FROM input_events").fetchone()[0] == 1
    db.close()


def test_a_locked_database_is_retried(db_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    db = Database(db_path)
    calls: list[int] = []

    def flaky(conn: sqlite3.Connection) -> str:
        calls.append(1)
        if len(calls) < 3:
            raise sqlite3.OperationalError("database is locked")
        return "done"

    monkeypatch.setattr(database_module.time, "sleep", lambda _seconds: None)
    assert db._execute_with_retry(flaky) == "done"
    assert len(calls) == 3
    db.close()


def test_the_retry_backoff_does_not_hold_the_lock(db_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Another thread must be able to write while a retry is waiting."""
    db = Database(db_path)
    attempts: list[int] = []
    lock_was_free: list[bool] = []

    def op(conn: sqlite3.Connection) -> str:
        attempts.append(1)
        if len(attempts) == 1:
            raise sqlite3.OperationalError("database is locked")
        return "done"

    def fake_sleep(_seconds: float) -> None:
        # Runs between the two attempts, outside the lock.
        got_it = db._lock.acquire(timeout=1.0)
        lock_was_free.append(got_it)
        if got_it:
            db._lock.release()

    monkeypatch.setattr(database_module.time, "sleep", fake_sleep)
    assert db._execute_with_retry(op) == "done"
    assert lock_was_free == [True]
    db.close()


def test_a_retried_operation_still_raises_after_three_attempts(db_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    db = Database(db_path)
    attempts: list[int] = []

    def always_locked(conn: sqlite3.Connection) -> None:
        attempts.append(1)
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(database_module.time, "sleep", lambda _seconds: None)
    with pytest.raises(sqlite3.OperationalError):
        db._execute_with_retry(always_locked)
    assert len(attempts) == 3
    db.close()


def test_transient_mode_opens_and_closes_per_operation(db_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    opened: list[int] = []
    original = Database._open_connection

    def counting_open(self: Database) -> sqlite3.Connection:
        opened.append(1)
        return original(self)

    monkeypatch.setattr(Database, "persistent_connections", False)
    monkeypatch.setattr(Database, "_open_connection", counting_open)

    db = Database(db_path)
    try:
        db.record_input_event(1_700_000_000, app_name="chrome.exe")
        db.record_input_event(1_700_000_060, app_name="chrome.exe")
        # Nothing is cached, so the file is free at all times.
        assert db._conn is None
        assert len(opened) >= 3
    finally:
        db.close()


def test_close_databases_under_only_touches_its_own_directory(tmp_path: Path) -> None:
    inside_dir = tmp_path / "inside"
    outside_dir = tmp_path / "outside"
    inside_dir.mkdir()
    outside_dir.mkdir()

    inside = Database(inside_dir / "a.db")
    outside = Database(outside_dir / "b.db")
    try:
        assert inside._conn is not None
        assert close_databases_under(inside_dir) == 1
        assert inside._conn is None
        assert outside._conn is not None
    finally:
        inside.close()
        outside.close()


def test_a_temporary_directory_can_be_removed_with_a_live_database() -> None:
    """The conftest hook closes the handle, so cleanup does not raise."""
    with tempfile.TemporaryDirectory() as tmp:
        db = Database(Path(tmp) / "data.db")
        db.record_input_event(1_700_000_000, app_name="chrome.exe")
        assert db._conn is not None
    # Reaching here means shutil.rmtree found no open handle.
    assert db._conn is None
