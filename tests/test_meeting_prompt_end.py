"""A browser meeting ends promptly once its tab is closed.

When the employee closes the meeting tab, the browser lets go of the microphone
and the tab reader answers with no matching tab. That is confirmation the call
is gone: the detector ends the session after a short confirmation window
(``MEETING_ABSENT_CONFIRM_SECONDS``) at the last sighting, instead of waiting the
full ``grace_seconds`` (two minutes) that still applies when the evidence is
ambiguous (microphone held by another tab, reader unavailable, one empty read).
"""

from __future__ import annotations

from datetime import datetime, timedelta

from time_tracker.core.config import Config
from time_tracker.core.database import Database
from time_tracker.core.meeting_detect import (
    MEETING_ABSENT_CONFIRM_SECONDS,
    MeetingDetector,
    MeetingSignal,
    detect_background_meeting_state,
)
from time_tracker.core.tracker import ActivityTracker


BROWSER_MEETING = MeetingSignal(
    provider="Google Meet", app_name="chrome.exe", surface="browser", mic_confirmed=True
)


def _started_detector() -> MeetingDetector:
    detector = MeetingDetector(min_seconds=10, grace_seconds=120)
    assert detector.update(1000, BROWSER_MEETING) == []
    transitions = detector.update(1010, BROWSER_MEETING)
    assert [t.action for t in transitions] == ["start"]
    assert transitions[0].ts == 1000
    return detector


def test_confirmed_absence_is_flagged_only_when_tab_and_mic_are_gone() -> None:
    # Tab closed and microphone released -> confirmed gone.
    signal, absent = detect_background_meeting_state(
        "chrome.exe",
        "Jira Board - Google Chrome",
        active_signal=BROWSER_MEETING,
        windows=[("chrome.exe", "Jira Board - Google Chrome")],
        mic_apps=set(),
        browser_tabs={"chrome.exe": ["Jira Board - Google Chrome"]},
    )
    assert signal is None and absent is True

    # Tab closed but the browser still holds the microphone (another tab is
    # recording): not confirmed, the normal grace applies.
    signal, absent = detect_background_meeting_state(
        "chrome.exe",
        "Jira Board - Google Chrome",
        active_signal=BROWSER_MEETING,
        windows=[("chrome.exe", "Jira Board - Google Chrome")],
        mic_apps={"chrome.exe"},
        browser_tabs={"chrome.exe": ["Jira Board - Google Chrome"]},
    )
    assert signal is None and absent is False

    # Tab reader unavailable: never confirmed from a missing answer.
    signal, absent = detect_background_meeting_state(
        "chrome.exe",
        "Jira Board - Google Chrome",
        active_signal=BROWSER_MEETING,
        windows=[("chrome.exe", "Jira Board - Google Chrome")],
        mic_apps=set(),
        browser_tabs=lambda: None,
    )
    assert signal is None and absent is False

    # Meeting tab still open -> sighting, not absence.
    signal, absent = detect_background_meeting_state(
        "chrome.exe",
        "Jira Board - Google Chrome",
        active_signal=BROWSER_MEETING,
        windows=[("chrome.exe", "Jira Board - Google Chrome")],
        mic_apps=set(),
        browser_tabs={
            "chrome.exe": ["Jira Board - Google Chrome", "Meet - abc-defg-hij - Google Chrome"]
        },
    )
    assert signal is not None and signal.title_seen is True and absent is False


def test_detector_ends_after_short_confirmation_not_full_grace() -> None:
    detector = _started_detector()
    confirm = MEETING_ABSENT_CONFIRM_SECONDS

    # First confirmed-absent tick does not end the meeting yet: the absence
    # must be seen on two consecutive ticks (here a 5 s tick interval).
    assert detector.update(1015, None, confirmed_absent=True) == []
    assert 1010 + confirm == 1020

    transitions = detector.update(1020, None, confirmed_absent=True)
    assert len(transitions) == 1
    assert transitions[0].action == "end"
    # Closed at the last moment the meeting was actually seen, not at the
    # tick that noticed the tab was gone.
    assert transitions[0].ts == 1010
    assert detector.active_signal is None


def test_detector_keeps_full_grace_without_confirmation() -> None:
    detector = _started_detector()

    assert detector.update(1015, None) == []
    assert detector.update(1129, None) == []  # 120s grace measured from last_seen
    transitions = detector.update(1130, None)
    assert [t.action for t in transitions] == ["end"]
    assert transitions[0].ts == 1010


def test_interrupted_absence_restarts_the_short_countdown() -> None:
    detector = _started_detector()
    confirm = MEETING_ABSENT_CONFIRM_SECONDS

    assert detector.update(1015, None, confirmed_absent=True) == []
    # The tab shows up again for one tick: the call is still alive.
    assert detector.update(1020, BROWSER_MEETING) == []
    assert detector.active_signal is not None

    # Gone again: the countdown starts over from the last sighting (1020).
    assert detector.update(1025, None, confirmed_absent=True) == []
    transitions = detector.update(1020 + confirm, None, confirmed_absent=True)
    assert [t.action for t in transitions] == ["end"]
    assert transitions[0].ts == 1020


