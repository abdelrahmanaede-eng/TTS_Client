"""Repair the permissions of the local TimeTracker data folder.

A build that shipped before the 2026-12-19 fix ran
``icacls <dir> /inheritance:r /grant:r *SID:(OI)(CI)F ... /T`` on
``%LOCALAPPDATA%\\TimeTracker``.  The directory-only ``(OI)(CI)`` flags made
icacls drop the grant for every *file* while still removing its inherited
ACEs, leaving data.db, config.json, the logs and the backups with an empty
DACL.  The next launch then failed with "unable to open database file".

The current build repairs this by itself on startup (``restrict_to_current_user``
grants each file without inheritance flags).  This script does the same repair
on demand, without starting the app:

    py -3.11 scripts\\repair_data_acl.py
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from time_tracker.core import crypto  # noqa: E402
from time_tracker.core.config import get_app_dir  # noqa: E402
from time_tracker.core.database import get_backups_dir  # noqa: E402


def _cleanup_probe_leftovers() -> None:
    """Remove the throw-away probe files created while diagnosing this bug."""
    import shutil

    local_app_data = Path(os.environ.get("LOCALAPPDATA", str(Path.home() / "AppData" / "Local")))
    leftovers = [
        local_app_data / "TimeTracker" / "zz_py_probe.txt",
        local_app_data / "TimeTracker" / "zz_py_probe2.txt",
        local_app_data / "zz_acl_plain",
        ROOT.parent.parent / "acl_probe_tmp",
    ]
    for path in leftovers:
        if not path.exists():
            continue
        try:
            crypto.restrict_to_current_user(path, recursive=True)
            if path.is_dir():
                shutil.rmtree(path, ignore_errors=True)
            else:
                path.unlink()
            print(f"OK  removed leftover probe {path}")
        except OSError as exc:
            print(f"WARN could not remove {path}: {exc}")


def main() -> int:
    targets = [get_app_dir()]
    backups = get_backups_dir()
    if backups.exists() and backups != targets[0]:
        targets.append(backups)

    ok = True
    for folder in targets:
        result = crypto.restrict_to_current_user(folder, recursive=True)
        print(f"{'OK ' if result else 'ERR'} {folder}")
        ok = ok and result

    data_db = get_app_dir() / "data.db"
    try:
        with open(data_db, "rb") as handle:
            handle.read(16)
        print(f"OK  {data_db} is readable")
    except OSError as exc:
        print(f"ERR {data_db} is still not readable: {exc}")
        ok = False
    _cleanup_probe_leftovers()
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
