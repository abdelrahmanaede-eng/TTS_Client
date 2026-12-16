"""Foreground meeting detection and browser-tab context.

Two jobs, both **local only**:

* **Context** — turn the foreground window title into the label the dashboard
  shows. For a browser that is the page title itself (``How to fix the build -
  YouTube``), capped at :data:`MAX_CONTEXT_CHARS`, so the timeline says *which*
  page and not only which site. Native applications contribute a label only when
  they are in a recognised meeting.
* **Meeting detection** — recognise a real meeting (native client or browser
  tab) and describe it as ``Google Meet on chrome.exe``.

Nothing in this module talks to the network. The Server receives the executable
name (``application``) and raw event timestamps; it also receives the context
label — but **only** when it advertises ``activityContextEnabled``. Because that
label is a page title, the privacy notice says so in as many words: see
``docs/DECISIONS.md`` section 75, ``docs/SERVER_CHANGES_ACTIVITY_CONTEXT.md`` and
``README.md`` → *Privacy*.

The detector is deliberately conservative: a title must contain a distinctive
meeting marker (``Meet - …``, ``Zoom Meeting``, ``… | Microsoft Teams`` with a
meeting/call word, …) before a meeting is recorded, and the meeting must stay
on screen for ``min_seconds`` before the session is written. A page that merely
mentions a meeting never starts one.
"""

from __future__ import annotations

import ctypes
import logging
import os
import re
from dataclasses import dataclass, replace
from typing import Any, Callable, Mapping, Sequence

logger = logging.getLogger(__name__)

#: Executables that render web pages in a tab (the title is ``<page> - <browser>``).
BROWSER_EXECUTABLES = frozenset(
    {
        "chrome.exe",
        "chromium.exe",
        "msedge.exe",
        "brave.exe",
        "firefox.exe",
        "opera.exe",
        "opera_gx.exe",
        "vivaldi.exe",
        "arc.exe",
        "librewolf.exe",
        "waterfox.exe",
    }
)

#: Longest context label kept, and the Server's column limit. A page title is
#: stored as it is up to this length and trimmed at the end with an ellipsis: the
#: timeline has to answer *which* page, not only which site (decision 75), so the
#: old 24-character site-only label no longer applies.
MAX_CONTEXT_CHARS = 80

#: How long a meeting whose microphone is already open must stay on screen before
#: it is written. A title on its own is only a hint — a ``Meet - …`` tab can sit
#: in the background all afternoon — so that case keeps the full
#: ``meeting_min_seconds``. A title *and* a live microphone in the same executable
#: is proof the employee is in the call *right now*: the detector clamps this to
#: one tick, so joining a call registers on the very next pass.
MIC_CONFIRMED_MIN_SECONDS = 0

#: Longest an already-recorded **browser** meeting is kept alive by the
#: microphone alone, with no meeting window, tab or title matching it.
#:
#: This is a *fallback*, not the normal rule: a browser meeting whose tab is in
#: the background of the same window is kept alive by its **open tab**
#: (``browser_tabs`` / UI Automation, no time limit) and ends right after the
#: tab is closed or navigated away. Only when that exact reader cannot answer
#: does the meeting executable's own microphone hold it — and then for at most
#: this long, so a capture handle held for another reason (dictation, voice
#: search, a voice-note tab) still ends the meeting instead of running for
#: ever (audit F3).
BROWSER_MIC_HOLD_GRACE_SECONDS = 900
#: How long a browser meeting must stay confirmed gone (tab reader answered
#: with no matching tab and the browser no longer holds the microphone) before
#: it is ended. Two consecutive ticks: fast enough that closing the meeting tab
#: is noticed almost at once, long enough that one empty UI Automation reading
#: cannot end a call that is still running.
MEETING_ABSENT_CONFIRM_SECONDS = 10
#: Native meeting clients (``surface == "app"``: zoom.exe, ms-teams.exe,
#: discord.exe, slack.exe, …) do not hold a capture session outside an active
#: call or meeting, so their microphone hold has **no time limit**: the meeting
#: stays alive for as long as that executable holds the microphone and ends as
#: soon as it lets go (after ``grace_seconds``). Kept under the old name for
#: callers that still refer to the browser hold.
MIC_HOLD_GRACE_SECONDS = BROWSER_MIC_HOLD_GRACE_SECONDS

#: Pre-join, lobby and sign-in pages of a meeting product. They look like a
#: meeting to the provider rules — ``Launch Meeting - Zoom`` ends in ``Zoom``,
#: ``Sign In | Microsoft Teams`` carries "Teams" — but nobody is in a call yet,
#: so they never start one (audit F6). Anchored to the start of the title.
#: Also covers lobby pages such as ``Waiting for the host — Google Meet``,
#: ``Preparing your meeting — Zoom`` and ``Microsoft Teams — Ready to start``.
_PREJOIN_TITLE_RE = re.compile(
    r"^(?:"
    r"launch\s+meeting"
    r"|join\s+a\s+meeting"
    r"|join\s+meeting"
    r"|sign\s+in"
    r"|waiting\s+for\s+the\s+host"
    r"|preparing\s+your\s+meeting"
    r"|microsoft\s+teams\s*[-–—|]\s*ready\s+to\s+start"
    r"|ready\s+to\s+start"
    r")\b",
    re.IGNORECASE,
)

