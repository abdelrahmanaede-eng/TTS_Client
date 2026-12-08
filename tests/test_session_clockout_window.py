"""Regression tests — a closed attendance keeps its end.

`clear_active_remote_work_sessions` used to only flip ``is_open``, leaving
``check_out_utc`` NULL. :meth:`Database.get_remote_work_session_windows` skips a
closed session with no end rather than guessing, so **every clock-out erased that
session from the day**. On a real profile, five closed sessions and one open one
produced a single window: the local day read 18 minutes instead of 2 hours, the
Top App was computed over a fragment, and only the Server's floor kept the tray
total honest.

That is why "the data never updated over the day": it was never accumulated.
"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from pathlib import Path

from time_tracker.core.database import SCHEMA_VERSION, Database


def _iso(*args: int) -> str:
    return datetime(*args, tzinfo=timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _epoch(*args: int) -> int:
    return int(datetime(*args, tzinfo=timezone.utc).timestamp())


def _open_session(db: Database, attendance_id: str, check_in: str) -> None:
    db.save_remote_work_session(
        attendance_id=attendance_id,
        project_id="15",
        project_name="ai model",
        check_in_utc=check_in,
        is_open=True,
        tracker_allowed=True,
        source="signalr",
    )


def test_a_closed_session_still_produces_a_window(tmp_path) -> None:
    db = Database(tmp_path / "data.db")
    _open_session(db, "145", _iso(2026, 12, 8, 10, 42))

    db.clear_active_remote_work_sessions(source="signalr")

    windows = db.get_remote_work_session_windows(_epoch(2026, 12, 8, 0, 0), _epoch(2026, 12, 9, 0, 0))
    assert len(windows) == 1, "a closed session must not vanish from the day"
    start, end = windows[0]
    assert start == _epoch(2026, 12, 8, 10, 42)
    assert end > start


def test_the_servers_clock_out_wins_over_now(tmp_path) -> None:
    """The Server knows when the session really ended; "now" is only a fallback."""
    db = Database(tmp_path / "data.db")
    _open_session(db, "145", _iso(2026, 12, 8, 10, 42))

    assert db.set_remote_work_session_checkout("145", _iso(2026, 12, 8, 11, 8)) is True
    # A later "close the open sessions" pass must not overwrite it with now.
    db.clear_active_remote_work_sessions(source="signalr")

    windows = db.get_remote_work_session_windows(_epoch(2026, 12, 8, 0, 0), _epoch(2026, 12, 9, 0, 0))
    assert windows == [(_epoch(2026, 12, 8, 10, 42), _epoch(2026, 12, 8, 11, 8))]


def test_a_reopened_snapshot_does_not_erase_a_stored_clock_out(tmp_path) -> None:
    db = Database(tmp_path / "data.db")
    _open_session(db, "145", _iso(2026, 12, 8, 10, 42))
    db.set_remote_work_session_checkout("145", _iso(2026, 12, 8, 11, 8))

    # A late duplicate snapshot of the same attendance arrives with no end.
    _open_session(db, "145", _iso(2026, 12, 8, 10, 42))

    windows = db.get_remote_work_session_windows(_epoch(2026, 12, 8, 0, 0), _epoch(2026, 12, 9, 0, 0))
    assert windows == [(_epoch(2026, 12, 8, 10, 42), _epoch(2026, 12, 8, 11, 8))]


def test_an_empty_clock_out_is_ignored(tmp_path) -> None:
    db = Database(tmp_path / "data.db")
    _open_session(db, "145", _iso(2026, 12, 8, 10, 42))

    assert db.set_remote_work_session_checkout("145", None) is False
    assert db.set_remote_work_session_checkout("does-not-exist", _iso(2026, 12, 8, 11, 8)) is False


def test_the_migration_repairs_sessions_closed_before_the_fix(tmp_path) -> None:
    """Existing profiles keep their history: the end is recovered, not invented.

    ``last_seen_utc`` was written at the moment of the close, so it is the right
    value for rows that were closed before this fix existed.
    """
    path = tmp_path / "data.db"
    db = Database(path)
    _open_session(db, "145", _iso(2026, 12, 8, 10, 42))
    db.clear_active_remote_work_sessions(source="signalr")

    # Reproduce the old shape: closed, but with no end recorded.
    with sqlite3.connect(path) as conn:
        conn.execute("UPDATE remote_work_sessions SET check_out_utc = NULL")
        conn.execute("UPDATE remote_work_sessions SET last_seen_utc = ?", (_iso(2026, 12, 8, 11, 8),))
        conn.execute("UPDATE schema_version SET version = ?", (SCHEMA_VERSION - 1,))
        conn.commit()

    reopened = Database(path)
    windows = reopened.get_remote_work_session_windows(
        _epoch(2026, 12, 8, 0, 0), _epoch(2026, 12, 9, 0, 0)
    )
    assert windows == [(_epoch(2026, 12, 8, 10, 42), _epoch(2026, 12, 8, 11, 8))]
