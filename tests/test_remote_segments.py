from __future__ import annotations

from time_tracker.core.remote_segments import build_continuous_remote_segments


def test_application_change_closes_segment() -> None:
    records = [
        (1000, "chrome.exe", "input", None, "123", "25", "ERP"),
        (1100, "code.exe", "input", None, "123", "25", "ERP"),
    ]
    segments = build_continuous_remote_segments(records, grace_seconds=180)
    assert [(segment.application, segment.start_epoch, segment.end_epoch) for segment in segments] == [
        ("chrome.exe", 1000, 1100),
        ("code.exe", 1100, 1280),
    ]


def test_idle_gap_and_project_change_close_segments() -> None:
    records = [
        (1000, "chrome.exe", "input", None, "123", "25", "ERP"),
        (1300, "chrome.exe", "input", None, "123", "25", "ERP"),
        (1400, "chrome.exe", "input", None, "123", "26", "Other"),
    ]
    segments = build_continuous_remote_segments(records, grace_seconds=180)
    assert len(segments) == 3
    assert segments[0].project_id == "25"
    assert segments[1].project_id == "25"
    assert segments[2].project_id == "26"


def test_session_change_never_merges_segments() -> None:
    records = [
        (1000, "chrome.exe", "input", None, "123", "25", "ERP"),
        (1100, "chrome.exe", "input", None, "124", "25", "ERP"),
    ]
    segments = build_continuous_remote_segments(records, grace_seconds=180)
    assert [segment.attendance_id for segment in segments] == ["123", "124"]


# ---------------------------------------------------------------------------
# Browser-tab / meeting context
# ---------------------------------------------------------------------------


def _records_with_context() -> list[tuple]:
    return [
        (1000, "chrome.exe", "input", None, "123", "25", "ERP", "YouTube"),
        (1100, "chrome.exe", "input", None, "123", "25", "ERP", "YouTube"),
        (1200, "chrome.exe", "input", None, "123", "25", "ERP", "Google Meet"),
        (1300, "chrome.exe", "input", None, "123", "25", "ERP", "Google Meet"),
    ]


def test_context_change_splits_the_browser_segment() -> None:
    segments = build_continuous_remote_segments(
        _records_with_context(), grace_seconds=180, include_context=True
    )
    assert [(s.application, s.context, s.start_epoch, s.end_epoch) for s in segments] == [
        ("chrome.exe", "YouTube", 1000, 1200),
        ("chrome.exe", "Google Meet", 1200, 1480),
    ]


def test_context_is_ignored_unless_the_server_accepts_it() -> None:
    segments = build_continuous_remote_segments(
        _records_with_context(), grace_seconds=180, include_context=False
    )
    assert len(segments) == 1
    assert segments[0].context is None
    assert (segments[0].start_epoch, segments[0].end_epoch) == (1000, 1480)


def test_a_brief_tab_glance_does_not_fragment_the_segment() -> None:
    # 5s on a second tab, then back: the surface never held the attention long
    # enough to deserve its own Segment, so the time stays with the first tab.
    records = [
        (1000, "chrome.exe", "input", None, "123", "25", "ERP", "Wiki"),
        (1005, "chrome.exe", "input", None, "123", "25", "ERP", "News"),
        (1010, "chrome.exe", "input", None, "123", "25", "ERP", "Wiki"),
        (1150, "chrome.exe", "input", None, "123", "25", "ERP", "Wiki"),
    ]
    segments = build_continuous_remote_segments(records, grace_seconds=180, include_context=True)
    assert [(s.context, s.start_epoch, s.end_epoch) for s in segments] == [
        ("Wiki", 1000, 1330),
    ]


def test_application_change_still_splits_whatever_the_context_says() -> None:
    records = [
        (1000, "chrome.exe", "input", None, "123", "25", "ERP", "YouTube"),
        (1005, "excel.exe", "input", None, "123", "25", "ERP", ""),
    ]
    segments = build_continuous_remote_segments(records, grace_seconds=180, include_context=True)
    assert [(s.application, s.context) for s in segments] == [
        ("chrome.exe", "YouTube"),
        ("excel.exe", None),
    ]
