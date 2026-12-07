"""Shared colour palettes for the Tkinter windows.

The dashboard (``reporting/dashboard_template.py``) offers three palettes —
light, dark and warm — chosen in Settings. The native windows used to ignore
that choice and hard-code a light palette, so picking "dark" gave a dark
dashboard and bright white dialogs.

This module is the single source of truth for the desktop side. The token
values are copied from the dashboard CSS so both surfaces move together, and
``set_active_theme`` is called once at startup and again whenever Settings is
saved, so a theme change applies to the next window that opens without a
restart.

Widgets pick their colours through the module-level ``UI`` proxy, which reads
the active palette on every attribute access. A dialog therefore never holds a
stale palette from the moment it was imported.
"""

from __future__ import annotations

import logging
import tkinter as tk
from dataclasses import dataclass
from tkinter import ttk
from typing import Any

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Palette:
    """The subset of dashboard tokens the desktop windows need."""

    #: Window background (dashboard ``--bg``).
    bg: str
    #: Card / panel background (dashboard ``--surface``).
    card: str
    #: Muted surface used for secondary buttons and tracks (``--surface-3``).
    surface_3: str
    border: str
    text: str
    muted: str
    accent: str
    #: Positive / confirmation green.
    primary: str
    danger: str
    #: Header band. Brand navy in light and warm, panel colour in dark.
    navy: str
    on_navy: str
    on_navy_muted: str
    #: Slightly lifted navy for badges and hover states on the header band.
    navy_soft: str
    #: Entry / combobox fill.
    field: str
    #: Hover fill for secondary buttons.
    hover: str
    #: Tinted bands for the info / success / error dialog headers.
    info_bg: str
    success_bg: str
    danger_bg: str


# Values mirror the CSS tokens in dashboard_template.py. Change them there and
# here in the same commit, or the two surfaces drift apart again.
PALETTES: dict[str, Palette] = {
    "light": Palette(
        bg="#f4f5f7",
        card="#ffffff",
        surface_3="#f1f3f5",
        border="#e4e7eb",
        text="#1b1f24",
        muted="#5a6472",
        accent="#1f6feb",
        primary="#16a34a",
        danger="#991b1b",
        navy="#0f2b48",
        on_navy="#ffffff",
        on_navy_muted="#9db3c8",
        navy_soft="#1d4d7c",
        field="#fbfcfd",
        hover="#e8ebef",
        info_bg="#eff6ff",
        success_bg="#f0fdf4",
        danger_bg="#fef2f2",
    ),
    "dark": Palette(
        bg="#0e1116",
        card="#151a21",
        surface_3="#1b222c",
        border="#232a33",
        text="#e6eaf0",
        muted="#9ba5b4",
        accent="#2f81f7",
        primary="#2e8b5f",
        danger="#a33a35",
        navy="#1b222c",
        on_navy="#e6eaf0",
        on_navy_muted="#9ba5b4",
        navy_soft="#232a33",
        field="#171d25",
        hover="#232a33",
        info_bg="#16212e",
        success_bg="#16241c",
        danger_bg="#2a1a1a",
    ),
    "warm": Palette(
        bg="#f8f3ea",
        card="#fffdfa",
        surface_3="#f2eade",
        border="#e8dfd2",
        text="#2b2622",
        muted="#6e6357",
        accent="#0f6e56",
        primary="#15803d",
        danger="#a32d2d",
        navy="#4a3728",
        on_navy="#fffaf3",
        on_navy_muted="#d8c7b4",
        navy_soft="#63482f",
        field="#fdf9f2",
        hover="#ece1d2",
        info_bg="#f3f0e6",
        success_bg="#eef6ea",
        danger_bg="#fbeeea",
    ),
}

DEFAULT_THEME = "light"
_active_theme = DEFAULT_THEME


def normalize_theme(value: Any) -> str:
    """Return a known palette name, falling back to the default."""
    name = str(value or "").strip().lower()
    return name if name in PALETTES else DEFAULT_THEME


def set_active_theme(value: Any) -> str:
    """Remember the palette the dashboard is using. Returns the applied name."""
    global _active_theme
    _active_theme = normalize_theme(value)
    return _active_theme


def active_theme() -> str:
    return _active_theme


def palette(name: Any = None) -> Palette:
    return PALETTES[normalize_theme(name) if name is not None else _active_theme]


def palette_for(config: Any = None) -> Palette:
    """Resolve the palette from a ``Config`` object, or from the active theme."""
    if config is None:
        return palette()
    return palette(getattr(config, "dashboard_theme", _active_theme))


class _ThemeProxy:
    """``UI.card`` style access to the *current* palette.

    Dialogs reference ``UI`` at build time, so they always paint with the theme
    that is active when the window opens rather than the one imported at
    start-up.
    """

    def __getattr__(self, name: str) -> str:
        try:
            return getattr(palette(), name)
        except AttributeError as exc:  # pragma: no cover - programming error
            raise AttributeError(f"Unknown theme token: {name}") from exc


UI = _ThemeProxy()


def apply_ttk_theme(root: tk.Misc, pal: Palette | None = None) -> bool:
    """Restyle the shared ttk widgets to match the palette.

    The native Windows ttk theme ignores background colours, so a dark dialog
    would still show light entries and buttons. ``clam`` honours them, but it
    also drops the native look — which is why it is only applied when the
    palette is *not* light. The light theme keeps the platform widgets exactly
    as they were.

    Returns True when a restyle was applied.
    """
    pal = pal or palette()
    if normalize_theme(_active_theme) == "light":
        return False
    try:
        style = ttk.Style(root)
    except tk.TclError:  # pragma: no cover - no Tk interpreter
        return False
    try:
        style.theme_use("clam")
    except tk.TclError:  # pragma: no cover - theme not shipped
        return False
    try:
        style.configure(
            ".",
            background=pal.bg,
            foreground=pal.text,
            fieldbackground=pal.field,
            bordercolor=pal.border,
            lightcolor=pal.card,
            darkcolor=pal.border,
            troughcolor=pal.surface_3,
            selectbackground=pal.accent,
            selectforeground="#ffffff",
        )
        style.configure("TFrame", background=pal.bg)
        style.configure("TLabel", background=pal.bg, foreground=pal.text)
        style.configure("TButton", background=pal.surface_3, foreground=pal.text)
        style.map(
            "TButton",
            background=[("active", pal.hover), ("disabled", pal.bg)],
            foreground=[("disabled", pal.muted)],
        )
        style.configure(
            "TEntry",
            fieldbackground=pal.field,
            foreground=pal.text,
            insertcolor=pal.text,
        )
        style.configure(
            "TCombobox",
            fieldbackground=pal.field,
            foreground=pal.text,
            background=pal.surface_3,
            arrowcolor=pal.text,
        )
        style.map(
            "TCombobox",
            fieldbackground=[("readonly", pal.field)],
            foreground=[("readonly", pal.text)],
        )
        for widget in ("TRadiobutton", "TCheckbutton"):
            style.configure(widget, background=pal.bg, foreground=pal.text)
            style.map(widget, background=[("active", pal.bg)])
        style.configure("TProgressbar", background=pal.accent, troughcolor=pal.surface_3)
        style.configure("TSeparator", background=pal.border)
    except tk.TclError as exc:  # pragma: no cover - defensive
        logger.debug("Could not apply ttk palette: %s", exc)
        return False
    return True