#: Browsers append their own name to the page title. Longest alternatives come
#: first so `` - Google Chrome`` is not clipped to ``Chrome``.
_BROWSER_SUFFIX_RE = re.compile(
    r"\s*(?:[-–—]\s*)?(?:"
    r"Google Chrome|Chromium|Microsoft Edge(?:\s+(?:Beta|Dev|Canary))?|"
    r"Mozilla Firefox|Firefox|Brave|Opera GX|Opera|Vivaldi|Arc|LibreWolf|Waterfox"
    r")\s*$",
    re.IGNORECASE,
)

#: Chrome/Firefox group extra tabs as ``and 3 more pages`` in the window title.
_MORE_PAGES_RE = re.compile(r"\s+and\s+\d+\s+more\s+pages?\s*$", re.IGNORECASE)

#: Leading unread/notification counters: ``(3) Inbox``, ``• Slack``, ``[2] …``.
_LEADING_MARKER_RE = re.compile(r"^\s*(?:[\(\[]\d+[\)\]]|•|\*)\s*")

#: Titles that carry no information at all.
_EMPTY_TITLES = frozenset(
    {
        "new tab",
        "new tab page",
        "untitled",
        "about:blank",
        "start page",
        "chrome",
        "microsoft edge",
        "mozilla firefox",
        "firefox",
        "brave",
        "opera",
        "vivaldi",
    }
)

#: Browser error pages and interstitials. They are not destinations: a live run
#: stored ``ERR_NGROK_6024`` as a site label, which put a meaningless row in the
#: dashboard and split one browsing stretch into its own ``chrome.exe ·
#: ERR_NGROK_6024`` Segment. A dead page contributes no label, so the Segment
#: stays plain ``chrome.exe`` — which is the truth. Anchored to the *whole*
#: cleaned text, so ``Forbidden - YouTube`` is still a YouTube visit.
_JUNK_PAGE_RE = re.compile(
    r"^(?:"
    r"ERR_[A-Z0-9_]+"  # Chrome net errors
    r"|(?:4\d\d|5\d\d)\s+(?:bad request|unauthorized|forbidden|not found"
    r"|method not allowed|timeout|too many requests|internal server error"
    r"|not implemented|bad gateway|service unavailable|gateway time-?out|error)"
    r"|aw,?\s+snap!?"  # tab crash
    r"|privacy error"
    r"|just a moment\.*"  # Cloudflare challenge
    r"|attention required!?"
    r"|access denied"
    r"|(?:this\s+)?site (?:can.t be reached|not found)"
    r"|failed to complete tunnel connection"  # ngrok
    r"|(?:bad gateway|service unavailable|not found|forbidden)"
    r"|(?:connection|server) (?:timed out|refused|reset)"
    r")$",
    re.IGNORECASE,
)

_WHITESPACE_RE = re.compile(r"\s+")

#: Invisible bidi/zero-width controls Windows puts around a window title when
#: the shell runs with an RTL locale: ``"\u202a<title> - Google Chrome\u202c"``.
#: They are not whitespace, so they survived :func:`_clean` and defeated both
#: the anchored browser-suffix regex (``… Chrome\u202c``) and the leading
#: unread-counter regex (``\u202a(3) Inbox``) — the stored label then kept
#: `` - Google Chrome`` and the counter, and the marks rendered as stray glyphs.
#: ZWNJ/ZWJ (U+200C/U+200D) are deliberately left alone: they are meaningful in
#: Arabic/Persian shaping.
_BIDI_CONTROL_RE = re.compile(r"[\u200b\u200e\u200f\u202a-\u202e\u2066-\u2069\ufeff]")


@dataclass(frozen=True)
class MeetingSignal:
    """A confirmed meeting surface.

    ``provider`` is the product name shown to the employee (``Google Meet``),
    ``app_name`` the executable it was seen in, and ``surface`` tells whether the
    meeting runs in a browser tab or in a native client.

    ``mic_confirmed`` is set when the same executable was also holding the
    Windows microphone at the moment of the sighting. A title alone is a guess
    (a ``Meet - abc-defg-hij`` tab can sit open for an hour), while a title plus
    an open microphone is a call in progress — so :class:`MeetingDetector`
    records it after the short window instead of the long one.

    ``weak`` marks a title that is only a *page*, never proof of a call: the
    Google Meet landing page is titled ``Google Meet``, exactly like a call
    without its code, so it counts only when the microphone confirms it.

    ``title_seen`` is ``True`` when this tick matched a real meeting window or
    tab. It is ``False`` for a signal that only carries an already-active
    meeting forward because its executable still holds the microphone: a
    browser meeting then expires after :data:`BROWSER_MIC_HOLD_GRACE_SECONDS`
    without a matching title, while a native client (``surface == "app"``)
    stays alive for as long as it holds the microphone.
    """

    provider: str
    app_name: str
    surface: str  # "browser" | "app"
    mic_confirmed: bool = False
    weak: bool = False
    title_seen: bool = True

    def describe(self) -> str:
        """``Google Meet on chrome.exe`` — the label the session note carries."""
        return f"{self.provider} on {self.app_name}"


