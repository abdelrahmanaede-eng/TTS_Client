"""Clock times the way people read them: ``1:05 PM``, not ``13:05``.

The app used to print ``%H:%M`` everywhere — ``16:00``, ``17:30``. On a timeline
that is the wall clock of a timesheet, not of a day: the employee has to subtract
twelve in their head before they recognise "four o'clock". Every user-facing
clock string goes through :func:`fmt_clock` so there is one place to change and
one place to test.

**Not** for machine output: log lines, API payloads (UTC ISO-8601), database
stamps and the shift-window logs keep 24 hours, because a log read at 2 AM must
not be ambiguous.

The suffix follows the language: ``AM``/``PM`` in English, ``ص``/``م`` in Arabic
(the same pair an Egyptian reader sees on a receipt).
"""

from __future__ import annotations

from datetime import datetime

#: ``(am, pm)`` per language. Arabic first letters of صباحاً / مساءً.
_SUFFIXES: dict[str, tuple[str, str]] = {
    "en": ("AM", "PM"),
    "ar": ("ص", "م"),
}

DEFAULT_LANG = "en"


def _suffixes(lang: str | None) -> tuple[str, str]:
    key = str(lang or DEFAULT_LANG).strip().lower()
    return _SUFFIXES.get(key, _SUFFIXES[DEFAULT_LANG])


def fmt_clock(value: datetime, lang: str | None = DEFAULT_LANG, *, seconds: bool = False) -> str:
    """Return ``value`` as a 12-hour clock string.

    ``13:05`` → ``"1:05 PM"`` (``"1:05 م"`` in Arabic). Midnight is
    ``"12:00 AM"`` and noon is ``"12:00 PM"`` — never ``"0:00"``, which is the
    one case a modulo alone gets wrong.

    >>> from datetime import datetime
    >>> fmt_clock(datetime(2026, 12, 11, 0, 0))
    '12:00 AM'
    >>> fmt_clock(datetime(2026, 12, 11, 12, 0))
    '12:00 PM'
    >>> fmt_clock(datetime(2026, 12, 11, 16, 5))
    '4:05 PM'
    """
    am, pm = _suffixes(lang)
    hour = value.hour % 12 or 12
    text = f"{hour}:{value.minute:02d}"
    if seconds:
        text = f"{text}:{value.second:02d}"
    return f"{text} {am if value.hour < 12 else pm}"


def fmt_clock_hour(hour: int, lang: str | None = DEFAULT_LANG) -> str:
    """Return a whole hour of the day as a label (``14`` → ``"2 PM"``).

    Used for chart axes, where the minutes are always ``:00`` and repeating them
    on every tick only makes the axis wider.
    """
    am, pm = _suffixes(lang)
    hour = int(hour) % 24
    display = hour % 12 or 12
    return f"{display} {am if hour < 12 else pm}"
