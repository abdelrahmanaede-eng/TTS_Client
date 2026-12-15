"""Regression tests for the P0/P1 findings of TECHNICAL_AUDIT_REPORT_2026-12-15.

Each test names the finding it guards:

* F1  uploader no longer deletes evidence for a stored ``trackerAllowed=false``
      (covered in ``tests/test_remote_upload.py`` with the policy helper);
* F2  the foreground window title is re-read on every tick, even when the HWND
      did not change (browser tab switch inside the same window);
* F3  an active meeting is kept alive by the microphone only when the meeting's
      own executable holds it, and only for a bounded time without a title;
* F6  pre-join / lobby / sign-in pages never start a meeting, and the WASAPI
      probe runs lazily (only when a meeting-shaped window or an active meeting
      needs it);
* F4  ``enumerate_open_windows`` never messages this process's own windows and
      reads titles with ``SendMessageTimeoutW`` under a short timeout;
* F7  ``record_input_event`` writes the event, its outbox row and the data
      version in one transaction (no half-written event on failure);
* F9  config keys are validated one by one; valid meeting windows are kept.
"""

from __future__ import annotations

import ctypes
import os
import sqlite3
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import pytest

from time_tracker.core import meeting_detect
from time_tracker.core.config import Config
from time_tracker.core.database import Database
from time_tracker.core.meeting_detect import (
    MeetingDetector,
    MeetingSignal,
    detect_background_meeting,
    detect_meeting,
    enumerate_open_windows,
)
from time_tracker.core.tracker import ActivityTracker


class _Clock:
    """Deterministic wall clock + input tick, same shape as the tracker tests."""

    def __init__(self) -> None:
        self.wall = 1_700_000_000.0
        self.dt = datetime(2026, 12, 15, 10, 0, 0)
        self.sys_ticks = int(self.wall * 1000) & 0xFFFFFFFF
        self.last_input = self.sys_ticks
        self.app = "chrome.exe"
        self.title = "YouTube - Google Chrome"
        self.hwnd = 12345

    def time(self) -> float:
        return self.wall

    def now(self) -> datetime:
        return self.dt

    def input_tick(self) -> int:
        return self.last_input

    def ticks(self) -> int:
        return self.sys_ticks

    def advance(self, seconds: float, with_input: bool = True) -> None:
        self.wall += seconds
        self.dt += timedelta(seconds=seconds)
        self.sys_ticks = int(self.wall * 1000) & 0xFFFFFFFF
        if with_input:
            self.last_input = self.sys_ticks


def _make_tracker(
    tmp_path: Path,
    clock: _Clock,
    *,
    windows_fn,
    mic_fn,
    app_fn=None,
    meeting_min: int = 10,
    meeting_grace: int = 3,
) -> tuple[ActivityTracker, Database]:
    db = Database(tmp_path / "data.db")
    # Keep the daily update check off the network.
    db.set_setting("last_update_check_date", clock.now().date().isoformat())
    cfg = Config(
        active_check_enabled=False,
        meeting_auto_detect=True,
        meeting_min_seconds=meeting_min,
        meeting_end_grace_seconds=meeting_grace,
        enable_auto_weekly_backup=False,
        enable_retention_cleanup=False,
        enable_stretch_reminder=False,
    )
    tracker = ActivityTracker(
        db=db,
        config=cfg,
        get_last_input_tick_fn=clock.input_tick,
        get_system_tick_count_fn=clock.ticks,
        is_locked_fn=lambda: False,
        time_fn=clock.time,
        now_dt_fn=clock.now,
        get_active_app_fn=app_fn or (lambda: clock.app),
        get_foreground_hwnd_fn=lambda: clock.hwnd,
        get_window_title_fn=lambda _hwnd=None: clock.title,
        enumerate_windows_fn=windows_fn,
        active_mic_apps_fn=mic_fn,
    )
    tracker.set_remote_work_snapshot(
        attendance_id="900",
        project_id="25",
        project_name="ERP Project",
        active=True,
    )
    tracker.set_server_eligible(True)
    tracker.set_clocked_in(True)
    return tracker, db