#: ``(provider, regex)`` for a meeting running in a browser tab. Each pattern is
#: anchored to the shape a live client actually produces, so a page *about*
#: meetings (``How to schedule a Zoom meeting``) never matches.
_BROWSER_MEETING_RULES: tuple[tuple[str, re.Pattern[str]], ...] = (
    # Google Meet titles: ``Meet - abc-defg-hij``, ``Meet - Weekly sync``.
    ("Google Meet", re.compile(r"^(?:Google\s+)?Meet\s*[-–—]\s*\S", re.IGNORECASE)),
    # Zoom web client: ``Zoom Meeting``, ``<topic> - Zoom``.
    ("Zoom", re.compile(r"^Zoom\s+(?:Meeting|Webinar)\b", re.IGNORECASE)),
    ("Zoom", re.compile(r"[-–—|]\s*Zoom$", re.IGNORECASE)),
    # Microsoft Teams web: ``Meeting | Microsoft Teams``. A bare
    # ``Chat | Microsoft Teams`` is not a meeting, hence the keyword — and a
    # meeting *chat* is not a meeting either, hence the chat exclusion.
    (
        "Microsoft Teams",
        re.compile(
            r"^(?!.*\bchat\b)(?:"
            r"\b(?:meeting|call)\b[^\n]*\|\s*(?:Microsoft\s+)?Teams\b"
            r"|\|\s*(?:Microsoft\s+)?Teams\b[^\n]*\b(?:meeting|call)\b"
            r")",
            re.IGNORECASE,
        ),
    ),
    ("Webex", re.compile(r"^Webex\s+(?:Meeting|Webinar)\b", re.IGNORECASE)),
    ("Webex", re.compile(r"[-–—|]\s*Webex$", re.IGNORECASE)),
    ("Jitsi Meet", re.compile(r"^Jitsi\s+Meet\b", re.IGNORECASE)),
    ("GoTo Meeting", re.compile(r"^GoTo\s*Meeting\b|[-–—|]\s*GoTo\s*Meeting$", re.IGNORECASE)),
    ("Discord", re.compile(r"^(?:Voice Connected|Discord\s+(?:Voice|Call|Stage))\b|[-–—|]\s*Discord\s+(?:Voice|Call|Huddle)\b", re.IGNORECASE)),
    ("Slack", re.compile(r"^(?:Huddle|Slack\s+Huddle|Slack\s+Call)\b|[-–—|]\s*Huddle\s*[-–—|]\s*Slack$", re.IGNORECASE)),
    ("Whereby", re.compile(r"[-–—|]\s*Whereby$|^Whereby\b", re.IGNORECASE)),
    ("Around", re.compile(r"[-–—|]\s*Around$|^Around\s+Meeting\b", re.IGNORECASE)),
    ("Gather", re.compile(r"[-–—|]\s*Gather$|^Gather\s+Town\b", re.IGNORECASE)),
    ("BlueJeans", re.compile(r"^BlueJeans\b|[-–—|]\s*BlueJeans$", re.IGNORECASE)),
    ("RingCentral", re.compile(r"^RingCentral\s+(?:Video|Meeting)\b|[-–—|]\s*RingCentral\s+Video$", re.IGNORECASE)),
    ("BigBlueButton", re.compile(r"[-–—|]\s*BigBlueButton$|^BigBlueButton\b", re.IGNORECASE)),
    ("8x8 Meet", re.compile(r"^8x8\s+Meet\b|[-–—|]\s*8x8\s+Meet$", re.IGNORECASE)),
)

#: Titles that *may* be a call but are also what the service shows when nobody
#: is in one. The Google Meet landing page (``meet.google.com``) is titled
#: ``Google Meet``; the in-call title always carries the code (``Meet - …``).
#: A rule here produces a :attr:`MeetingSignal.weak` signal, which
#: :func:`detect_background_meeting` only accepts while the microphone is open.
#: Without this, an employee who leaves the Meet tab open in the background gets
#: a "meeting" that never ends.
_WEAK_BROWSER_MEETING_RULES: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("Google Meet", re.compile(r"^Google Meet$", re.IGNORECASE)),
)

#: ``(executable, provider, regex)`` for a native meeting client. The
#: executable alone is never enough — the Teams window is open all day, and the
#: Zoom home screen is not a meeting — so the title must confirm it.
_NATIVE_MEETING_RULES: tuple[tuple[str, str, re.Pattern[str]], ...] = (
    ("zoom.exe", "Zoom", re.compile(r"^Zoom\s+(?:Meeting|Webinar)\b", re.IGNORECASE)),
    ("zoom.exe", "Zoom", re.compile(r"[-–—]\s*Zoom\s+(?:Meeting|Webinar)$", re.IGNORECASE)),
    (
        "teams.exe",
        "Microsoft Teams",
        re.compile(r"^(?!.*\bchat\b).*\b(?:meeting|call)\b", re.IGNORECASE),
    ),
    (
        "ms-teams.exe",
        "Microsoft Teams",
        re.compile(r"^(?!.*\bchat\b).*\b(?:meeting|call)\b", re.IGNORECASE),
    ),
    ("webexmta.exe", "Webex", re.compile(r"\bWebex\b", re.IGNORECASE)),
    ("webex.exe", "Webex", re.compile(r"^Webex\s+(?:Meeting|Webinar)\b", re.IGNORECASE)),
    ("ptoneclk.exe", "Webex", re.compile(r"\bWebex\b", re.IGNORECASE)),
    ("wemeetapp.exe", "Tencent Meeting", re.compile(r"腾讯会议|Tencent Meeting", re.IGNORECASE)),
    ("gotomeeting.exe", "GoTo Meeting", re.compile(r"^GoTo\s*Meeting\b", re.IGNORECASE)),
    ("discord.exe", "Discord", re.compile(r"\b(?:Voice|Call|Huddle|Stage)\b", re.IGNORECASE)),
    ("slack.exe", "Slack", re.compile(r"\b(?:Huddle|Call)\b", re.IGNORECASE)),
    ("skype.exe", "Skype", re.compile(r"\b(?:Call|Meeting)\b", re.IGNORECASE)),
    ("lync.exe", "Skype for Business", re.compile(r"\b(?:Call|Meeting|Conversation)\b", re.IGNORECASE)),
    ("amazonchime.exe", "Amazon Chime", re.compile(r"\b(?:Meeting|Call)\b", re.IGNORECASE)),
    ("bluejeans.exe", "BlueJeans", re.compile(r"\b(?:BlueJeans|Meeting)\b", re.IGNORECASE)),
    ("ringcentral.exe", "RingCentral", re.compile(r"\b(?:Meeting|Video|Call)\b", re.IGNORECASE)),
    ("rcapp.exe", "RingCentral", re.compile(r"\b(?:Meeting|Video|Call)\b", re.IGNORECASE)),
)


