"""Foreground meeting detection and browser-tab context.

Two jobs, both **local only**:

* **Context** — turn the foreground window title into a short, human label so a
  browser is not just ``chrome.exe`` but ``chrome.exe · YouTube``. Only browser
  page titles are kept, capped in length; native applications contribute a label
  only when they are in a recognised meeting.
* **Meeting detection** — recognise a real meeting (native client or browser
  tab) and describe it as ``Google Meet on chrome.exe``.

Nothing in this module talks to the network. The Server receives the executable
name (``application``) and raw event timestamps; it also receives the short
context label — but **only** when it advertises ``activityContextEnabled``, and
never a full window title, a URL, a page body or a keystroke. See
``docs/SERVER_CHANGES_ACTIVITY_CONTEXT.md`` and ``README.md`` → *Privacy*.

The detector is deliberately conservative: a title must contain a distinctive
meeting marker (``Meet - …``, ``Zoom Meeting``, ``… | Microsoft Teams`` with a
meeting/call word, …) before a meeting is recorded, and the meeting must stay
on screen for ``min_seconds`` before the session is written. A page that merely
mentions a meeting never starts one.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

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

#: Longest label kept for a page title. A window title can be several hundred
#: characters; storing all of it would make the database the place where the
#: whole page (and often the whole email subject) ends up.
MAX_CONTEXT_CHARS = 80

#: Longest label we actually store for a browser surface. :data:`MAX_CONTEXT_CHARS`
#: is the Server's column limit; this is the product limit. A page title is not a
#: label — ``chrome.exe · YouTube`` reads at a glance, ``chrome.exe · How to fix
#: the build - YouTube`` does not, and it also splits one site into dozens of
#: Segments a day.
MAX_LABEL_CHARS = 24
MAX_LABEL_WORDS = 3

#: Longest *single-word* label kept whole. A name is not a sentence, and cutting
#: it produces something nobody can read or search: a live run stored
#: ``abdelrahmanaede-eng/HR-…`` for a GitHub repository page, because the 24-char
#: product limit fell inside the slug. A name that does not fit in this ceiling is
#: dropped instead of cut — the Segment then stays plain ``chrome.exe``, which is
#: the truth, rather than a label nobody can resolve.
MAX_SINGLE_TOKEN_CHARS = 40

#: ``owner/repo`` — the shape GitHub (and most forges) put first in a page title:
#: ``abdelrahmanaede-eng/HR-System: HR Management``. The rest of that title is a
#: description, not part of the name.
_SLUG_RE = re.compile(r"^[\w.\-]+/[\w.\-]+$")

#: Separators sites use between the page and their own name: ``Title - YouTube``,
#: ``Title | Jira``, ``Title — Stack Overflow``, ``Commits · owner/repo``.
_LABEL_SEPARATOR_RE = re.compile(r"\s+[|·•]\s+|\s+[–—-]\s+")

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
    """

    provider: str
    app_name: str
    surface: str  # "browser" | "app"

    def describe(self) -> str:
        """``Google Meet on chrome.exe`` — the label the session note carries."""
        return f"{self.provider} on {self.app_name}"


