"""Regression tests for the P0/P1 findings of TECHNICAL_AUDIT_REPORT_2026-12-15.

Each test names the finding it guards:

* F1  uploader no longer deletes evidence for a stored ``trackerAllowed=false``
      (covered in ``tests/test_remote_upload.py`` with the policy helper);
* F2  the foreground window title is re-read on every tick, even when the HWND
      did not change (browser tab switch inside the same window);
* F3  an active meeting is kept alive by the microphone only when the meeting's
      own executable holds it; a **browser** meeting is kept alive exactly as
      long as its tab exists — visible in the window title or in the background
      tab list read through UI Automation — and ends after ``grace_seconds``
      when the tab is closed/navigated away (even if the browser still holds
      the microphone); a **native** client's microphone hold lasts while it
      holds the microphone, with no time limit;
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
    browser_tabs_fn=None,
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
        # Never touch the real UI Automation reader in a test: the default is a
        # successful scan that sees no browser tabs.
        get_browser_tabs_fn=browser_tabs_fn or (lambda: {}),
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


def test_active_browser_meeting_is_kept_alive_by_its_background_tab() -> None:
    """F3: the meeting tab is still open in the window's tab list."""
    active = MeetingSignal(provider="Google Meet", app_name="chrome.exe", surface="browser")
    kept = detect_background_meeting(
        "chrome.exe",
        "Jira Board - Google Chrome",
        active_signal=active,
        windows=[("chrome.exe", "Jira Board - Google Chrome")],
        mic_apps={"chrome.exe"},
        browser_tabs={
            "chrome.exe": ["Jira Board - Google Chrome", "Meet - abc-defg-hij - Google Meet"]
        },
    )
    assert kept is not None
    assert kept.provider == "Google Meet"
    assert kept.title_seen is True
    assert kept.mic_confirmed is True


def test_browser_meeting_ends_when_the_tab_list_has_no_meeting_tab() -> None:
    """F3: tabs were read and none is the meeting -> no mic-only keep-alive."""
    active = MeetingSignal(provider="Google Meet", app_name="chrome.exe", surface="browser")
    gone = detect_background_meeting(
        "chrome.exe",
        "Jira Board - Google Chrome",
        active_signal=active,
        windows=[("chrome.exe", "Jira Board - Google Chrome")],
        mic_apps={"chrome.exe"},  # the browser still holds the mic (WhatsApp voice note)
        browser_tabs={
            "chrome.exe": ["Jira Board - Google Chrome", "WhatsApp - Google Chrome"]
        },
    )
    assert gone is None


def test_a_tab_of_another_provider_does_not_take_over_the_meeting() -> None:
    """F3: a Zoom tab in the same browser is a different meeting, not this one."""
    active = MeetingSignal(provider="Google Meet", app_name="chrome.exe", surface="browser")
    other = detect_background_meeting(
        "chrome.exe",
        "Jira Board - Google Chrome",
        active_signal=active,
        windows=[("chrome.exe", "Jira Board - Google Chrome")],
        mic_apps={"chrome.exe"},
        browser_tabs={"chrome.exe": ["Zoom Meeting", "Jira Board - Google Chrome"]},
    )
    assert other is None


def test_browser_meeting_falls_back_to_the_bounded_mic_hold_when_tabs_are_unreadable() -> None:
    """F3: reader unavailable (None) -> own-executable mic hold, title_seen=False."""
    active = MeetingSignal(provider="Google Meet", app_name="chrome.exe", surface="browser")
    kept = detect_background_meeting(
        "chrome.exe",
        "Jira Board - Google Chrome",
        active_signal=active,
        windows=[("chrome.exe", "Jira Board - Google Chrome")],
        mic_apps={"chrome.exe"},
        browser_tabs=lambda: None,
    )
    assert kept is not None
    assert kept.provider == "Google Meet"
    assert kept.mic_confirmed is True
    assert kept.title_seen is False

    # No microphone either -> nothing keeps it alive.
    released = detect_background_meeting(
        "chrome.exe",
        "Jira Board - Google Chrome",
        active_signal=active,
        windows=[("chrome.exe", "Jira Board - Google Chrome")],
        mic_apps=set(),
        browser_tabs=lambda: None,
    )
    assert released is None


def test_browser_mic_only_hold_expires_after_the_configured_bound() -> None:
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