def _clean(text: str) -> str:
    return _WHITESPACE_RE.sub(" ", _BIDI_CONTROL_RE.sub("", str(text or ""))).strip()


def is_browser(app_name: str) -> bool:
    """True when ``app_name`` is a browser executable."""
    return str(app_name or "").strip().lower() in BROWSER_EXECUTABLES


def split_browser_title(title: str) -> tuple[str, str]:
    """Return ``(page_title, browser_name)`` for a browser window title.

    ``"YouTube - Google Chrome"`` → ``("YouTube", "Google Chrome")``.
    ``"Inbox and 2 more pages - Google Chrome"`` → ``("Inbox", "Google Chrome")``.
    A title without a known suffix is returned unchanged.
    """
    text = _clean(title)
    if not text:
        return "", ""
    match = _BROWSER_SUFFIX_RE.search(text)
    browser = ""
    if match:
        browser = _clean(match.group(0)).lstrip("-–— ").strip()
        text = text[: match.start()].strip()
    text = _MORE_PAGES_RE.sub("", text).strip()
    return text, browser


def _page_text(page_title: str) -> str:
    """Clean a page title and drop its unread counter (``""`` when useless)."""
    text = _LEADING_MARKER_RE.sub("", _clean(page_title)).strip()
    if not text or text.lower() in _EMPTY_TITLES or _JUNK_PAGE_RE.match(text):
        return ""
    return text


def normalize_page_title(page_title: str) -> str:
    """Return the page title as it is stored (``""`` when useless).

    The whole title is kept so the timeline can say which page or which video;
    only the length is capped, at :data:`MAX_CONTEXT_CHARS`, and the cut is
    marked with an ellipsis so nobody mistakes it for the full title.
    """
    text = _page_text(page_title)
    if len(text) > MAX_CONTEXT_CHARS:
        text = text[: MAX_CONTEXT_CHARS - 1].rstrip() + "…"
    return text


def detect_meeting(app_name: str, window_title: str) -> MeetingSignal | None:
    """Return the meeting running in the foreground window, or ``None``.

    Never raises: an unreadable title is simply "not a meeting".
    """
    app = str(app_name or "").strip()
    title = _clean(window_title)
    if not app or not title or app == "Unknown":
        return None
    if _PREJOIN_TITLE_RE.match(title):
        # A pre-join / lobby / sign-in page is not a call yet (audit F6).
        return None

    if is_browser(app):
        page, _browser = split_browser_title(title)
        page = _LEADING_MARKER_RE.sub("", page)
        if not page:
            return None
        for provider, pattern in _BROWSER_MEETING_RULES:
            if pattern.search(page):
                return MeetingSignal(provider=provider, app_name=app, surface="browser")
        for provider, pattern in _WEAK_BROWSER_MEETING_RULES:
            if pattern.search(page):
                return MeetingSignal(
                    provider=provider, app_name=app, surface="browser", weak=True
                )
        return None

    lowered = app.lower()
    for executable, provider, pattern in _NATIVE_MEETING_RULES:
        if lowered == executable and pattern.search(title):
            return MeetingSignal(provider=provider, app_name=app, surface="app")
    return None


def context_label(app_name: str, window_title: str) -> str:
    """Return the context to store beside ``app_name``.

    * a meeting → the provider name (``Google Meet``), for every surface;
    * a browser → the page title itself (``How to fix the build - YouTube``),
      capped at :data:`MAX_CONTEXT_CHARS`, whatever the site is;
    * anything else → ``""`` (a native app's title is never stored).

    Callers still decide *whether* context may be captured at all.
    """
    signal = detect_meeting(app_name, window_title)
    if signal is not None:
        return signal.provider
    if not is_browser(app_name):
        return ""
    page, _browser = split_browser_title(window_title)
    return normalize_page_title(page)


#: Every provider :func:`detect_meeting` can return. A stored context equal to
#: one of these means the foreground surface *was* a meeting, because
#: :func:`context_label` only ever writes a provider name in that case.
MEETING_PROVIDERS = frozenset(
    {
        "Google Meet",
        "Zoom",
        "Microsoft Teams",
        "Webex",
        "Jitsi Meet",
        "GoTo Meeting",
        "Tencent Meeting",
        "Discord",
        "Slack",
        "Skype",
        "Skype for Business",
        "Amazon Chime",
        "BlueJeans",
        "RingCentral",
        "Whereby",
        "Around",
        "Gather",
        "BigBlueButton",
        "8x8 Meet",
    }
)

#: Window-title read for the enumerator: same non-blocking contract as the
#: foreground reader in ``tracker.py`` (``WM_GETTEXT`` under a short timeout),
#: and this process's own windows are skipped outright. ``GetWindowTextW``
#: sends a blocking ``WM_GETTEXT`` to a window of the calling process, and the
#: Tk thread may be waiting on the tracker command bus at that moment — the
#: whole application deadlocked (audit F4).
_WM_GETTEXT = 0x000D
_SMTO_BLOCK = 0x0001
_SMTO_ABORTIFHUNG = 0x0002
_WINDOW_TITLE_MAX_CHARS = 512
_WINDOW_TITLE_TIMEOUT_MS = 100