#: ``(provider, regex)`` for a meeting running in a browser tab. Each pattern is
#: anchored to the shape a live client actually produces, so a page *about*
#: meetings (``How to schedule a Zoom meeting``) never matches.
_BROWSER_MEETING_RULES: tuple[tuple[str, re.Pattern[str]], ...] = (
    # Google Meet titles: ``Meet - abc-defg-hij``, ``Meet - Weekly sync``.
    ("Google Meet", re.compile(r"^(?:Google\s+)?Meet\s*[-–—]\s*\S", re.IGNORECASE)),
    ("Google Meet", re.compile(r"^Google Meet\b", re.IGNORECASE)),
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
    ("wemeetapp.exe", "Tencent Meeting", re.compile(r"腾讯会议|Tencent Meeting", re.IGNORECASE)),
    ("gotomeeting.exe", "GoTo Meeting", re.compile(r"^GoTo\s*Meeting\b", re.IGNORECASE)),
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
    """Return a short, storable label for a page title (``""`` when useless)."""
    text = _page_text(page_title)
    if len(text) > MAX_CONTEXT_CHARS:
        text = text[: MAX_CONTEXT_CHARS - 1].rstrip() + "…"
    return text


def _fit_words(text: str) -> str:
    """Trim to :data:`MAX_LABEL_WORDS` / :data:`MAX_LABEL_CHARS`, at a word break.

    A word is **never** cut. The old version truncated mid-word, so a long
    ``owner/repo`` slug reached the Server as ``abdelrahmanaede-eng/HR-…``: not a
    site, not a name, and impossible to search for. Either the whole label fits
    or there is no label (:data:`MAX_SINGLE_TOKEN_CHARS` is the ceiling for a
    one-word name).
    """
    words = text.split()
    if not words:
        return ""
    head = words[0].rstrip(":")
    if _SLUG_RE.match(head) or len(words) == 1:
        # A one-word label is a name (``YouTube``, ``owner/repo``): keep it whole
        # or drop it, never shorten it.
        return head if len(head) <= MAX_SINGLE_TOKEN_CHARS else ""
    kept: list[str] = []
    for word in words:
        if kept and (len(" ".join(kept + [word])) > MAX_LABEL_CHARS or len(kept) >= MAX_LABEL_WORDS):
            break
        kept.append(word)
    out = " ".join(kept)
    # ``out`` can only exceed the limit when the first word alone does; that word
    # is a name we could not fit, so the title contributes no label.
    return out if len(out) <= MAX_LABEL_CHARS else ""


def _tail_is_name(tail: str) -> bool:
    """True when a trailing title segment reads like a site name.

    ``YouTube``, ``Stack Overflow``, ``owner/repo`` are names; ``on and on and
    on``, ``404 Not Found`` and ``Why the build broke?`` are not.
    """
    if not (2 <= len(tail) <= MAX_SINGLE_TOKEN_CHARS):
        return False
    if not any(ch.isalpha() for ch in tail):
        return False
    if tail.endswith((".", "?", "!", "…")):
        return False
    if len(tail.split()) == 1:
        return True
    return len(tail.split()) <= MAX_LABEL_WORDS and len(tail) <= MAX_LABEL_CHARS


#: Sites whose name may be stored as the context (2026-12-10 readiness decisions
#: D1 / D8). A label is sent only when one whole part of the page title is one of
#: these names; page text itself (a document name, a repository, a video title)
#: is never sent. Keep every name within :data:`MAX_LABEL_CHARS`.
KNOWN_SITES: tuple[str, ...] = (
    "YouTube", "Gmail", "Google", "Google Search", "Google Docs", "Google Sheets", "Google Slides",
    "Google Drive", "Google Calendar", "Google Forms", "Google Maps", "Google Translate", "Google Meet",
    "Outlook", "Microsoft Teams", "OneDrive", "SharePoint", "Microsoft 365", "Office 365",
    "Word", "Excel", "PowerPoint", "Jira", "Confluence", "Trello", "Asana", "Notion", "Slack",
    "WhatsApp", "WhatsApp Web", "Telegram", "Telegram Web", "Facebook", "Instagram", "LinkedIn",
    "Reddit", "Stack Overflow", "GitHub", "GitLab", "Bitbucket", "Azure DevOps", "Postman",
    "ChatGPT", "Claude", "Gemini", "Copilot", "Figma", "Canva", "Miro", "Zoom", "Wikipedia",
    "Amazon", "Netflix", "Spotify", "Bussma",
)

_KNOWN_SITE_BY_KEY = {name.casefold(): name for name in KNOWN_SITES}


def site_label(page_title: str) -> str:
    """Return the recognised site name in a page title, never the page text.

    The dashboard shows ``chrome.exe · YouTube``, never ``How to fix X - YouTube``
    or ``Q3 salaries.xlsx``. A label is one whole part of the title (split at the
    usual separators) that matches :data:`KNOWN_SITES`, looked up from the end
    because most sites put their own name last. The list's spelling is returned.

    ``""`` when no part is a recognised site (D1 / D8: page text is never sent).
    """
    text = _page_text(page_title)
    if not text:
        return ""
    parts = [p.strip() for p in _LABEL_SEPARATOR_RE.split(text) if p.strip()]
    for part in reversed(parts):
        name = _KNOWN_SITE_BY_KEY.get(part.casefold())
        if name is not None:
            return name
    return ""


def detect_meeting(app_name: str, window_title: str) -> MeetingSignal | None:
    """Return the meeting running in the foreground window, or ``None``.

    Never raises: an unreadable title is simply "not a meeting".
    """
    app = str(app_name or "").strip()
    title = _clean(window_title)
    if not app or not title or app == "Unknown":
        return None

    if is_browser(app):
        page, _browser = split_browser_title(title)
        page = _LEADING_MARKER_RE.sub("", page)
        if not page:
            return None
        for provider, pattern in _BROWSER_MEETING_RULES:
            if pattern.search(page):
                return MeetingSignal(provider=provider, app_name=app, surface="browser")
        return None

    lowered = app.lower()
    for executable, provider, pattern in _NATIVE_MEETING_RULES:
        if lowered == executable and pattern.search(title):
            return MeetingSignal(provider=provider, app_name=app, surface="app")
    return None


def context_label(app_name: str, window_title: str) -> str:
    """Return the short context to store beside ``app_name``.

    * a meeting → the provider name (``Google Meet``), for every surface;
    * a browser → the site label (``YouTube``), never the page title;
    * anything else → ``""`` (a native app's title is never stored).

    Callers still decide *whether* context may be captured at all.
    """
    signal = detect_meeting(app_name, window_title)
    if signal is not None:
        return signal.provider
    if not is_browser(app_name):
        return ""
    page, _browser = split_browser_title(window_title)
    return site_label(page)


#: Every provider :func:`detect_meeting` can return. A stored context equal to
#: one of these means the foreground surface *was* a meeting, because
#: :func:`context_label` only ever writes a provider name in that case.
MEETING_PROVIDERS = frozenset(
    {"Google Meet", "Zoom", "Microsoft Teams", "Webex", "Jitsi Meet", "GoTo Meeting", "Tencent Meeting"}
)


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
    * it ends after ``grace_seconds`` without the signal, closed at the last
      moment the meeting was actually on screen (alt-tabbing to answer a
      message does not split one meeting in two);
    * a different provider while one is already recorded does not start a second
      meeting — the first one simply keeps running until it disappears.
    """

    def __init__(self, min_seconds: int = 60, grace_seconds: int = 120) -> None:
        self.min_seconds = max(1, int(min_seconds))
        self.grace_seconds = max(0, int(grace_seconds))
        self._candidate: MeetingSignal | None = None
        self._candidate_since: int = 0
        self._active: MeetingSignal | None = None
        self._active_since: int = 0
        self._last_seen: int = 0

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
    def candidate_signal(self) -> MeetingSignal | None:
        return self._candidate

    def reset(self) -> None:
        """Forget everything without emitting an end transition.

        Used when capture stops (pause, lock, clock-out): the caller closes the
        stored session itself at ``last_seen_ts``.
        """
        self._candidate = None
        self._candidate_since = 0
        self._active = None
        self._active_since = 0
        self._last_seen = 0

    def update(self, now_ts: int, signal: MeetingSignal | None) -> list[MeetingTransition]:
        """Feed one observation; return at most one transition."""
        now = int(now_ts)

        if signal is None:
            if self._active is not None:
                if now - self._last_seen >= self.grace_seconds:
                    ended = self._active
                    end_ts = max(self._active_since, self._last_seen)
                    self.reset()
                    return [MeetingTransition("end", ended, end_ts)]
                return []
            # A candidate that never reached the minimum is simply forgotten.
            self._candidate = None
            self._candidate_since = 0
            return []

        self._last_seen = now

        if self._active is not None:
            # Same meeting, possibly a different surface (Zoom client → tab).
            return []

        if self._candidate is None or self._candidate.provider != signal.provider:
            self._candidate = signal
            self._candidate_since = now
            return []

        if now - self._candidate_since >= self.min_seconds:
            self._active = self._candidate
            self._active_since = self._candidate_since
            self._candidate = None
            self._candidate_since = 0
            return [MeetingTransition("start", self._active, self._active_since)]

        return []
