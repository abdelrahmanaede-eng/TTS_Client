"""Smart meeting detection and browser-tab context.

Two behaviours are covered here:

* the pure classifier (``meeting_detect``) — what counts as a meeting and what
  the stored label looks like;
* the tracker wiring — a detected meeting becomes a local ``meeting`` session
  with the provider in its note, and it is closed when the meeting disappears.

Nothing in this feature is uploaded: the Server payload still carries the
executable name only.
"""

from __future__ import annotations

from datetime import datetime, timedelta

import pytest

from time_tracker.core.calculator import AppUsageItem, calculate_app_usage
from time_tracker.core.config import Config
from time_tracker.core.database import Database
from time_tracker.core.meeting_detect import (
    MeetingDetector,
    context_label,
    detect_meeting,
    normalize_page_title,
    split_browser_title,
)
from time_tracker.core.tracker import ActivityTracker


# ---------------------------------------------------------------------------
# Browser title handling
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("title", "page", "browser"),
    [
        ("YouTube - Google Chrome", "YouTube", "Google Chrome"),
        ("Inbox (3) - Gmail - Google Chrome", "Inbox (3) - Gmail", "Google Chrome"),
        ("Docs and 2 more pages - Google Chrome", "Docs", "Google Chrome"),
        ("Jira — Mozilla Firefox", "Jira", "Mozilla Firefox"),
        ("Pull request - Microsoft Edge", "Pull request", "Microsoft Edge"),
        ("Zoom Meeting - Brave", "Zoom Meeting", "Brave"),
        ("Untitled", "Untitled", ""),
        ("", "", ""),
    ],
)
def test_split_browser_title(title: str, page: str, browser: str) -> None:
    assert split_browser_title(title) == (page, browser)


def test_page_title_is_short_and_clean() -> None:
    assert normalize_page_title("   (5)   Quarterly   report  ") == "Quarterly report"
    assert normalize_page_title("New Tab") == ""
    assert normalize_page_title("") == ""


def test_page_title_is_capped() -> None:
    label = normalize_page_title("x" * 500)
    assert len(label) <= 80
    assert label.endswith("…")


# ---------------------------------------------------------------------------
# Classification
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("app", "title", "provider", "surface"),
    [
        # Google Meet tab: the title is "Meet - <code>" / "Meet - <name>".
        ("chrome.exe", "Meet - abc-defg-hij - Google Chrome", "Google Meet", "browser"),
        ("chrome.exe", "Meet - Weekly sync - Google Chrome", "Google Meet", "browser"),
        ("chrome.exe", "Google Meet - Google Chrome", "Google Meet", "browser"),
        # Zoom web client and the native Zoom meeting window.
        ("chrome.exe", "Zoom Meeting - Google Chrome", "Zoom", "browser"),
        ("zoom.exe", "Zoom Meeting", "Zoom", "app"),
        ("zoom.exe", "Weekly sync - Zoom Meeting", "Zoom", "app"),
        # Teams web + desktop: a meeting word is required.
        ("chrome.exe", "Meeting | Microsoft Teams - Google Chrome", "Microsoft Teams", "browser"),
        ("ms-teams.exe", "Meeting in General | Microsoft Teams", "Microsoft Teams", "app"),
        # Webex and Jitsi.
        ("chrome.exe", "Webex Meeting - Google Chrome", "Webex", "browser"),
        ("chrome.exe", "Jitsi Meet - Google Chrome", "Jitsi Meet", "browser"),
        # Tencent Meeting.
        ("wemeetapp.exe", "腾讯会议", "Tencent Meeting", "app"),
    ],
)
def test_meeting_is_detected(app: str, title: str, provider: str, surface: str) -> None:
    signal = detect_meeting(app, title)
    assert signal is not None
    assert signal.provider == provider
    assert signal.surface == surface
    assert signal.app_name == app