def _read_window_title(user32: Any, hwnd: int, length: int) -> str:
    """Read a window's title without blocking on its thread (best effort)."""
    size = min(max(int(length), 0) + 1, _WINDOW_TITLE_MAX_CHARS)
    buf = ctypes.create_unicode_buffer(size)
    result = ctypes.c_ssize_t(0)
    try:
        user32.SendMessageTimeoutW(
            hwnd,
            _WM_GETTEXT,
            size,
            ctypes.cast(buf, ctypes.c_void_p).value or 0,
            _SMTO_ABORTIFHUNG | _SMTO_BLOCK,
            _WINDOW_TITLE_TIMEOUT_MS,
            ctypes.byref(result),
        )
    except Exception:
        return ""
    return buf.value or ""


def enumerate_open_windows() -> list[tuple[str, str]]:
    """Return ``[(exe_name, window_title), ...]`` for all visible top-level windows.

    Allows detecting a meeting even when the user switches to another window,
    uses a second monitor, or shares their screen. Never raises, and never
    blocks on another thread: titles are pulled with ``SendMessageTimeoutW``
    under a 100 ms budget and this process's own windows are skipped (audit F4).
    """
    if os.name != "nt":
        return []
    try:
        user32 = ctypes.windll.user32
        kernel32 = ctypes.windll.kernel32
        # Explicit prototypes: the default c_int restype/argtypes truncate
        # 64-bit handles and pointers passed to SendMessageTimeoutW.
        user32.SendMessageTimeoutW.argtypes = [
            ctypes.c_void_p,
            ctypes.c_uint,
            ctypes.c_size_t,
            ctypes.c_ssize_t,
            ctypes.c_uint,
            ctypes.c_uint,
            ctypes.POINTER(ctypes.c_ssize_t),
        ]
        user32.SendMessageTimeoutW.restype = ctypes.c_ssize_t
    except Exception:
        return []

    results: list[tuple[str, str]] = []
    WNDENUMPROC = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)
    pid_cache: dict[int, str] = {}
    own_pid = os.getpid()

    def _exe_for_pid(pid: int) -> str:
        if pid in pid_cache:
            return pid_cache[pid]
        exe_name = ""
        handle = None
        try:
            # PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
            handle = kernel32.OpenProcess(0x1000, False, pid)
            if handle:
                buf = ctypes.create_unicode_buffer(512)
                size = ctypes.c_ulong(512)
                if kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
                    exe_name = os.path.basename(buf.value)
        except Exception:
            exe_name = ""
        finally:
            if handle:
                try:
                    kernel32.CloseHandle(handle)
                except Exception:
                    pass
        pid_cache[pid] = exe_name
        return exe_name

    def _cb(hwnd: int, _lparam: int) -> bool:
        try:
            if not user32.IsWindowVisible(hwnd):
                return True
            pid = ctypes.c_ulong(0)
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            if int(pid.value) == own_pid:
                # Never message our own Tk windows: the UI thread may be
                # waiting on the tracker command bus (audit F4).
                return True
            length = user32.GetWindowTextLengthW(hwnd)
            if length <= 0:
                return True
            title = _read_window_title(user32, hwnd, length)
            if not title:
                return True
            exe_name = _exe_for_pid(int(pid.value))
            if exe_name:
                results.append((exe_name, title))
        except Exception:
            pass
        return True

    try:
        user32.EnumWindows(WNDENUMPROC(_cb), 0)
    except Exception:
        return []
    return results


def active_microphone_apps() -> set[str]:
    """Return lowercase executable names currently holding the Windows microphone.

    Two sources, in order:

    1. **WASAPI** (:mod:`time_tracker.core.mic_usage`) — the default capture
       endpoints are opened and their audio sessions read. A session in the
       ``Active`` state is a process streaming audio *now*. This is the only
       source that is actually live: on Windows 11 build 26300 the consent store
       below was not written at all during a Google Meet call (the Chrome entry
       still carried an October timestamp in December), so a detector that only
       read the store never saw the microphone.
    2. **The consent store** — kept as the fallback for a machine where COM
       cannot reach an endpoint. A subkey with ``LastUsedTimeStop == 0`` and
       ``LastUsedTimeStart > 0`` means that app is using the mic.

    Never raises; returns an empty set when neither source can answer.
    """
    if os.name != "nt":
        return set()
    # Imported here, not at module level: ``mic_usage`` builds COM bindings and
    # must never be able to stop the tracker from starting.
    try:
        from time_tracker.core.mic_usage import active_capture_executables

        live = active_capture_executables()
    except Exception as exc:  # pragma: no cover - defensive
        logger.debug("Live microphone probe unavailable: %s", exc)
        live = None
    if live is not None:
        return live
    return _consent_store_mic_apps()