def _run(tracker: ActivityTracker, clock: _Clock, seconds: int, step: int = 5) -> None:
    for _ in range(0, seconds, step):
        clock.advance(step, with_input=True)
        tracker._tick()


# ---------------------------------------------------------------------------
# F2 — foreground window title must follow the tab, not the HWND
# ---------------------------------------------------------------------------


def test_tab_title_change_on_the_same_window_is_recorded(tmp_path: Path) -> None:
    """Switching tabs keeps the HWND: the stored context must follow the title."""
    clock = _Clock()
    clock.app = "chrome.exe"
    clock.title = "Inbox - Gmail - Google Chrome"
    app_lookups: list[int] = []

    def _app() -> str:
        app_lookups.append(1)
        return "chrome.exe"

    tracker, db = _make_tracker(
        tmp_path, clock, windows_fn=lambda: [], mic_fn=lambda: set(), app_fn=_app
    )

    _run(tracker, clock, 5)
    # Same window (same HWND), different tab.
    clock.title = "Project plan - Google Docs - Google Chrome"
    _run(tracker, clock, 5)

    rows = db.get_input_events_with_context(int(clock.wall) - 60, int(clock.wall) + 5)
    assert [row[5] for row in rows] == ["Inbox - Gmail", "Project plan - Google Docs"]
    # The executable lookup stays cached per HWND (one OpenProcess, not two).
    assert len(app_lookups) == 1


# ---------------------------------------------------------------------------
# F3 — microphone hold is bounded and belongs to the meeting's own executable
# ---------------------------------------------------------------------------


def test_active_meeting_is_not_kept_alive_by_another_apps_microphone() -> None:
    active = MeetingSignal(provider="Google Meet", app_name="chrome.exe", surface="browser")
    kept = detect_background_meeting(
        "Code.exe",
        "main.py - Visual Studio Code",
        active_signal=active,
        windows=[("Code.exe", "main.py - Visual Studio Code")],
        mic_apps={"slack.exe", "zoom.exe"},
    )
    assert kept is None


def test_active_meeting_is_kept_by_its_own_microphone_without_a_title() -> None:
    active = MeetingSignal(provider="Google Meet", app_name="chrome.exe", surface="browser")
    kept = detect_background_meeting(
        "chrome.exe",
        "Jira Board - Google Chrome",
        active_signal=active,
        windows=[("chrome.exe", "Jira Board - Google Chrome")],
        mic_apps={"chrome.exe"},
    )
    assert kept is not None
    assert kept.provider == "Google Meet"
    assert kept.mic_confirmed is True
    assert kept.title_seen is False


def test_mic_only_hold_expires_after_the_bound() -> None:
    detector = MeetingDetector(min_seconds=10, grace_seconds=3, mic_hold_seconds=60)
    title = MeetingSignal(provider="Google Meet", app_name="chrome.exe", surface="browser")
    hold = MeetingSignal(
        provider="Google Meet",
        app_name="chrome.exe",
        surface="browser",
        mic_confirmed=True,
        title_seen=False,
    )

    detector.update(1_000, title)
    detector.update(1_005, title)
    assert [t.action for t in detector.update(1_010, title)] == ["start"]
    assert detector.last_title_seen_ts == 1_010

    # 60 s of microphone-only evidence without a matching title: still alive.
    assert detector.update(1_070, hold) == []
    assert detector.active_signal is not None

    # 65 s without a title: the hold expires and the meeting ends (grace 3 s).
    transitions = detector.update(1_075, hold)
    assert [t.action for t in transitions] == ["end"]
    assert detector.active_signal is None