@pytest.mark.parametrize(
    ("app", "title"),
    [
        # Ordinary browsing is not a meeting.
        ("chrome.exe", "YouTube - Google Chrome",),
        ("chrome.exe", "How to schedule a Zoom meeting - Google Chrome",),
        # The Teams shell and a meeting *chat* are not a meeting.
        ("ms-teams.exe", "Chat | Microsoft Teams",),
        ("ms-teams.exe", "Meeting chat | Microsoft Teams",),
        ("chrome.exe", "Microsoft Teams - Google Chrome",),
        # Zoom's home window is not a meeting.
        ("zoom.exe", "Zoom Workplace",),
        # "Meet the team" is a page, not Google Meet.
        ("chrome.exe", "Meet the team - Acme - Google Chrome",),
        # Unknown / idle surfaces never match.
        ("Unknown", "Zoom Meeting",),
        ("Idle / System", "Zoom Meeting",),
        ("", ""),
    ],
)
def test_non_meetings_are_ignored(app: str, title: str) -> None:
    assert detect_meeting(app, title) is None


def test_context_label_keeps_the_tab_and_hides_native_titles() -> None:
    # A browser keeps its page title, so "chrome.exe" is no longer opaque.
    assert context_label("chrome.exe", "YouTube - Google Chrome") == "YouTube"
    # A meeting always reports its provider, whichever surface it runs on.
    assert context_label("chrome.exe", "Meet - abc-defg-hij - Google Chrome") == "Google Meet"
    assert context_label("zoom.exe", "Zoom Meeting") == "Zoom"
    # A native app that is not in a meeting stores nothing at all.
    assert context_label("notepad.exe", "untitled - Notepad") == ""
    assert context_label("excel.exe", "Budget.xlsx - Excel") == ""


# ---------------------------------------------------------------------------
# State machine
# ---------------------------------------------------------------------------


def _signal(app: str = "chrome.exe", title: str = "Meet - abc-defg-hij - Google Chrome"):
    signal = detect_meeting(app, title)
    assert signal is not None
    return signal


def test_meeting_is_recorded_only_after_the_minimum() -> None:
    detector = MeetingDetector(min_seconds=60, grace_seconds=120)
    signal = _signal()

    assert detector.update(1_000, signal) == []
    assert detector.update(1_030, signal) == []
    # Backdated to the first observation: no minute of the meeting is lost.
    transitions = detector.update(1_060, signal)
    assert [t.action for t in transitions] == ["start"]
    assert transitions[0].ts == 1_000
    assert transitions[0].signal is not None


def test_a_glance_is_not_a_meeting() -> None:
    detector = MeetingDetector(min_seconds=60, grace_seconds=120)
    signal = _signal()
    detector.update(1_000, signal)
    detector.update(1_010, None)
    assert detector.active_signal is None


def test_an_open_microphone_records_the_meeting_at_once() -> None:
    """A title plus a live microphone is proof of the call: one tick, no wait."""
    from time_tracker.core.meeting_detect import MeetingSignal

    detector = MeetingDetector(min_seconds=10, grace_seconds=10)
    signal = MeetingSignal(
        provider="Google Meet", app_name="chrome.exe", surface="browser", mic_confirmed=True
    )

    assert detector.update(1_000, signal) == []
    # The microphone evidence is confirmed on the next tick, and the session is
    # still backdated to the moment the call was first seen.
    transitions = detector.update(1_005, signal)
    assert [t.action for t in transitions] == ["start"]
    assert transitions[0].ts == 1_000


def test_a_title_without_the_microphone_still_waits_the_full_minimum() -> None:
    from time_tracker.core.meeting_detect import MeetingSignal

    detector = MeetingDetector(min_seconds=10, grace_seconds=10)
    signal = MeetingSignal(provider="Google Meet", app_name="chrome.exe", surface="browser")

    detector.update(1_000, signal)
    assert detector.update(1_005, signal) == []
    assert detector.active_signal is None
    assert [t.action for t in detector.update(1_010, signal)] == ["start"]