def _consent_store_mic_apps() -> set[str]:
    """Fallback: the microphone consent store under ``HKCU``."""
    try:
        import winreg
    except Exception:
        return set()

    active: set[str] = set()
    base_path = (
        r"Software\Microsoft\Windows\CurrentVersion\CapabilityAccessManager\ConsentStore\microphone"
    )

    def _scan_key(key_handle: Any, subkey_name: str, is_non_packaged: bool) -> None:
        try:
            with winreg.OpenKey(key_handle, subkey_name) as sub:
                start_val, _ = winreg.QueryValueEx(sub, "LastUsedTimeStart")
                stop_val, _ = winreg.QueryValueEx(sub, "LastUsedTimeStop")
                if int(start_val) > 0 and int(stop_val) == 0:
                    if is_non_packaged:
                        # NonPackaged keys use '#' as path separator: C:#Program Files#...#chrome.exe
                        exe = subkey_name.replace("#", "\\").rsplit("\\", 1)[-1].lower()
                        if exe.endswith(".exe"):
                            active.add(exe)
                    else:
                        lowered = subkey_name.lower()
                        if "teams" in lowered:
                            active.add("ms-teams.exe")
                        elif "skype" in lowered:
                            active.add("skype.exe")
        except Exception:
            pass

    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, base_path) as root:
            idx = 0
            while True:
                try:
                    name = winreg.EnumKey(root, idx)
                    idx += 1
                except OSError:
                    break
                if name.lower() == "nonpackaged":
                    try:
                        with winreg.OpenKey(root, name) as np_key:
                            np_idx = 0
                            while True:
                                try:
                                    np_name = winreg.EnumKey(np_key, np_idx)
                                    np_idx += 1
                                except OSError:
                                    break
                                _scan_key(np_key, np_name, True)
                    except Exception:
                        pass
                else:
                    _scan_key(root, name, False)
    except Exception:
        return set()
    return active


def _browser_tabs_for(
    app_name: str,
    browser_tabs: Mapping[str, Sequence[str]] | Callable[[], Mapping[str, Sequence[str]] | None] | None,
) -> list[str] | None:
    """Tab names of ``app_name``'s open windows, or ``None`` when unreadable.

    ``browser_tabs`` may be a mapping ``{exe_lower: [tab_name, ...]}``, a
    zero-argument callable returning one (the tracker injects its own reader),
    or ``None`` to use the Windows UI Automation reader for this one
    executable. ``None`` as the *result* means "could not read" — distinct
    from ``[]``, which means "read, and this browser has no matching tab".
    """
    try:
        if browser_tabs is None:
            from time_tracker.core.browser_tabs import get_browser_tab_titles

            data = get_browser_tab_titles([app_name])
        elif callable(browser_tabs):
            data = browser_tabs()
        else:
            data = browser_tabs
    except Exception as exc:  # pragma: no cover - defensive
        logger.debug("Browser tab scan unavailable: %s", exc)
        return None
    if data is None:
        return None
    try:
        names = data.get(str(app_name).lower(), ())
    except AttributeError:
        return None
    return [str(name) for name in names if name]


def detect_background_meeting(
    foreground_app: str,
    foreground_title: str,
    *,
    active_signal: MeetingSignal | None = None,
    windows: Sequence[tuple[str, str]] | None = None,
    mic_apps: Sequence[str] | set[str] | Callable[[], set[str]] | None = None,
    browser_tabs: Mapping[str, Sequence[str]] | Callable[[], Mapping[str, Sequence[str]] | None] | None = None,
) -> MeetingSignal | None:
    """Detect a meeting from the foreground window, any open window, or mic usage.

    Compatibility wrapper around :func:`detect_background_meeting_state` that
    returns only the signal; the tracker also needs the "confirmed absent"
    flag to end a browser meeting as soon as its tab is closed.
    """
    signal, _confirmed_absent = detect_background_meeting_state(
        foreground_app,
        foreground_title,
        active_signal=active_signal,
        windows=windows,
        mic_apps=mic_apps,
        browser_tabs=browser_tabs,
    )
    return signal