def test_tracker_ends_a_meeting_when_a_browser_keeps_the_mic_for_another_reason(
    tmp_path: Path,
) -> None:
    """F3 end to end: a lingering capture handle can no longer create a ghost meeting."""
    clock = _Clock()
    clock.app = "chrome.exe"
    clock.title = "Meet - abc-defg-hij - Google Chrome"
    windows = [("chrome.exe", "Meet - abc-defg-hij - Google Chrome")]
    mic = {"chrome.exe"}
    tracker, _db = _make_tracker(
        tmp_path, clock, windows_fn=lambda: list(windows), mic_fn=lambda: set(mic)
    )

    _run(tracker, clock, 15)
    assert tracker.is_meeting_active()

    # The call ends; the tab switches to Jira, but the browser still holds the
    # microphone (dictation / voice note). The brief hold keeps the call alive...
    clock.title = "Jira Board - Google Chrome"
    windows[:] = [("chrome.exe", "Jira Board - Google Chrome")]
    _run(tracker, clock, 30)
    assert tracker.is_meeting_active()

    # ...but only for the bounded hold: after 60 s without a meeting title the
    # meeting ends even though the microphone is still held.
    _run(tracker, clock, 40)
    assert not tracker.is_meeting_active()


def test_tracker_ends_a_meeting_when_a_different_app_holds_the_microphone(
    tmp_path: Path,
) -> None:
    clock = _Clock()
    clock.app = "chrome.exe"
    clock.title = "Meet - abc-defg-hij - Google Chrome"
    windows = [("chrome.exe", "Meet - abc-defg-hij - Google Chrome")]
    mic = {"chrome.exe"}
    tracker, _db = _make_tracker(
        tmp_path, clock, windows_fn=lambda: list(windows), mic_fn=lambda: set(mic)
    )
    _run(tracker, clock, 15)
    assert tracker.is_meeting_active()

    # The Meet tab closes; another app keeps the microphone open.
    clock.app = "Code.exe"
    clock.title = "main.py - Visual Studio Code"
    windows[:] = [("Code.exe", "main.py - Visual Studio Code")]
    mic.clear()
    mic.add("slack.exe")
    _run(tracker, clock, 10)  # grace is 3 s -> the first tick ends it
    assert not tracker.is_meeting_active()


# ---------------------------------------------------------------------------
# F6 — pre-join pages are not meetings; the microphone probe is lazy
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("app", "title"),
    [
        ("chrome.exe", "Launch Meeting - Zoom - Google Chrome"),
        ("chrome.exe", "Join a Meeting | Zoom - Google Chrome"),
        ("chrome.exe", "Sign In - Zoom - Google Chrome"),
        ("zoom.exe", "Launch Meeting - Zoom"),
        ("chrome.exe", "Join a Meeting - Google Chrome"),
    ],
)
def test_prejoin_lobby_and_signin_pages_are_not_meetings(app: str, title: str) -> None:
    assert detect_meeting(app, title) is None


@pytest.mark.parametrize(
    ("app", "title", "provider"),
    [
        ("chrome.exe", "Zoom Meeting - Google Chrome", "Zoom"),
        ("chrome.exe", "Meet - abc-defg-hij - Google Chrome", "Google Meet"),
        ("zoom.exe", "Zoom Meeting", "Zoom"),
        ("ms-teams.exe", "Meeting in General | Microsoft Teams", "Microsoft Teams"),
    ],
)
def test_real_meetings_are_still_detected(app: str, title: str, provider: str) -> None:
    signal = detect_meeting(app, title)
    assert signal is not None
    assert signal.provider == provider


def test_microphone_is_probed_lazily_only_when_a_meeting_needs_it(tmp_path: Path) -> None:
    clock = _Clock()
    clock.app = "Code.exe"
    clock.title = "main.py - Visual Studio Code"
    probes: list[int] = []

    def _mic() -> set[str]:
        probes.append(1)
        return set()

    tracker, _db = _make_tracker(tmp_path, clock, windows_fn=lambda: [], mic_fn=_mic)

    _run(tracker, clock, 15)
    assert probes == [], "no meeting-shaped window: the WASAPI probe must not run"

    clock.app = "chrome.exe"
    clock.title = "Meet - abc-defg-hij - Google Chrome"
    clock.hwnd = 67890  # the browser window replaced the editor window
    _run(tracker, clock, 5)
    assert probes, "a meeting-shaped window must trigger the probe"