def test_the_microphone_reading_is_sticky_across_ticks() -> None:
    """One empty registry read must not restart the countdown."""
    from time_tracker.core.meeting_detect import MeetingSignal

    detector = MeetingDetector(min_seconds=60, grace_seconds=120, mic_min_seconds=30)
    with_mic = MeetingSignal(
        provider="Google Meet", app_name="chrome.exe", surface="browser", mic_confirmed=True
    )
    without_mic = MeetingSignal(
        provider="Google Meet", app_name="chrome.exe", surface="browser", mic_confirmed=False
    )

    detector.update(1_000, with_mic)
    detector.update(1_005, without_mic)
    transitions = detector.update(1_030, without_mic)
    assert [t.action for t in transitions] == ["start"]
    assert transitions[0].ts == 1_000


def test_detect_background_meeting_reports_the_microphone_evidence() -> None:
    from time_tracker.core.meeting_detect import detect_background_meeting

    held = detect_background_meeting(
        "chrome.exe",
        "Meet - abc-defg-hij - Google Chrome",
        windows=[],
        mic_apps={"chrome.exe"},
    )
    assert held is not None
    assert held.mic_confirmed is True

    quiet = detect_background_meeting(
        "chrome.exe",
        "Meet - abc-defg-hij - Google Chrome",
        windows=[],
        mic_apps=set(),
    )
    assert quiet is not None
    assert quiet.mic_confirmed is False


def test_the_meet_landing_page_is_not_a_meeting_on_its_own() -> None:
    """``meet.google.com`` open in a background tab is not a call."""
    from time_tracker.core.meeting_detect import detect_background_meeting

    assert (
        detect_background_meeting(
            "chrome.exe",
            "Google Meet - Google Chrome",
            windows=[("chrome.exe", "Google Meet - Google Chrome")],
            mic_apps=set(),
        )
        is None
    )
    # ...but the same page with the microphone open is a call whose code is
    # simply not in the title.
    held = detect_background_meeting(
        "chrome.exe",
        "Google Meet - Google Chrome",
        windows=[],
        mic_apps={"chrome.exe"},
    )
    assert held is not None
    assert held.provider == "Google Meet"
    assert held.mic_confirmed is True


def test_a_landing_page_window_never_hides_a_real_meeting() -> None:
    from time_tracker.core.meeting_detect import detect_background_meeting

    found = detect_background_meeting(
        "Code.exe",
        "main.py - Visual Studio Code",
        windows=[
            ("chrome.exe", "Google Meet - Google Chrome"),
            ("chrome.exe", "Meet - abc-defg-hij - Google Chrome"),
        ],
        mic_apps=set(),
    )
    assert found is not None
    assert found.provider == "Google Meet"
    assert found.weak is False


def test_alt_tab_does_not_split_the_meeting() -> None:
    detector = MeetingDetector(min_seconds=60, grace_seconds=120)
    signal = _signal()
    detector.update(1_000, signal)
    detector.update(1_060, signal)
    assert detector.active_signal is not None

    # Away for 30 s, back again: still one meeting.
    assert detector.update(1_090, None) == []
    assert detector.update(1_120, signal) == []
    assert detector.active_signal is not None


def test_meeting_ends_after_the_grace_and_at_the_last_seen_moment() -> None:
    detector = MeetingDetector(min_seconds=60, grace_seconds=120)
    signal = _signal()
    detector.update(1_000, signal)
    detector.update(1_060, signal)
    detector.update(1_500, signal)  # last time the meeting was on screen

    assert detector.update(1_560, None) == []
    transitions = detector.update(1_620, None)
    assert [t.action for t in transitions] == ["end"]
    assert transitions[0].ts == 1_500


def test_a_different_provider_does_not_start_a_second_meeting() -> None:
    detector = MeetingDetector(min_seconds=60, grace_seconds=120)
    detector.update(1_000, _signal())
    detector.update(1_060, _signal())
    assert detector.active_signal is not None

    zoom = _signal("zoom.exe", "Zoom Meeting")
    assert detector.update(1_120, zoom) == []
    assert detector.active_signal is not None
    assert detector.active_signal.provider == "Google Meet"


