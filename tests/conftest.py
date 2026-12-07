"""Shared test setup.

The tracker writes pre-migration copies and weekly backups into
``%USERPROFILE%\\Documents\\TimeTracker\\Backups``. A test run must never touch
that folder: it belongs to the employee, it may be synced to OneDrive, and on a
full drive the copy fails and turns a green check red for no reason in the code.
``TIMETRACKER_BACKUPS_DIR`` points every backup at one temporary directory for
the whole session, so tests that exercise a migration or a weekly backup stay
self-contained.

The second block closes cached SQLite connections before a throw-away directory
is deleted. ``Database`` keeps one connection open (PERF-02: opening one per
operation costs ~12 ms), and Windows refuses to delete a file that is still
open, so ``tempfile.TemporaryDirectory`` cleanup would fail with
``WinError 32`` on every test that points a database at a temporary folder.
"""

from __future__ import annotations

import os
import tempfile

_SESSION_BACKUPS_DIR = tempfile.mkdtemp(prefix="tt-tests-backups-")
os.environ["TIMETRACKER_BACKUPS_DIR"] = _SESSION_BACKUPS_DIR


class _ClosingTemporaryDirectory(tempfile.TemporaryDirectory):
    """A ``TemporaryDirectory`` that releases database handles before deleting.

    Only the cleanup step changes: databases that live inside the directory are
    closed first, then the usual removal runs. A closed database reopens on its
    next operation, so this never changes what a test observes.
    """

    def cleanup(self) -> None:
        try:
            from time_tracker.core.database import close_databases_under

            close_databases_under(self.name)
        except Exception:  # pragma: no cover - never mask the real test failure
            pass
        super().cleanup()


tempfile.TemporaryDirectory = _ClosingTemporaryDirectory  # type: ignore[misc]