def detect_background_meeting_state(
    foreground_app: str,
    foreground_title: str,
    *,
    active_signal: MeetingSignal | None = None,
    windows: Sequence[tuple[str, str]] | None = None,
    mic_apps: Sequence[str] | set[str] | Callable[[], set[str]] | None = None,
    browser_tabs: Mapping[str, Sequence[str]] | Callable[[], Mapping[str, Sequence[str]] | None] | None = None,
) -> tuple[MeetingSignal | None, bool]:
    """Detect a meeting from the foreground window, any open window, or mic usage.

    1. Foreground window matches ``detect_meeting``.
    2. Any visible open window matches ``detect_meeting`` (covers Alt-Tab,
       second monitor, and screen sharing from another app).
    3. If a **browser** meeting is already active (``active_signal`` with
       ``surface == "browser"``) and no top-level title matched, the open
       browser tabs are read through UI Automation (lazily — only here). A
       tab whose name matches ``detect_meeting`` for the same provider keeps
       the meeting alive with ``title_seen=True`` for as long as that tab
       exists (hours, if need be). When the tabs were read and none matches —
       the meeting tab was closed or navigated away — the answer is ``None``:
       the browser holding the microphone for some other tab is not evidence
       about this meeting, and the detector ends it after ``grace_seconds``.
       If the tab reader itself is unavailable, the microphone of the meeting's
       own executable is a bounded fallback
       (:data:`BROWSER_MIC_HOLD_GRACE_SECONDS`).
    4. If a **native** meeting is already active (``surface == "app"``), its
       own executable holding the microphone keeps it alive with
       ``title_seen=False`` for as long as it holds it (native meeting clients
       do not capture audio outside a call); the detector never expires it on
       time and ends it as soon as the microphone is released.

    The second element of the return value is ``True`` only when a browser
    meeting is **confirmed gone**: the tab reader answered with no matching
    tab and the browser no longer holds the microphone. The detector uses it to
    end the meeting after the short absent confirmation instead of waiting the
    full ``grace_seconds``.

    ``mic_apps`` may be a collection of executables or a zero-argument
    callable. The callable is invoked lazily, only once a meeting-shaped
    window/tab or an active meeting actually needs the microphone, so the
    WASAPI probe no longer runs on every tick (audit F6).

    A returned signal carries ``mic_confirmed`` when the executable that shows
    the meeting is the one holding the microphone — the difference between "a
    meeting tab is open" and "a call is running". A :attr:`MeetingSignal.weak`
    signal (the Meet landing page) is dropped unless the microphone confirms it,
    and a window that only shows the landing page never hides a real meeting in
    another window.
    """
    held: set[str] | None = None

    def _held_apps() -> set[str]:
        nonlocal held
        if held is None:
            try:
                if mic_apps is None:
                    held = active_microphone_apps()
                elif callable(mic_apps):
                    held = {str(a).lower() for a in mic_apps()}
                else:
                    held = {str(a).lower() for a in mic_apps}
            except Exception:  # pragma: no cover - registry read is best effort
                held = set()
        return held

    def _with_mic(signal: MeetingSignal) -> MeetingSignal | None:
        if signal.mic_confirmed:
            return signal
        confirmed = signal.app_name.lower() in _held_apps()
        if signal.weak and not confirmed:
            # A landing page ("Google Meet") is not a call on its own.
            return None
        if confirmed:
            return replace(signal, mic_confirmed=True)
        return signal

    fg_signal = detect_meeting(foreground_app, foreground_title)
    if fg_signal is not None:
        accepted = _with_mic(fg_signal)
        if accepted is not None:
            return accepted, False

    open_windows = enumerate_open_windows() if windows is None else windows
    for app, title in open_windows:
        sig = detect_meeting(app, title)
        if sig is None:
            continue
        accepted = _with_mic(sig)
        if accepted is not None:
            return accepted, False

    if active_signal is not None:
        if active_signal.surface == "browser":
            # The meeting runs in a browser tab that is not the one the window
            # title shows (screen share, another tab in the same window). Ask
            # for the window's open tabs: exact, so the meeting lives as long
            # as its tab exists and ends right after the tab is closed or
            # navigated away — the microphone held for some other tab is not
            # evidence about this meeting (audit F3).
            tabs = _browser_tabs_for(active_signal.app_name, browser_tabs)
            if tabs is not None:
                for tab_title in tabs:
                    tab_signal = detect_meeting(active_signal.app_name, tab_title)
                    if tab_signal is None or tab_signal.provider != active_signal.provider:
                        continue
                    accepted = _with_mic(tab_signal)
                    if accepted is not None:
                        return accepted, False
                # The tab reader answered and no meeting tab is open. If the
                # browser still holds the microphone it may just be another
                # tab recording, so keep the normal grace; if it does not, the
                # call is confirmed gone and the detector may end it quickly.
                still_holding = active_signal.app_name.lower() in _held_apps()
                return None, not still_holding
            # The exact tab reader could not answer: fall back to the meeting
            # executable's own microphone, bounded by the detector.
        if active_signal.app_name.lower() in _held_apps():
            # Only the meeting's own executable (audit F3): another app holding
            # the microphone says nothing about this call.
            return replace(active_signal, mic_confirmed=True, title_seen=False), False

    return None, False


def meeting_provider_for(context: str | None) -> str | None:
    """Return the meeting provider behind a stored context label, or ``None``.

    This is how a Segment learns it was a meeting without a second column: the
    label itself is the evidence, and the vocabulary is closed
    (:data:`MEETING_PROVIDERS`), so a page that merely mentions a meeting never
    matches.
    """
    text = _clean(context or "")
    return text if text in MEETING_PROVIDERS else None


@dataclass(frozen=True)
class MeetingTransition:
    """A state change the tracker must persist.

    ``action`` is ``"start"`` (create the meeting session at ``ts``) or
    ``"end"`` (close it at ``ts``).
    """

    action: str
    signal: MeetingSignal | None
    ts: int