def test_browser_mic_fallback_hold_survives_ten_minutes_and_resets_when_the_title_returns() -> None:
    """F3, fallback (tab reader unavailable): a 10-minute screen-share stays alive.

    This is the bounded hold the detector applies to a ``title_seen=False``
    browser signal — the path used only when UI Automation could not read the
    tabs. The hold is 15 minutes from the last matching title, and a title that
    reappears restarts that 15 minutes.
    """
    detector = MeetingDetector(min_seconds=10, grace_seconds=3)
    assert detector.mic_hold_seconds == 900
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

    # 10 minutes of screen-share / tab switch: title hidden, microphone held.
    for ts in range(1_015, 1_615, 5):
        assert detector.update(ts, hold) == [], ts
    assert detector.active_signal is not None

    # The meeting title is visible again -> the hold timer restarts here.
    assert detector.update(1_615, title) == []
    assert detector.last_title_seen_ts == 1_615

    # Another 10 minutes hidden would have expired from the first sighting
    # (1_615 - 1_010 = 605 ... now 2_215 - 1_010 = 1_205 > 900), but the reset
    # keeps it alive: only 600 s have passed since the title reappeared.
    for ts in range(1_620, 2_216, 5):
        assert detector.update(ts, hold) == [], ts
    assert detector.active_signal is not None

    # 15 minutes after the last title (2_515) is still inside the hold...
    for ts in range(2_220, 2_516, 5):
        assert detector.update(ts, hold) == [], ts
    assert detector.active_signal is not None

    # ...and one tick later the hold expires: the meeting ends at last_seen.
    transitions = detector.update(2_520, hold)
    assert [t.action for t in transitions] == ["end"]
    assert transitions[0].ts == 2_515
    assert detector.active_signal is None


def test_browser_mic_fallback_hold_ends_after_fifteen_minutes_without_a_title() -> None:
    detector = MeetingDetector(min_seconds=10, grace_seconds=3)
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

    for ts in range(1_015, 1_916, 5):  # up to 1_915 = 905 s after the title
        transitions = detector.update(ts, hold)
        if ts < 1_915:
            assert transitions == [], ts
            assert detector.active_signal is not None
    # At 1_915 (905 s > 900 s) the hold expires; last_seen was 1_910, so the
    # 3 s grace is already satisfied and the meeting ends on that tick.
    assert [t.action for t in transitions] == ["end"]
    assert transitions[0].ts == 1_910
    assert detector.active_signal is None


def test_native_app_mic_hold_never_expires_and_ends_when_the_mic_is_released() -> None:
    """F3, native client: no time limit while the meeting executable holds the mic."""
    active = MeetingSignal(provider="Zoom", app_name="zoom.exe", surface="app")
    kept = detect_background_meeting(
        "Code.exe",
        "main.py - Visual Studio Code",
        active_signal=active,
        windows=[("Code.exe", "main.py - Visual Studio Code")],
        mic_apps={"zoom.exe"},
    )
    assert kept is not None
    assert kept.surface == "app"
    assert kept.title_seen is False
    assert kept.mic_confirmed is True

    # Microphone released: no title and no capture -> the meeting is over.
    released = detect_background_meeting(
        "Code.exe",
        "main.py - Visual Studio Code",
        active_signal=active,
        windows=[("Code.exe", "main.py - Visual Studio Code")],
        mic_apps=set(),
    )
    assert released is None

    detector = MeetingDetector(min_seconds=10, grace_seconds=3)
    title = MeetingSignal(provider="Zoom", app_name="zoom.exe", surface="app")
    hold = MeetingSignal(
        provider="Zoom", app_name="zoom.exe", surface="app", mic_confirmed=True, title_seen=False
    )
    detector.update(1_000, title)
    detector.update(1_005, title)
    assert [t.action for t in detector.update(1_010, title)] == ["start"]

    # 20 minutes without a matching title, microphone still held by zoom.exe:
    # a native client never expires on time.
    for ts in range(1_015, 2_216, 5):
        assert detector.update(ts, hold) == [], ts
    assert detector.active_signal is not None

    # The microphone is released -> the meeting ends on the very next tick
    # (the 3 s grace is already satisfied at a 5 s tick), closed at last_seen.
    transitions = detector.update(2_220, None)
    assert [t.action for t in transitions] == ["end"]
    assert transitions[0].ts == 2_215
    assert detector.active_signal is None