def test_reset_forgets_everything_without_a_transition() -> None:
    detector = MeetingDetector(min_seconds=60, grace_seconds=120)
    detector.update(1_000, _signal())
    detector.update(1_060, _signal())
    detector.reset()
    assert detector.active_signal is None
    assert detector.last_seen_ts == 0


# ---------------------------------------------------------------------------
# App usage shows the tab, not just the executable
# ---------------------------------------------------------------------------


def test_app_usage_splits_a_browser_by_tab() -> None:
    base = 1_000_000
    records = [
        (base, "chrome.exe", "input", None, None, "YouTube"),
        (base + 300, "chrome.exe", "input", None, None, "YouTube"),
        (base + 600, "chrome.exe", "input", None, None, "Google Meet"),
    ]
    usage = calculate_app_usage(
        records, grace_seconds=180, is_live=True, now_ts=base + 900
    )
    labels = {item.label: item.active_seconds for item in usage}
    assert labels == {"chrome.exe · YouTube": 360, "chrome.exe · Google Meet": 180}
    assert all(item.app_name == "chrome.exe" for item in usage)


def test_app_usage_without_context_is_unchanged() -> None:
    base = 1_000_000
    usage = calculate_app_usage([(base, "excel.exe"), (base + 120, "excel.exe")], grace_seconds=180)
    assert [item.label for item in usage] == ["excel.exe"]


# ---------------------------------------------------------------------------
# Persistence
# ---------------------------------------------------------------------------


def test_context_round_trips_and_never_reaches_the_server_payload(tmp_path) -> None:
    db = Database(tmp_path / "data.db")
    db.record_input_event(
        1_000,
        app_name="chrome.exe",
        context="YouTube",
        remote_attendance_id="42",
    )
    rows = db.get_input_events_with_context(999, 1_001)
    assert rows == [(1_000, "chrome.exe", "input", None, None, "YouTube")]

    # The five-element contract of the older reader is untouched.
    assert len(db.get_input_events_with_details(999, 1_001)[0]) == 5

    # The upload payload carries the executable and the timestamp only.
    outbox = db.get_due_remote_event_outbox(limit=10, ignore_backoff=True)
    assert outbox, "the attributed event must be queued for upload"
    for event in outbox:
        assert "YouTube" not in event["payload_json"]
        assert '"app":"chrome.exe"' in event["payload_json"]


# ---------------------------------------------------------------------------
# Tracker wiring
# ---------------------------------------------------------------------------


class Clock:
    def __init__(self) -> None:
        self.wall = 1_700_000_000.0
        self.dt = datetime(2026, 12, 6, 10, 0, 0)
        self.sys_ticks = int(self.wall * 1000) & 0xFFFFFFFF
        self.last_input = self.sys_ticks
        self.app = "chrome.exe"
        self.title = "YouTube - Google Chrome"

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