class Clock:
    def __init__(self) -> None:
        self.wall = 1_700_000_000.0
        self.dt = datetime(2026, 12, 15, 14, 20, 0)
        self.sys_ticks = int(self.wall * 1000) & 0xFFFFFFFF
        self.last_input = self.sys_ticks
        self.app = "chrome.exe"
        self.title = "Meet - abc-defg-hij - Google Chrome"

    def time(self) -> float:
        return self.wall

    def now(self) -> datetime:
        return self.dt

    def input_tick(self) -> int:
        return self.last_input

    def ticks(self) -> int:
        return self.sys_ticks

    def advance(self, seconds: float, with_input: bool = False) -> None:
        self.wall += seconds
        self.dt += timedelta(seconds=seconds)
        self.sys_ticks = int(self.wall * 1000) & 0xFFFFFFFF
        if with_input:
            self.last_input = self.sys_ticks


def _run(tracker: ActivityTracker, clock: Clock, seconds: int, step: int = 5) -> None:
    for _ in range(0, seconds, step):
        clock.advance(step, with_input=True)
        tracker._tick()


def test_tracker_ends_meeting_within_seconds_after_tab_closed(tmp_path) -> None:
    clock = Clock()
    open_windows: list[tuple[str, str]] = [("chrome.exe", "Meet - abc-defg-hij - Google Chrome")]
    mic_apps: set[str] = {"chrome.exe"}
    browser_tabs: dict[str, list[str]] = {
        "chrome.exe": ["Meet - abc-defg-hij - Google Chrome"]
    }
    started: list[tuple[str, int]] = []
    ended: list[int] = []

    db = Database(tmp_path / "prompt_end.db")
    tracker = ActivityTracker(
        db=db,
        config=Config(
            active_check_enabled=False,
            meeting_auto_detect=True,
            meeting_min_seconds=10,
            meeting_end_grace_seconds=120,
        ),
        get_last_input_tick_fn=clock.input_tick,
        get_system_tick_count_fn=clock.ticks,
        is_locked_fn=lambda: False,
        time_fn=clock.time,
        now_dt_fn=clock.now,
        get_active_app_fn=lambda: clock.app,
        get_foreground_hwnd_fn=lambda: None,
        get_window_title_fn=lambda _hwnd=None: clock.title,
        enumerate_windows_fn=lambda: list(open_windows),
        active_mic_apps_fn=lambda: set(mic_apps),
        get_browser_tabs_fn=lambda: {exe: list(names) for exe, names in browser_tabs.items()},
    )
    tracker.set_remote_work_snapshot(
        attendance_id="900",
        project_id="25",
        project_name="ERP Project",
        active=True,
        tracker_allowed=True,
    )
    tracker.set_server_eligible(True)
    tracker.set_clocked_in(True)
    tracker.on_meeting_started = lambda sig, ts: started.append((sig.provider, ts))
    tracker.on_meeting_ended = lambda _sig, ts: ended.append(ts)

    # 1. In the Meet tab: the meeting is recorded.
    _run(tracker, clock, 10, step=5)
    assert len(started) == 1
    assert tracker.is_meeting_active()

    # 2. Switched to another app; the Meet tab is still open in the background.
    clock.app = "Code.exe"
    clock.title = "main.py - Visual Studio Code"
    open_windows[:] = [("Code.exe", "main.py - Visual Studio Code")]
    browser_tabs["chrome.exe"] = ["Jira Board - Google Chrome", "Meet - abc-defg-hij - Google Chrome"]
    _run(tracker, clock, 20, step=5)
    assert tracker.is_meeting_active()
    assert not ended

    # 3. The user closes the meeting tab: the tab list loses it and Chrome
    #    releases the microphone. Within ~10s (two ticks), not the 120s grace,
    #    the meeting is closed and announced.
    last_seen_wall = clock.wall
    mic_apps.clear()
    browser_tabs["chrome.exe"] = ["Jira Board - Google Chrome"]
    _run(tracker, clock, 15, step=5)

    assert not tracker.is_meeting_active()
    assert len(ended) == 1
    # Closed at the last tick the tab was seen (the previous tick), not 120s later.
    assert ended[0] <= int(last_seen_wall) + 1
    assert int(clock.wall) - ended[0] <= MEETING_ABSENT_CONFIRM_SECONDS + 5
    rows = db.get_sessions_between(0, 2_000_000_000)
    meeting_rows = [row for row in rows if row["session_type"] == "meeting"]
    assert meeting_rows and all(row["end_ts"] is not None for row in meeting_rows)