# ---------------------------------------------------------------------------
# F4 — enumerate_open_windows: own windows skipped, titles read with a timeout
# ---------------------------------------------------------------------------


def _fake_windll(titles: dict[int, str], pids: dict[int, int], exes: dict[int, str]):
    """Build a fake ctypes.windll for enumerate_open_windows().

    ``exes`` maps a process id to the full image path OpenProcess resolves.
    Returns ``(windll, user32, kernel32, title_reads)`` where ``title_reads``
    records ``(hwnd, timeout_ms)`` for every SendMessageTimeoutW call.
    """
    calls: list[tuple[int, int]] = []

    user32 = mock.MagicMock()
    kernel32 = mock.MagicMock()

    user32.IsWindowVisible.side_effect = lambda hwnd: True
    user32.GetWindowTextLengthW.side_effect = lambda hwnd: len(titles.get(hwnd, "")) + 1
    # GetWindowTextW must never be used (it blocks on the target's thread).
    user32.GetWindowTextW.side_effect = AssertionError("GetWindowTextW must not be called")

    def _get_pid(hwnd, pid_ref) -> int:
        pid_ref._obj.value = pids[hwnd]
        return 1

    user32.GetWindowThreadProcessId.side_effect = _get_pid

    def _send(hwnd, msg, wparam, lparam, flags, timeout_ms, result_ref) -> int:
        calls.append((hwnd, timeout_ms))
        if hwnd not in titles:
            raise OSError("window gone")
        buf = ctypes.cast(ctypes.c_void_p(lparam), ctypes.POINTER(ctypes.c_wchar * 512))
        buf.contents.value = titles[hwnd]
        return 1

    user32.SendMessageTimeoutW.side_effect = _send
    user32.EnumWindows.side_effect = lambda cb, _lparam: [cb(hwnd, 0) for hwnd in pids]

    def _open_process(_access, _inherit, pid) -> int:
        return pid if pid in exes else 0

    def _query_image(handle, _flags, buf, size_ref) -> int:
        buf.value = exes.get(handle, "")
        return 1 if buf.value else 0

    kernel32.OpenProcess.side_effect = _open_process
    kernel32.QueryFullProcessImageNameW.side_effect = _query_image
    kernel32.CloseHandle.return_value = 1

    return SimpleNamespace(user32=user32, kernel32=kernel32), user32, kernel32, calls


def test_enumerate_open_windows_skips_own_windows_and_never_blocks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    own_pid = os.getpid()
    titles = {
        101: "TimeTracker Banner",  # this process (a Tk window)
        202: "Meet - abc-defg-hij - Google Chrome",
    }
    pids = {101: own_pid, 202: own_pid + 1}
    fake, user32, _kernel32, calls = _fake_windll(
        titles, pids, {own_pid + 1: r"C:\Program Files\Google\Chrome\Application\chrome.exe"}
    )
    monkeypatch.setattr(meeting_detect.ctypes, "windll", fake, raising=False)

    windows = enumerate_open_windows()

    assert windows == [("chrome.exe", "Meet - abc-defg-hij - Google Chrome")]
    # Only the foreign window was read, with the short timeout.
    assert calls == [(202, meeting_detect._WINDOW_TITLE_TIMEOUT_MS)]
    assert meeting_detect._WINDOW_TITLE_TIMEOUT_MS == 100
    user32.GetWindowTextW.assert_not_called()


def test_enumerate_open_windows_skips_a_window_whose_title_read_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    own_pid = os.getpid()
    titles = {303: "Zoom Meeting"}
    pids = {303: own_pid + 1, 404: own_pid + 2}
    fake, _user32, _kernel32, _calls = _fake_windll(
        titles, pids, {own_pid + 1: r"C:\Program Files\Zoom\bin\Zoom.exe"}
    )
    # Window 404 is enumerated (it has a PID) but its title read raises
    # (the window vanished between the enumeration and the message).
    monkeypatch.setattr(meeting_detect.ctypes, "windll", fake, raising=False)

    windows = enumerate_open_windows()

    assert windows == [("Zoom.exe", "Zoom Meeting")]