def _tracker(tmp_path, clock: Clock) -> tuple[ActivityTracker, Database]:
    db = Database(tmp_path / "data.db")
    db.set_setting("last_update_check_date", clock.now().date().isoformat())
    tracker = ActivityTracker(
        db=db,
        config=Config(active_check_enabled=False, meeting_min_seconds=60, meeting_end_grace_seconds=120),
        get_last_input_tick_fn=clock.input_tick,
        get_system_tick_count_fn=clock.ticks,
        is_locked_fn=lambda: False,
        time_fn=clock.time,
        now_dt_fn=clock.now,
        get_active_app_fn=lambda: clock.app,
        get_foreground_hwnd_fn=lambda: None,
        get_window_title_fn=lambda _hwnd: clock.title,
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
    return tracker, db


def _run(tracker: ActivityTracker, clock: Clock, seconds: int, step: int = 5) -> None:
    for _ in range(0, seconds, step):
        clock.advance(step, with_input=True)
        tracker._tick()


def test_tracker_records_the_meeting_with_its_provider(tmp_path) -> None:
    clock = Clock()
    clock.app = "chrome.exe"
    clock.title = "Meet - abc-defg-hij - Google Chrome"
    tracker, db = _tracker(tmp_path, clock)

    _run(tracker, clock, 70)

    session = db.get_open_session("meeting")
    assert session is not None
    assert session["source"] == "auto"
    assert session["note"] == "Meeting · Google Meet on chrome.exe"
    assert tracker.current_status == "In Meeting"


def test_tracker_closes_the_meeting_when_it_disappears(tmp_path) -> None:
    clock = Clock()
    clock.app = "zoom.exe"
    clock.title = "Zoom Meeting"
    tracker, db = _tracker(tmp_path, clock)

    _run(tracker, clock, 70)
    assert db.get_open_session("meeting") is not None

    clock.app = "excel.exe"
    clock.title = "Budget.xlsx - Excel"
    _run(tracker, clock, 130)

    assert db.get_open_session("meeting") is None
    sessions = db.get_sessions_between(0, 2_000_000_000)
    meetings = [s for s in sessions if s["session_type"] == "meeting"]
    assert len(meetings) == 1
    assert meetings[0]["note"] == "Meeting · Zoom on zoom.exe"


def test_no_meeting_is_recorded_while_paused(tmp_path) -> None:
    clock = Clock()
    clock.app = "zoom.exe"
    clock.title = "Zoom Meeting"
    tracker, db = _tracker(tmp_path, clock)
    tracker.toggle_pause(30)

    _run(tracker, clock, 120)

    assert db.get_open_session("meeting") is None


def test_no_meeting_is_recorded_without_an_authorised_session(tmp_path) -> None:
    clock = Clock()
    clock.app = "zoom.exe"
    clock.title = "Zoom Meeting"
    tracker, db = _tracker(tmp_path, clock)
    # The Server withdraws eligibility: nothing may be observed or recorded.
    tracker.set_server_eligible(False)

    _run(tracker, clock, 120)

    assert db.get_open_session("meeting") is None


def test_a_lost_session_closes_the_meeting_without_saying_it_ended(tmp_path) -> None:
    """The Server clocked the session out mid-call: no "meeting ended" prompt.

    Seen on 2026-12-13: the Server closed session 174 with
    ``reason=employeeClockOut`` and handed the same 174 back seven seconds
    later. The stored meeting was closed (correct — no unauthorised minute is
    credited) but the employee, still sitting in the call, was asked which
    project to return to. Losing capture permission is not the call ending.
    """
    clock = Clock()
    clock.app = "chrome.exe"
    clock.title = "Meet - sbk-xxav-xru - Google Chrome"
    tracker, db = _tracker(tmp_path, clock)
    started: list[int] = []
    ended: list[int] = []
    tracker.on_meeting_started = lambda _sig, ts: started.append(ts)
    tracker.on_meeting_ended = lambda _sig, ts: ended.append(ts)

    _run(tracker, clock, 70)
    assert db.get_open_session("meeting") is not None
    assert len(started) == 1

    # The Server drops the session; the call itself is untouched.
    tracker.set_remote_work_snapshot(
        attendance_id=None,
        project_id=None,
        project_name=None,
        active=False,
    )
    tracker.set_server_eligible(False)
    _run(tracker, clock, 10)

    assert db.get_open_session("meeting") is None, "no minute is credited while unauthorised"
    assert ended == [], "the call did not end, so nothing may be announced"


def test_a_lost_session_does_not_stop_the_meeting_from_resuming(tmp_path) -> None:
    clock = Clock()
    clock.app = "chrome.exe"
    clock.title = "Meet - sbk-xxav-xru - Google Chrome"
    tracker, db = _tracker(tmp_path, clock)
    ended: list[int] = []
    tracker.on_meeting_ended = lambda _sig, ts: ended.append(ts)

    _run(tracker, clock, 70)
    assert db.get_open_session("meeting") is not None

    tracker.set_server_eligible(False)
    _run(tracker, clock, 10)
    assert db.get_open_session("meeting") is None

    # The session comes back (the Server's seven-second bounce).
    tracker.set_server_eligible(True)
    tracker.set_remote_work_snapshot(
        attendance_id="900",
        project_id="25",
        project_name="ERP Project",
        active=True,
        tracker_allowed=True,
    )
    _run(tracker, clock, 70)

    assert db.get_open_session("meeting") is not None, "the same call is still running"
    assert ended == []


def test_browser_events_carry_the_tab_label(tmp_path) -> None:
    clock = Clock()
    clock.app = "chrome.exe"
    clock.title = "Quarterly report - Google Docs - Google Chrome"
    tracker, db = _tracker(tmp_path, clock)

    _run(tracker, clock, 20)

    rows = db.get_input_events_with_context(0, 2_000_000_000)
    assert rows, "expected recorded activity"
    # Decision 75: the page title itself is stored, browser name stripped.
    assert all(row[5] == "Quarterly report - Google Docs" for row in rows)

    # The tray summary names the tab, not only the executable.
    tracker._today_app_usage = [
        AppUsageItem(
            app_name="chrome.exe",
            active_seconds=600,
            active_hours=0.17,
            formatted="10m",
            percentage=100.0,
            context="Google Docs",
        )
    ]
    assert tracker.top_app_formatted == "chrome.exe · Google Docs (10m)"


def test_tab_context_can_be_switched_off(tmp_path) -> None:
    clock = Clock()
    clock.app = "chrome.exe"
    clock.title = "Quarterly report - Google Chrome"
    tracker, db = _tracker(tmp_path, clock)
    tracker.set_config(
        Config(
            active_check_enabled=False,
            enable_window_context=False,
            meeting_auto_detect=False,
        )
    )

    _run(tracker, clock, 20)

    rows = db.get_input_events_with_context(0, 2_000_000_000)
    assert rows
    assert all(row[5] == "" for row in rows)


def test_expanded_meeting_providers() -> None:
    from time_tracker.core.meeting_detect import detect_meeting

    assert detect_meeting("discord.exe", "Voice Connected - General").provider == "Discord"
    assert detect_meeting("slack.exe", "Huddle - #engineering").provider == "Slack"
    assert detect_meeting("skype.exe", "Call with Ahmed").provider == "Skype"
    assert detect_meeting("amazonchime.exe", "Amazon Chime: Meeting").provider == "Amazon Chime"
    assert detect_meeting("chrome.exe", "Daily Sync | Whereby - Google Chrome").provider == "Whereby"
    assert detect_meeting("msedge.exe", "Huddle - Slack - Microsoft Edge").provider == "Slack"


def test_background_meeting_detected_during_alt_tab_and_mic_usage() -> None:
    from time_tracker.core.meeting_detect import MeetingSignal, detect_background_meeting

    # User alt-tabbed to VS Code while Google Meet is open in another window
    sig = detect_background_meeting(
        "Code.exe",
        "tracker.py - Visual Studio Code",
        windows=[("chrome.exe", "Meet - abc-defg-hij - Google Chrome"), ("Code.exe", "tracker.py")],
        mic_apps=set(),
    )
    assert sig is not None
    assert sig.provider == "Google Meet"

    # User switched Chrome tab while still holding the mic in an active meeting;
    # the Meet tab is still open in the background of the same window (audit F3:
    # the tab list, read through UI Automation, is what keeps the call alive).
    kept = detect_background_meeting(
        "chrome.exe",
        "Jira Board - Google Chrome",
        active_signal=MeetingSignal(provider="Google Meet", app_name="chrome.exe", surface="browser"),
        windows=[("chrome.exe", "Jira Board - Google Chrome")],
        mic_apps={"chrome.exe"},
        browser_tabs={
            "chrome.exe": ["Jira Board - Google Chrome", "Meet - abc-defg-hij - Google Chrome"]
        },
    )
    assert kept is not None
    assert kept.provider == "Google Meet"
    assert kept.title_seen is True

    # The Meet tab is closed: the microphone held for another tab no longer
    # keeps the meeting alive -> None (ends after grace).
    closed = detect_background_meeting(
        "chrome.exe",
        "Jira Board - Google Chrome",
        active_signal=MeetingSignal(provider="Google Meet", app_name="chrome.exe", surface="browser"),
        windows=[("chrome.exe", "Jira Board - Google Chrome")],
        mic_apps={"chrome.exe"},
        browser_tabs={"chrome.exe": ["Jira Board - Google Chrome", "WhatsApp - Google Chrome"]},
    )
    assert closed is None

    # Mic released but the Meet tab is still open -> still a sighting
    tab_only = detect_background_meeting(
        "chrome.exe",
        "Jira Board - Google Chrome",
        active_signal=MeetingSignal(provider="Google Meet", app_name="chrome.exe", surface="browser"),
        windows=[("chrome.exe", "Jira Board - Google Chrome")],
        mic_apps=set(),
        browser_tabs={
            "chrome.exe": ["Jira Board - Google Chrome", "Meet - abc-defg-hij - Google Chrome"]
        },
    )
    # The tab is still there even without the mic: a matching tab is a title
    # sighting, exactly like a visible meeting window.
    assert tab_only is not None and tab_only.title_seen is True


def test_tracker_keeps_meeting_alive_during_screen_share_and_fires_callbacks(tmp_path) -> None:
    from time_tracker.core.database import Database
    from time_tracker.core.tracker import ActivityTracker

    clock = Clock()
    clock.app = "chrome.exe"
    clock.title = "Meet - abc-defg-hij - Google Chrome"

    open_windows: list[tuple[str, str]] = [("chrome.exe", "Meet - abc-defg-hij - Google Chrome")]
    mic_apps: set[str] = {"chrome.exe"}
    browser_tabs: dict[str, list[str]] = {
        "chrome.exe": ["Meet - abc-defg-hij - Google Chrome"]
    }
    started_events: list[tuple[str, int]] = []
    ended_events: list[int] = []

    db = Database(tmp_path / "bg_meeting.db")
    cfg = Config(
        active_check_enabled=False,
        meeting_auto_detect=True,
        meeting_min_seconds=10,
        meeting_end_grace_seconds=15,
    )
    tracker = ActivityTracker(
        db=db,
        config=cfg,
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
        tracker_allowed=False,  # Even when trackerAllowed=False, remote projects now track!
    )
    tracker.set_server_eligible(True)
    tracker.set_clocked_in(True)
    tracker.on_meeting_started = lambda sig, ts: started_events.append((sig.provider, ts))
    tracker.on_meeting_ended = lambda _sig, ts: ended_events.append(ts)

    # 1. Stay in Meet for 15s -> meeting starts
    _run(tracker, clock, 15, step=5)
    assert len(started_events) == 1
    assert started_events[0][0] == "Google Meet"
    assert tracker.is_meeting_active()

    # 2. User switches to VS Code to share screen; Chrome's visible tab is no
    #    longer Meet, but the Meet tab is still open in the background (tab list)
    clock.app = "Code.exe"
    clock.title = "main.py - Visual Studio Code"
    open_windows = [("Code.exe", "main.py - Visual Studio Code")]
    browser_tabs["chrome.exe"] = ["Jira Board - Google Chrome", "Meet - abc-defg-hij - Google Chrome"]
    _run(tracker, clock, 30, step=5)
    assert tracker.is_meeting_active()
    assert not ended_events

    # 3. User closes Meet (tab gone, mic released) and stays away past
    #    grace_seconds (15s) -> meeting ends
    mic_apps.clear()
    browser_tabs["chrome.exe"] = ["Jira Board - Google Chrome"]
    _run(tracker, clock, 25, step=5)
    assert not tracker.is_meeting_active()
    assert len(ended_events) == 1

