"""Shared test setup.

The tracker writes pre-migration copies and weekly backups into
``%USERPROFILE%\\Documents\\TimeTracker\\Backups``. A test run must never touch
that folder: it belongs to the employee, it may be synced to OneDrive, and on a
full drive the copy fails and turns a green check red for no reason in the code.
``TIMETRACKER_BACKUPS_DIR`` points every backup at one temporary directory for
the whole session, so tests that exercise a migration or a weekly backup stay
self-contained.
"""

from __future__ import annotations

import os
import tempfile

_SESSION_BACKUPS_DIR = tempfile.mkdtemp(prefix="tt-tests-backups-")
os.environ["TIMETRACKER_BACKUPS_DIR"] = _SESSION_BACKUPS_DIR