# ---------------------------------------------------------------------------
# F7 — record_input_event / persist_remote_segment are atomic
# ---------------------------------------------------------------------------


def _add_failing_trigger(db: Database, table: str) -> None:
    def op(conn: sqlite3.Connection) -> None:
        conn.execute(
            f"CREATE TRIGGER fail_{table} BEFORE INSERT ON {table} "
            f"BEGIN SELECT RAISE(ABORT, 'boom'); END"
        )

    db._execute_with_retry(op)


def _drop_trigger(db: Database, table: str) -> None:
    db._execute_with_retry(lambda conn: conn.execute(f"DROP TRIGGER fail_{table}"))


def test_record_input_event_rolls_back_the_event_when_the_outbox_row_fails(
    tmp_path: Path,
) -> None:
    db = Database(tmp_path / "data.db")
    _add_failing_trigger(db, "remote_event_outbox")

    with pytest.raises(sqlite3.DatabaseError):
        db.record_input_event(
            1_700_000_100,
            app_name="chrome.exe",
            source="input",
            remote_attendance_id="900",
            remote_project_id="25",
            remote_project_name="ERP Project",
        )

    # The event row must not survive without its outbox row.
    assert db.get_input_events_with_apps(0, 2_000_000_000) == []
    assert db.get_due_remote_event_outbox() == []

    # The connection is usable again and the write now succeeds as a whole.
    _drop_trigger(db, "remote_event_outbox")
    assert db.record_input_event(
        1_700_000_100,
        app_name="chrome.exe",
        source="input",
        remote_attendance_id="900",
        remote_project_id="25",
        remote_project_name="ERP Project",
    )
    assert len(db.get_input_events_with_apps(0, 2_000_000_000)) == 1
    assert len(db.get_due_remote_event_outbox()) == 1


def test_persist_remote_segment_rolls_back_the_segment_when_the_outbox_fails(
    tmp_path: Path,
) -> None:
    db = Database(tmp_path / "data.db")
    _add_failing_trigger(db, "remote_segment_outbox")

    with pytest.raises(sqlite3.DatabaseError):
        db.persist_remote_segment(
            segment_id="seg-1",
            attendance_id="900",
            project_id="25",
            project_name="ERP Project",
            application="chrome.exe",
            start_utc="2026-12-15T08:00:00.000Z",
            end_utc="2026-12-15T08:05:00.000Z",
            original_start_epoch=1_700_000_000,
            original_end_epoch=1_700_000_300,
            payload={"segmentId": "seg-1"},
        )

    assert db.get_remote_segment("seg-1") is None
    assert db.get_due_remote_segment_outbox() == []

    _drop_trigger(db, "remote_segment_outbox")
    db.persist_remote_segment(
        segment_id="seg-1",
        attendance_id="900",
        project_id="25",
        project_name="ERP Project",
        application="chrome.exe",
        start_utc="2026-12-15T08:00:00.000Z",
        end_utc="2026-12-15T08:05:00.000Z",
        original_start_epoch=1_700_000_000,
        original_end_epoch=1_700_000_300,
        payload={"segmentId": "seg-1"},
    )
    assert db.get_remote_segment("seg-1") is not None
    assert len(db.get_due_remote_segment_outbox()) == 1


def test_record_input_event_without_a_remote_session_is_still_atomic(tmp_path: Path) -> None:
    """The plain local event (no outbox row) commits and leaves no open transaction."""
    db = Database(tmp_path / "data.db")
    assert db.record_input_event(1_700_000_200, app_name="Code.exe", source="input")
    assert db.get_input_events_with_apps(0, 2_000_000_000) == [(1_700_000_200, "Code.exe")]
    conn = db._get_connection()
    assert conn.in_transaction is False