def test_tracker_keeps_a_minimised_native_meeting_alive_until_the_mic_is_released(
    tmp_path: Path,
) -> None:
    """F3, end to end: zoom.exe minimised / screen-sharing past 15 minutes."""
    clock = _Clock()
    clock.app = "zoom.exe"
    clock.title = "Zoom Meeting"
    windows = [("zoom.exe", "Zoom Meeting")]
    mic = {"zoom.exe"}
    tracker, _db = _make_tracker(
        tmp_path, clock, windows_fn=lambda: list(windows), mic_fn=lambda: set(mic)
    )

    _run(tracker, clock, 15)
    assert tracker.is_meeting_active()

    # The Zoom window is minimised (no title match anywhere); zoom.exe still
    # holds the microphone. 16 minutes later the meeting is still running.
    clock.title = "Zoom Workplace"
    windows[:] = []
    _run(tracker, clock, 960)
    assert tracker.is_meeting_active()

    # The microphone is released -> the meeting ends on the next tick (grace 3 s).
    mic.clear()
    _run(tracker, clock, 5)
    assert not tracker.is_meeting_active()


def test_tracker_keeps_a_browser_meeting_alive_while_its_tab_is_in_the_background(
    tmp_path: Path,
) -> None:
    """F3: the user shares the screen / switches tabs for an hour; the tab is open."""
    clock = _Clock()
    clock.app = "chrome.exe"
    clock.title = "Meet - abc-defg-hij - Google Chrome"
    windows = [("chrome.exe", "Meet - abc-defg-hij - Google Chrome")]
    mic = {"chrome.exe"}
    tabs = {"chrome.exe": ["Meet - abc-defg-hij - Google Chrome"]}
    tracker, _db = _make_tracker(
        tmp_path,
        clock,
        windows_fn=lambda: list(windows),
        mic_fn=lambda: set(mic),
        browser_tabs_fn=lambda: {exe: list(names) for exe, names in tabs.items()},
    )

    _run(tracker, clock, 15)
    assert tracker.is_meeting_active()

    # Another tab becomes the visible one in the same browser window (screen
    # share, checking Jira, ...). The meeting tab is still in the tab list, so
    # the meeting stays alive for as long as it is open — no time limit.
    clock.title = "Jira Board - Google Chrome"
    windows[:] = [("chrome.exe", "Jira Board - Google Chrome")]
    tabs["chrome.exe"] = ["Jira Board - Google Chrome", "Meet - abc-defg-hij - Google Meet"]
    _run(tracker, clock, 3600)
    assert tracker.is_meeting_active()


def test_tracker_ends_a_browser_meeting_as_soon_as_the_meeting_tab_is_gone(
    tmp_path: Path,
) -> None:
    """F3: tab closed / navigated away -> ends after grace even with the mic held."""
    clock = _Clock()
    clock.app = "chrome.exe"
    clock.title = "Meet - abc-defg-hij - Google Chrome"
    windows = [("chrome.exe", "Meet - abc-defg-hij - Google Chrome")]
    mic = {"chrome.exe"}
    tabs = {"chrome.exe": ["Meet - abc-defg-hij - Google Chrome"]}
    ended: list[int] = []
    tracker, _db = _make_tracker(
        tmp_path,
        clock,
        windows_fn=lambda: list(windows),
        mic_fn=lambda: set(mic),
        browser_tabs_fn=lambda: {exe: list(names) for exe, names in tabs.items()},
    )
    tracker.on_meeting_ended = lambda _signal, ts: ended.append(ts)

    _run(tracker, clock, 15)
    assert tracker.is_meeting_active()

    # The meeting tab is closed (or navigated away); the browser still holds
    # the microphone for a WhatsApp voice note in another tab. No 60 s / 900 s
    # hold: the meeting ends on the very next tick (grace 3 s < tick 5 s).
    clock.title = "WhatsApp - Google Chrome"
    windows[:] = [("chrome.exe", "WhatsApp - Google Chrome")]
    tabs["chrome.exe"] = ["WhatsApp - Google Chrome", "Jira Board - Google Chrome"]
    last_seen_wall = int(clock.wall)
    _run(tracker, clock, 5)
    assert not tracker.is_meeting_active()
    assert ended == [last_seen_wall]