class MeetingDetector:
    """Turn a stream of per-tick foreground signals into start/end transitions.

    The rules are intentionally boring and auditable:

    * a meeting is recorded only after the same signal has been on screen for
      ``min_seconds`` — the session is then backdated to the moment the signal
      first appeared, so nothing is lost and a 10-second glance is never a
      meeting;
    * a signal the microphone confirms (``MeetingSignal.mic_confirmed``) only has
      to survive ``mic_min_seconds`` (:data:`MIC_CONFIRMED_MIN_SECONDS`), because
      an open microphone in the same executable is already proof of a live call —
      the employee should not stare at a silent tray for a whole minute;
    * it ends after ``grace_seconds`` without the signal, closed at the last
      moment the meeting was actually on screen (alt-tabbing to answer a
      message does not split one meeting in two);
    * a signal the microphone alone keeps alive (``title_seen=False``) expires
      after ``mic_hold_seconds`` without a matching meeting window or tab for a
      **browser** meeting — the fallback used only when the background-tab
      reader could not answer — and never expires for a native client
      (``surface == "app"``): a capture handle held for another reason cannot
      create a ghost meeting, while a native call can be minimised or its
      screen shared for as long as the call lasts;
    * a browser meeting kept alive by an **open background tab** arrives with
      ``title_seen=True`` on every tick the tab exists, so it has no time limit
      and ends after ``grace_seconds`` the moment the tab is closed or
      navigated away — unless the caller confirms the absence (tab reader
      answered with no matching tab and the browser let go of the microphone),
      in which case it ends after the short
      :data:`MEETING_ABSENT_CONFIRM_SECONDS` instead of the full grace;
    * a different provider while one is already recorded does not start a second
      meeting — the first one simply keeps running until it disappears.
    """

    def __init__(
        self,
        min_seconds: int = 60,
        grace_seconds: int = 120,
        mic_min_seconds: int = MIC_CONFIRMED_MIN_SECONDS,
        mic_hold_seconds: int = BROWSER_MIC_HOLD_GRACE_SECONDS,
        absent_confirm_seconds: int = MEETING_ABSENT_CONFIRM_SECONDS,
    ) -> None:
        self.min_seconds = max(1, int(min_seconds))
        self.grace_seconds = max(0, int(grace_seconds))
        self.mic_min_seconds = max(1, int(mic_min_seconds))
        self.mic_hold_seconds = max(0, int(mic_hold_seconds))
        self.absent_confirm_seconds = max(0, int(absent_confirm_seconds))
        self._candidate: MeetingSignal | None = None
        self._candidate_since: int = 0
        self._candidate_mic: bool = False
        self._candidate_title_seen: int = 0
        self._active: MeetingSignal | None = None
        self._active_since: int = 0
        self._last_seen: int = 0
        self._last_title_seen: int = 0
        self._absent_since: int = 0

    # -- read-only state -------------------------------------------------
    @property
    def active_signal(self) -> MeetingSignal | None:
        return self._active

    @property
    def started_ts(self) -> int:
        return self._active_since

    @property
    def last_seen_ts(self) -> int:
        return self._last_seen

    @property
    def last_title_seen_ts(self) -> int:
        """Last tick a real meeting window/tab matched (not just the mic)."""
        return self._last_title_seen

    @property
    def candidate_signal(self) -> MeetingSignal | None:
        return self._candidate

    @property
    def candidate_seconds_needed(self) -> int:
        """How long the current candidate still has to survive (for tests/logs)."""
        if self._candidate_mic:
            return min(self.min_seconds, self.mic_min_seconds)
        return self.min_seconds

    def reset(self) -> None:
        """Forget everything without emitting an end transition.

        Used when capture stops (pause, lock, clock-out): the caller closes the
        stored session itself at ``last_seen_ts``.
        """
        self._candidate = None
        self._candidate_since = 0
        self._candidate_mic = False
        self._candidate_title_seen = 0
        self._active = None
        self._active_since = 0
        self._last_seen = 0
        self._last_title_seen = 0
        self._absent_since = 0

    def update(
        self,
        now_ts: int,
        signal: MeetingSignal | None,
        *,
        confirmed_absent: bool = False,
    ) -> list[MeetingTransition]:
        """Feed one observation; return at most one transition.

        ``confirmed_absent`` is the caller's confirmation that an active
        browser meeting is really gone (the tab reader answered with no
        matching tab and the browser no longer holds the microphone). After
        :data:`MEETING_ABSENT_CONFIRM_SECONDS` of continuous confirmation the
        meeting ends at its last sighting instead of waiting ``grace_seconds``.
        Without it the full grace still applies, so an empty reading or a
        microphone held by another tab cannot cut a live call short.
        """
        now = int(now_ts)

        # A signal that is only the microphone holding an already-active meeting
        # alive (no meeting window/tab matched this tick) expires after
        # ``mic_hold_seconds`` without a real sighting for a **browser**
        # meeting. A native client (``surface == "app"``) never expires on
        # time: its executable holds the microphone only while the call is
        # running, and the meeting ends as soon as the microphone is released
        # (audit F3).
        if (
            signal is not None
            and not signal.title_seen
            and self._active is not None
            and self._active.surface != "app"
            and (now - (self._last_title_seen or self._active_since)) > self.mic_hold_seconds
        ):
            signal = None

        if signal is None:
            if self._active is not None:
                if confirmed_absent:
                    if self._absent_since == 0:
                        # The absence started when the meeting was last seen,
                        # not when the first empty tick happened to arrive.
                        self._absent_since = self._last_seen or now
                    if (
                        now - self._absent_since >= self.absent_confirm_seconds
                        or now - self._last_seen >= self.grace_seconds
                    ):
                        ended = self._active
                        end_ts = max(self._active_since, self._last_seen)
                        self.reset()
                        return [MeetingTransition("end", ended, end_ts)]
                    return []
                self._absent_since = 0
                if now - self._last_seen >= self.grace_seconds:
                    ended = self._active
                    end_ts = max(self._active_since, self._last_seen)
                    self.reset()
                    return [MeetingTransition("end", ended, end_ts)]
                return []
            # A candidate that never reached the minimum is simply forgotten.
            self._candidate = None
            self._candidate_since = 0
            self._candidate_mic = False
            self._candidate_title_seen = 0
            return []

        self._absent_since = 0
        self._last_seen = now
        if signal.title_seen:
            self._last_title_seen = now

        if self._active is not None:
            # Same meeting, possibly a different surface (Zoom client → tab).
            return []

        if self._candidate is None or self._candidate.provider != signal.provider:
            self._candidate = signal
            self._candidate_since = now
            self._candidate_mic = bool(signal.mic_confirmed)
            self._candidate_title_seen = now if signal.title_seen else 0
            return []

        # Sticky: the microphone is read from a registry the browser updates a
        # beat late, and one empty reading must not restart the countdown.
        if signal.mic_confirmed:
            self._candidate_mic = True
        if signal.title_seen:
            self._candidate_title_seen = now

        if now - self._candidate_since >= self.candidate_seconds_needed:
            self._active = self._candidate
            self._active_since = self._candidate_since
            self._last_title_seen = self._candidate_title_seen or self._candidate_since
            self._candidate = None
            self._candidate_since = 0
            self._candidate_mic = False
            self._candidate_title_seen = 0
            return [MeetingTransition("start", self._active, self._active_since)]

        return []
