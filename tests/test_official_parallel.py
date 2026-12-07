"""The Official tab must not pay the sum of three Server round-trips."""

from __future__ import annotations

import time
from datetime import date
from types import SimpleNamespace

from time_tracker.reporting.visualizer import _fetch_official_sources

DELAY = 0.15


class _SlowClient:
    """Every Server read takes DELAY; records what ran and when."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, float]] = []

    def _record(self, name: str) -> None:
        self.calls.append((name, time.monotonic()))
        time.sleep(DELAY)

    def get_tracker_employee_dashboard(self, start: date, end: date) -> SimpleNamespace:
        self._record("dashboard")
        return SimpleNamespace(payload={"days": []}, start=start, end=end)

    def get_tracker_timeline(self, target: date) -> SimpleNamespace:
        self._record("timeline")
        return SimpleNamespace(
            payload={}, segments=(), is_final=True, final_at_utc=None, result_version=1
        )


def test_the_three_reads_overlap_instead_of_stacking() -> None:
    client = _SlowClient()
    started = time.monotonic()
    dashboard, timeline, trend = _fetch_official_sources(client, date(2026, 12, 7))
    elapsed = time.monotonic() - started

    assert dashboard is not None and timeline is not None
    assert trend == []  # the fake client has no per-day rows
    # Three sequential calls would take 3 * DELAY; overlapping must be closer
    # to a single one. A generous ceiling keeps this stable on a loaded CI box.
    assert elapsed < DELAY * 2.5, elapsed
    assert len(client.calls) == 3


def test_a_failing_mandatory_read_still_propagates() -> None:
    class _Boom(_SlowClient):
        def get_tracker_timeline(self, target: date) -> SimpleNamespace:
            raise RuntimeError("server exploded")

    try:
        _fetch_official_sources(_Boom(), date(2026, 12, 7))
    except RuntimeError as exc:
        assert "server exploded" in str(exc)
    else:  # pragma: no cover - the call must raise
        raise AssertionError("expected the timeline failure to propagate")