def test_tracker_browser_fallback_hold_is_bounded_when_the_tab_reader_is_unavailable(
    tmp_path: Path,
) -> None:
    """F3: without the exact reader, the own-executable mic hold is capped at 15 min."""
    clock = _Clock()
    clock.app = "chrome.exe"
    clock.title = "Meet - abc-defg-hij - Google Chrome"
    windows = [("chrome.exe", "Meet - abc-defg-hij - Google Chrome")]
    mic = {"chrome.exe"}
    tracker, _db = _make_tracker(
        tmp_path,
        clock,
        windows_fn=lambda: list(windows),
        mic_fn=lambda: set(mic),
        browser_tabs_fn=lambda: None,  # UI Automation could not answer
    )

    _run(tracker, clock, 15)
    assert tracker.is_meeting_active()

    # Tab switched, browser still holds the mic, reader unavailable: the
    # bounded fallback keeps the call alive for 10 minutes...
    clock.title = "Jira Board - Google Chrome"
    windows[:] = [("chrome.exe", "Jira Board - Google Chrome")]
    _run(tracker, clock, 600)
    assert tracker.is_meeting_active()

    # ...and ends it once 15 minutes pass without a matching title.
    _run(tracker, clock, 330)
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
        ("chrome.exe", "Waiting for the host — Google Meet - Google Chrome"),
        ("chrome.exe", "Preparing your meeting — Zoom - Google Chrome"),
        ("chrome.exe", "Microsoft Teams — Ready to start - Google Chrome"),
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


# ---------------------------------------------------------------------------
# browser_tabs — the UI Automation reader is lazy, bounded and never raises
# ---------------------------------------------------------------------------

from time_tracker.core import browser_tabs  # noqa: E402

# Saved before the autouse fixture replaces the module attribute, so these
# tests can exercise the real reader's safety paths.
_REAL_GET_BROWSER_TAB_TITLES = browser_tabs.get_browser_tab_titles


def test_browser_tab_reader_is_none_off_windows(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(browser_tabs, "os", SimpleNamespace(name="posix"))
    assert browser_tabs.visible_browser_windows(["chrome.exe"]) == []
    assert browser_tabs._scan(["chrome.exe"]) is None
    assert _REAL_GET_BROWSER_TAB_TITLES(["chrome.exe"]) is None


@pytest.mark.skipif(os.name != "nt", reason="Windows UI Automation")
def test_browser_tab_reader_returns_none_when_com_is_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(browser_tabs, "_ensure_com", lambda: False)
    assert browser_tabs._scan(["chrome.exe"]) is None
    assert _REAL_GET_BROWSER_TAB_TITLES(["chrome.exe"], timeout_seconds=None) is None


@pytest.mark.skipif(os.name != "nt", reason="Windows UI Automation")
def test_browser_tab_reader_returns_empty_mapping_without_browser_windows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(browser_tabs, "_ensure_com", lambda: True)
    monkeypatch.setattr(
        browser_tabs, "visible_browser_windows", lambda executables=None: []
    )
    # A successful scan with no browser windows is {} — distinct from None
    # ("could not read"), which is what selects the bounded fallback.
    assert browser_tabs._scan(["chrome.exe"]) == {}
    assert _REAL_GET_BROWSER_TAB_TITLES(["chrome.exe"], timeout_seconds=None) == {}


@pytest.mark.skipif(os.name != "nt", reason="Windows UI Automation")
def test_browser_tab_reader_times_out_without_blocking_the_caller(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import time as _time

    def _slow(_executables=None):
        _time.sleep(0.6)
        return {"chrome.exe": ["Meet - abc-defg-hij"]}

    monkeypatch.setattr(browser_tabs, "_scan", _slow)
    started = _time.monotonic()
    result = _REAL_GET_BROWSER_TAB_TITLES(["chrome.exe"], timeout_seconds=0.05)
    elapsed = _time.monotonic() - started
    assert result is None
    assert elapsed < 0.4  # the caller was not held for the hung scan
    # Let the daemon worker finish before the next test uses the reader.
    deadline = _time.monotonic() + 2.0
    while browser_tabs._scan_thread is not None and browser_tabs._scan_thread.is_alive():
        if _time.monotonic() > deadline:
            break
        _time.sleep(0.02)
