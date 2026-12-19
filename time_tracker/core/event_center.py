"""In-app Events Center for TimeTracker Desktop.

Every notification the app raises (connection lost, sync failed, auto
clock-out, session closed, ...) is recorded here, so the employee can look
back at what happened and why at any time — the Events Center inside the
"My Day" window.

The store is a small JSON file under the per-user app folder, capped at
``max_events`` entries (oldest dropped first), written atomically and
best-effort: a read-only or locked folder must never stop tracking.
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from time_tracker.core.config import get_app_dir

logger = logging.getLogger(__name__)

#: Severity of an event, used for the icon/colour in the Events Center.
EVENT_LEVELS = ("info", "success", "warning", "error")


def get_events_path() -> Path:
    """Path to the persisted Events Center file (per Windows user)."""
    return get_app_dir() / "events.json"


@dataclass(frozen=True)
class EventRecord:
    """One notification the app raised, kept for the Events Center."""

    id: int
    ts: float
    title: str
    message: str
    level: str = "info"
    kind: str = "general"
    read: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "ts": self.ts,
            "title": self.title,
            "message": self.message,
            "level": self.level,
            "kind": self.kind,
            "read": self.read,
        }

    @classmethod
    def from_dict(cls, raw: Any) -> "EventRecord | None":
        if not isinstance(raw, dict):
            return None
        try:
            level = str(raw.get("level") or "info").strip().lower()
            if level not in EVENT_LEVELS:
                level = "info"
            return cls(
                id=int(raw.get("id") or 0),
                ts=float(raw.get("ts") or 0.0),
                title=str(raw.get("title") or ""),
                message=str(raw.get("message") or ""),
                level=level,
                kind=str(raw.get("kind") or "general"),
                read=bool(raw.get("read", False)),
            )
        except (TypeError, ValueError):
            return None


class EventCenter:
    """Thread-safe, bounded, optionally persisted list of app events.

    ``path=None`` keeps everything in memory only (used by tests and by bare
    instances that never went through ``TrayApp.__init__``).
    """

    def __init__(
        self,
        path: Path | None = None,
        max_events: int = 200,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._path = Path(path) if path is not None else None
        self._max_events = max(1, int(max_events))
        self._clock = clock
        self._lock = threading.RLock()
        self._events: list[EventRecord] = []
        self._next_id = 1
        if self._path is not None:
            self._load()

    # ── persistence ────────────────────────────────────────────────
    def _load(self) -> None:
        path = self._path
        if path is None or not path.is_file():
            return
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            logger.debug("Could not read the events file %s: %s", path, exc)
            return
        items = raw.get("events") if isinstance(raw, dict) else None
        if not isinstance(items, list):
            return
        loaded: list[EventRecord] = []
        for item in items:
            record = EventRecord.from_dict(item)
            if record is not None:
                loaded.append(record)
        loaded = loaded[-self._max_events :]
        with self._lock:
            self._events = loaded
            highest = max((e.id for e in loaded), default=0)
            try:
                stored_next = int(raw.get("next_id") or 0)
            except (TypeError, ValueError):
                stored_next = 0
            self._next_id = max(stored_next, highest + 1, 1)

    def _save(self) -> None:
        path = self._path
        if path is None:
            return
        payload = {
            "version": 1,
            "next_id": self._next_id,
            "events": [e.to_dict() for e in self._events],
        }
        tmp = path.with_name(path.name + ".tmp")
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
            os.replace(tmp, path)
        except OSError as exc:
            logger.debug("Could not persist the events file %s: %s", path, exc)
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass

    # ── public API ─────────────────────────────────────────────────
    def add(
        self,
        title: str,
        message: str,
        *,
        level: str = "info",
        kind: str = "general",
    ) -> EventRecord:
        """Append one event and return it (oldest dropped beyond the cap)."""
        clean_level = str(level or "info").strip().lower()
        if clean_level not in EVENT_LEVELS:
            clean_level = "info"
        with self._lock:
            record = EventRecord(
                id=self._next_id,
                ts=float(self._clock()),
                title=str(title or ""),
                message=str(message or ""),
                level=clean_level,
                kind=str(kind or "general"),
                read=False,
            )
            self._next_id += 1
            self._events.append(record)
            if len(self._events) > self._max_events:
                self._events = self._events[-self._max_events :]
            self._save()
            return record

    def recent(self, limit: int | None = 20) -> list[EventRecord]:
        """Newest-first events; ``limit=None`` returns all of them."""
        with self._lock:
            items = list(reversed(self._events))
        if limit is None:
            return items
        return items[: max(0, int(limit))]

    def as_dicts(self, limit: int | None = 20) -> list[dict[str, Any]]:
        return [e.to_dict() for e in self.recent(limit)]

    def unread_count(self) -> int:
        with self._lock:
            return sum(1 for e in self._events if not e.read)

    def mark_all_read(self) -> None:
        with self._lock:
            if not any(not e.read for e in self._events):
                return
            self._events = [
                EventRecord(
                    id=e.id, ts=e.ts, title=e.title, message=e.message,
                    level=e.level, kind=e.kind, read=True,
                )
                for e in self._events
            ]
            self._save()

    def clear(self) -> None:
        with self._lock:
            self._events = []
            self._save()

    def __len__(self) -> int:
        with self._lock:
            return len(self._events)
