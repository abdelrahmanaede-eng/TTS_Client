"""Tkinter dialogs for TimeTracker.

Runs on a dedicated single UI thread with a thread-safe message queue.
All dialogs are instantiated as Toplevel windows off a hidden master root,
ensuring 100% thread safety without random Tcl crashes or freezing.

Provides:
- Transparency & Privacy Consent Dialog (first run)
- Settings Dialog (language, app tracking, support actions)
- Retroactive Past Meeting Dialog (add missed meetings)
- Meeting End Note Dialog (optional note for meetings)
- Pause Tracking Dialog (temporary personal use)
- About Dialog (Bussma branding)
"""

from __future__ import annotations

import ctypes
import logging
import queue
import re
import sys
import threading
import time
import uuid
import tkinter as tk
from tkinter import messagebox, ttk
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Callable

from time_tracker.core.calculator import format_duration_hm
from time_tracker.core.config import Config
from time_tracker.localization.clock import fmt_clock
from time_tracker.localization.i18n import t
from time_tracker.system.tts_api import TrackerProjectOption
from time_tracker.system.updater import safe_version_slug
from time_tracker.ui.theme import UI, apply_ttk_theme

#: The only server host the sign-in dialog treats as official.  Any other host
#: triggers a visible warning and an explicit confirmation before credentials
#: are sent to it (phishing / typo protection).
OFFICIAL_SERVER_HOST = "apiv2.bussma.com"


def _is_official_server(url: str) -> bool:
    try:
        from urllib.parse import urlsplit

        return (urlsplit(url).hostname or "").lower() == OFFICIAL_SERVER_HOST
    except ValueError:
        return False

logger = logging.getLogger(__name__)

# Single dedicated UI Thread and Message Queue
_ui_queue: queue.Queue = queue.Queue()
_ui_thread: threading.Thread | None = None
_ui_root: tk.Tk | None = None
_ui_lock = threading.Lock()
_root_ready = threading.Event()
_tk_available: bool = True

# Marks a Canvas created by make_scrollable so the wheel dispatcher can find it.
_SCROLL_CANVAS_ATTR = "_tt_scroll_canvas"
# Cached scrollbar pack side; apply_rtl mirrors it so _sync can re-pack correctly.
_SCROLLBAR_SIDE_ATTR = "_tt_scrollbar_side"

MB_OK = 0x00000000
MB_OKCANCEL = 0x00000001
MB_YESNO = 0x00000004
MB_ICONERROR = 0x00000010
MB_ICONQUESTION = 0x00000020
MB_ICONWARNING = 0x00000030
MB_ICONINFORMATION = 0x00000040
MB_TOPMOST = 0x00040000
MB_SETFOREGROUND = 0x00010000

IDOK = 1
IDCANCEL = 2
IDYES = 6
IDNO = 7


def win32_message_box(title: str, text: str, flags: int = 0) -> int:
    """Display native Windows MessageBoxW directly via Win32 API.
    
    Serves as a reliable fallback when Tcl/Tk is corrupted or missing on
    stripped/LTSC/WinPE Windows installations, with error details logged
    in timetracker.log.
    """
    if sys.platform == "win32":
        try:
            full_flags = flags | MB_TOPMOST | MB_SETFOREGROUND
            return int(ctypes.windll.user32.MessageBoxW(0, str(text), str(title), full_flags))
        except Exception as exc:
            logger.error("Win32 MessageBoxW fallback failed: %s", exc, exc_info=True)
    logger.info("[UI FALLBACK] %s: %s", title, text)
    return IDOK


def is_tkinter_available() -> bool:
    """Check if Tkinter is initialized and operational."""
    return _tk_available


_dialog_lock = threading.RLock()
_is_dialog_active = False
# Re-entrant: a dialog claims the flag and then refreshes its own heartbeat, both
# of which take this lock (a plain Lock deadlocks on the second acquire).
# Watchdog: the flag above must be refreshed by the dialog that owns it.  If
# the UI thread dies between setting the flag and running the dialog (or the
# process crashes mid-dialog), the flag would otherwise stay True forever and
# silently block every future popup.  Heartbeats arrive every 5s at worst, so
# a 60s silence means the owner is gone.
_dialog_heartbeat_ts: float = 0.0
_DIALOG_STALE_SECONDS = 60.0


def _touch_dialog_heartbeat() -> None:
    global _dialog_heartbeat_ts
    with _dialog_lock:
        _dialog_heartbeat_ts = time.monotonic()


def _dispatch_mousewheel(event: Any) -> str | None:
    """Scroll the scrollable panel under the pointer (BUG-06 fix).

    Tk does not bubble events to ancestor widgets, so one handler is installed
    with ``add="+"`` (never ``bind_all`` per panel, never ``unbind_all``) and
    walks up from the event widget to find the nearest scroll wrapper.  It is
    behaviourally scoped: widgets outside a registered panel, and native-
    scrolling widgets (lists, text, spinboxes, trees, combos), are left alone.
    """
    widget = event.widget
    if isinstance(widget, (tk.Listbox, tk.Text, tk.Spinbox, ttk.Treeview, ttk.Combobox)):
        return None
    delta = int(getattr(event, "delta", 0) or 0)
    if not delta:
        return None
    steps = -1 if delta > 0 else 1
    ancestor: Any = widget
    while ancestor is not None:
        canvas = getattr(ancestor, _SCROLL_CANVAS_ATTR, None)
        if canvas is not None:
            try:
                canvas.yview_scroll(steps, "units")
            except Exception:
                return None
            return "break"
        ancestor = getattr(ancestor, "master", None)
    return None


def _scroll_fraction_for_focus(
    top: float,
    bottom: float,
    viewport_h: float,
    content_h: float,
    current_top: float,
) -> float | None:
    """New yview fraction to reveal a focused widget, or None if already visible.

    Pure so keyboard-focus scrolling can be tested without a Tk display.
    """
    if viewport_h <= 0 or content_h <= 0:
        return None
    if top >= current_top and bottom <= current_top + viewport_h:
        return None
    visible = min(viewport_h, content_h)
    new_top = top if (bottom - top >= visible or top < current_top) else bottom - visible
    # Clamp to the last full page so yview never asks for an impossible offset.
    max_fraction = max(0.0, 1.0 - visible / content_h)
    return max(0.0, min(max_fraction, new_top / content_h))


def _ui_worker() -> None:
    global _ui_root, _tk_available
    try:
        _ui_root = tk.Tk()
        _ui_root.withdraw()  # Hidden master root window
        # Installed once, add="+" keeps any other wheel handler intact.
        _ui_root.bind_all("<MouseWheel>", _dispatch_mousewheel, add="+")
        _tk_available = True
        _root_ready.set()

        def _poll() -> None:
            try:
                while True:
                    task = _ui_queue.get_nowait()
                    func, args, kwargs = task
                    try:
                        func(*args, **kwargs)
                    except Exception as err:
                        logger.error("Exception in UI task %s: %s", func, err, exc_info=True)
                    finally:
                        _ui_queue.task_done()
            except queue.Empty:
                pass
            if _ui_root:
                _ui_root.after(50, _poll)

        _ui_root.after(50, _poll)
        _ui_root.mainloop()
    except Exception as exc:
        _tk_available = False
        _ui_root = None
        _root_ready.set()
        logger.error(
            "Tcl/Tk UI worker initialization or event loop failed: %s. "
            "Switching to native Windows MessageBoxW / console fallback. "
            "See timetracker.log for full details.",
            exc,
            exc_info=True,
        )
    finally:
        _ui_root = None


def get_ui_root() -> tk.Tk | None:
    """Return the hidden Tk root on which Toplevel windows are created."""
    return ensure_ui_thread()


def ensure_ui_thread() -> tk.Tk | None:
    """Ensure the dedicated UI thread is running and return the hidden root (or None if Tk unavailable)."""
    global _ui_thread
    if not _tk_available:
        return None
    with _ui_lock:
        if _ui_thread is None or not _ui_thread.is_alive():
            _root_ready.clear()
            _ui_thread = threading.Thread(target=_ui_worker, name="TimeTrackerUIThread", daemon=True)
            _ui_thread.start()
            _root_ready.wait(timeout=5.0)
            if not _tk_available:
                return None
    return _ui_root


def dispatch_to_ui(
    func: Callable[..., Any],
    *args: Any,
    fallback: Callable[[], None] | None = None,
    **kwargs: Any,
) -> None:
    """Queue a callable to run strictly inside the dedicated UI thread.

    BUG-05: when Tk cannot start, a bare worker would raise before firing the
    dialog's terminal callback. Dialogs that have a user-visible outcome pass
    ``fallback``, which is invoked exactly once on the caller thread instead.
    """
    root = ensure_ui_thread()
    if root is None or not _tk_available:
        logger.warning("Tkinter unavailable; using fallback for %s.", getattr(func, "__name__", str(func)))
        if fallback is not None:
            try:
                fallback()
            except Exception as exc:
                logger.error("Dialog fallback failed: %s", exc, exc_info=True)
        else:
            threading.Thread(target=func, args=args, kwargs=kwargs, daemon=True).start()
        return
    _ui_queue.put((func, args, kwargs))


def _unavailable_notice(message: str) -> None:
    """Tell the user (natively) why a dialog could not be shown (BUG-05)."""
    win32_message_box("TimeTracker", message, MB_ICONWARNING)


def stop_ui() -> None:
    """Terminate the dedicated UI thread cleanly."""
    if _ui_root:
        _ui_queue.put((_ui_root.quit, (), {}))


def is_dialog_showing() -> bool:
    """Return whether a blocking prompt is currently active on screen.

    Auto-clears the flag when its owner stopped heartbeating (dead UI thread).
    """
    global _is_dialog_active
    with _dialog_lock:
        if not _is_dialog_active:
            return False
        if time.monotonic() - _dialog_heartbeat_ts < _DIALOG_STALE_SECONDS:
            return True
        _is_dialog_active = False
    logger.warning("Stale dialog flag auto-cleared (owner dialog died without cleanup).")
    return False


# =====================================================================
# Win32 helpers for the always-on-top, non-activating presence popup
# =====================================================================

GWL_EXSTYLE = -20
WS_EX_NOACTIVATE = 0x08000000
WS_EX_TOOLWINDOW = 0x00000080
HWND_TOPMOST = -1
SWP_NOSIZE = 0x0001
SWP_NOMOVE = 0x0002
SWP_NOACTIVATE = 0x0010
SWP_SHOWWINDOW = 0x0040
MONITOR_DEFAULTTONEAREST = 2


class _Point(ctypes.Structure):
    _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]


class _Rect(ctypes.Structure):
    _fields_ = [
        ("left", ctypes.c_long),
        ("top", ctypes.c_long),
        ("right", ctypes.c_long),
        ("bottom", ctypes.c_long),
    ]


class _MonitorInfo(ctypes.Structure):
    _fields_ = [
        ("cbSize", ctypes.c_ulong),
        ("rcMonitor", _Rect),
        ("rcWork", _Rect),
        ("dwFlags", ctypes.c_ulong),
    ]


def setup_dpi_awareness() -> None:
    """Enable per-monitor DPI awareness before any Tk window is created (item 7)."""
    try:
        # PROCESS_PER_MONITOR_DPI_AWARE = 2 (Windows 8.1+)
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
        return
    except Exception:
        logger.debug("Ignored exception on a best-effort path", exc_info=True)
    try:
        ctypes.windll.user32.SetProcessDPIAware()
    except Exception as exc:
        logger.debug("Could not enable DPI awareness: %s", exc)


def get_cursor_monitor_workarea() -> tuple[int, int, int, int] | None:
    """Return (left, top, width, height) of the monitor containing the cursor."""
    if sys.platform != "win32":
        return None
    try:
        point = _Point()
        if not ctypes.windll.user32.GetCursorPos(ctypes.byref(point)):
            return None
        monitor = ctypes.windll.user32.MonitorFromPoint(point, MONITOR_DEFAULTTONEAREST)
        if not monitor:
            return None
        info = _MonitorInfo()
        info.cbSize = ctypes.sizeof(_MonitorInfo)
        if not ctypes.windll.user32.GetMonitorInfoW(monitor, ctypes.byref(info)):
            return None
        rect = info.rcWork
        width = int(rect.right - rect.left)
        height = int(rect.bottom - rect.top)
        if width <= 0 or height <= 0:
            return None
        return (int(rect.left), int(rect.top), width, height)
    except Exception:
        return None


# =====================================================================
# v1.3.2 – shared RTL / DPI helpers (audit items 1 and 2)
# =====================================================================

UI_FONT_CANDIDATES = ("Segoe UI", "Tahoma", "Arial")
_LRM = "\u200e"  # left-to-right mark
_RLM = "\u200f"  # right-to-left mark
_ASCII_RUN = re.compile(r"[A-Za-z0-9][A-Za-z0-9 .,:%/_\-+]*[A-Za-z0-9]|[A-Za-z0-9]")
_font_family_cache: str | None = None


def is_rtl(lang: str) -> bool:
    """True for Arabic locales ("ar", "AR", "ar-EG")."""
    return str(lang or "en").strip().lower().startswith("ar")


def rtl_layout(lang: str) -> dict[str, Any]:
    """The layout flags every dialog uses so English stays LTR and Arabic mirrors.

    Dialogs call ``apply_rtl(window, lang)`` which derives the same flags from the
    existing widgets, so both stay in step.
    """
    rtl = is_rtl(lang)
    return {
        "rtl": rtl,
        "anchor": "e" if rtl else "w",
        "justify": "right" if rtl else "left",
        "side": "right" if rtl else "left",
        "direction": _RLM if rtl else _LRM,
    }


def ui_font_family(lang: str = "en") -> str:
    """An Arabic-capable family (Segoe UI on Windows) with a graceful fallback."""
    global _font_family_cache
    if _font_family_cache:
        return _font_family_cache
    available: set[str] = set()
    try:
        from tkinter import font as tkfont

        available = set(tkfont.families())
    except Exception:
        available = set()
    for candidate in UI_FONT_CANDIDATES:
        if candidate in available:
            _font_family_cache = candidate
            return candidate
    _font_family_cache = UI_FONT_CANDIDATES[0]
    return _font_family_cache


def bidi_text(text: str, lang: str) -> str:
    """Wrap Latin words and numbers with LRM and anchor RTL lines with RLM."""
    if text is None:
        return text  # type: ignore[return-value]
    clean = str(text).replace(_LRM, "").replace(_RLM, "")
    if not is_rtl(lang):
        return clean
    lines = []
    for line in clean.split("\n"):
        wrapped = _ASCII_RUN.sub(lambda m: f"{_LRM}{m.group(0)}{_LRM}", line)
        lines.append(f"{_RLM}{wrapped}" if wrapped else "")
    return "\n".join(lines)


def strip_bidi(text: str) -> str:
    """Inverse of :func:`bidi_text` — remove the invisible LRM/RLM marks.

    Use it before comparing a displayed (bidi-wrapped) string against its raw
    value, e.g. the project name a Combobox shows vs. the name the Server sent.
    """
    if text is None:
        return text  # type: ignore[return-value]
    return str(text).replace(_LRM, "").replace(_RLM, "")


def selection_layout(kind: str, rtl: bool) -> list[tuple[str, dict[str, Any]]]:
    """Pure ttk layout for a check/radio button with the indicator mirrored."""
    side = "right" if rtl else "left"
    sticky = "e" if rtl else "w"
    return [
        (
            f"{kind}.padding",
            {
                "sticky": "nswe",
                "children": [
                    (f"{kind}.indicator", {"side": side, "sticky": ""}),
                    (
                        f"{kind}.focus",
                        {
                            "side": side,
                            "sticky": sticky,
                            "children": [(f"{kind}.label", {"sticky": "nswe"})],
                        },
                    ),
                ],
            },
        )
    ]


def configure_rtl_widget_styles(
    lang: str,
    prefix: str = "RTL",
    background: str | None = None,
) -> None:
    """Place ttk selection indicators on the right for Arabic (RTL).

    Classic ``tk.Checkbutton``/``Radiobutton`` always draw the indicator on the
    left, which is wrong for Arabic. A ttk layout override with the indicator
    packed on the right fixes it, and is reversible on a live language switch.

    ``prefix`` builds a private style family (e.g. ``SettingsRTL``) so one
    dialog can paint its controls on a card colour without changing every other
    window that uses the shared ``RTL`` family. ttk widgets always draw their
    own background, so a card-based layout needs this to avoid a grey box
    around every label.
    """
    rtl = is_rtl(lang)
    try:
        style = ttk.Style()
        for kind in ("Checkbutton", "Radiobutton"):
            name = f"{prefix}.T{kind}"
            style.layout(name, selection_layout(kind, rtl))
            if background is not None:
                style.configure(name, background=background)
                style.map(name, background=[("active", background)])
    except Exception as exc:
        logger.debug("Could not configure RTL selection styles: %s", exc)


def make_selection_widget(
    parent: tk.Misc,
    kind: str,
    *,
    text: str,
    variable: Any,
    lang: str,
    value: Any = None,
    command: Callable[[], None] | None = None,
    font: tuple[Any, ...] | None = None,
    options: dict[str, Any] | None = None,
    style_prefix: str = "RTL",
    background: str | None = None,
) -> ttk.Checkbutton | ttk.Radiobutton:
    """Create a check/radio button whose indicator mirrors with the language."""
    configure_rtl_widget_styles(lang, prefix=style_prefix, background=background)
    style = ttk.Style()
    style.configure(f"{style_prefix}.T{kind}", font=font or ("Segoe UI", 9))
    kwargs: dict[str, Any] = {"text": text, "variable": variable, "style": f"{style_prefix}.T{kind}"}
    if value is not None:
        kwargs["value"] = value
    if command is not None:
        kwargs["command"] = command
    for key in ("anchor", "justify", "padx", "pady", "state", "width"):
        if options and key in options:
            kwargs[key] = options[key]
    if kind == "Checkbutton":
        return ttk.Checkbutton(parent, **kwargs)
    return ttk.Radiobutton(parent, **kwargs)


def flip_side(side: str, lang: str) -> str:
    """Mirror a pack side for Arabic."""
    if not is_rtl(lang):
        return side
    return {"left": "right", "right": "left"}.get(side, side)


def flip_sticky(sticky: str, lang: str) -> str:
    """Mirror the horizontal part of a grid sticky value."""
    if not is_rtl(lang):
        return sticky
    return sticky.replace("w", "\x00").replace("e", "w").replace("\x00", "e")


def mirror_column(column: int, max_column: int, lang: str) -> int:
    """Mirror a grid column index inside its parent for Arabic."""
    return max_column - column if is_rtl(lang) else column


def compute_dialog_geometry(
    base_w: int,
    base_h: int,
    scale: float = 1.0,
    screen_w: int = 1920,
    screen_h: int = 1080,
) -> tuple[int, int]:
    """Scale a base dialog size for the screen DPI, capped at 90% of the screen."""
    width = max(240, int(round(base_w * scale)))
    height = max(160, int(round(base_h * scale)))
    max_w = max(240, int(screen_w * 0.9))
    max_h = max(160, int(screen_h * 0.9))
    return min(width, max_w), min(height, max_h)


def frame_scale(window: tk.Misc) -> float:
    """Effective DPI scale of the screen the window is on (1.0 at 96 dpi)."""
    try:
        return max(1.0, float(window.winfo_fpixels("1i")) / 96.0)
    except Exception:
        return 1.0


def fit_dialog(window: tk.Misc, base_w: int, base_h: int) -> tuple[int, int]:
    """Size a dialog from its base size + DPI, center it, and cap it to the screen.

    Also the single place where the shared ttk widgets pick up the active
    palette: every dialog calls this before it draws, and the call is a no-op
    on the light theme (which keeps the native platform widgets).
    """
    apply_ttk_theme(window)
    width, height = compute_dialog_geometry(
        base_w, base_h, frame_scale(window),
        window.winfo_screenwidth(), window.winfo_screenheight(),
    )
    workarea = get_cursor_monitor_workarea()
    if workarea:
        area_x, area_y, area_w, area_h = workarea
        x = area_x + (area_w - width) // 2
        y = area_y + (area_h - height) // 2
    else:
        x = (window.winfo_screenwidth() - width) // 2
        y = (window.winfo_screenheight() - height) // 2
    window.geometry(f"{width}x{height}+{max(0, x)}+{max(0, y)}")
    return width, height


def _wrap_label_to_width(label: tk.Label, margin: int = 4) -> None:
    """Wrap a label's text to the width it is given instead of clipping it.

    A Tk label never wraps on its own: a long line runs past the dialog edge
    and is cut off (the privacy notice lost the ends of its v2 sentences in
    both languages). The label must be packed with ``fill="x"`` so its width
    follows the dialog, DPI and the scrollbar.
    """
    def _on_configure(event: Any) -> None:
        width = max(120, int(event.width) - margin)
        try:
            if int(float(str(label.cget("wraplength")))) != width:
                label.configure(wraplength=width)
        except Exception:
            logger.debug("Ignored exception on a best-effort path", exc_info=True)

    label.bind("<Configure>", _on_configure, add="+")


def make_scrollable(parent: tk.Misc, bg: str | None = None) -> tuple[tk.Frame, tk.Frame]:
    """Canvas + scrollbar wrapper. Returns ``(inner_frame, outer_frame)``.

    ``outer_frame`` is what gets packed or added to a notebook; widgets are built
    into ``inner_frame`` so existing code keeps working unchanged.
    """
    bg = bg or UI.bg
    outer = tk.Frame(parent, bg=bg)
    canvas = tk.Canvas(outer, bg=bg, highlightthickness=0, bd=0)
    vbar = tk.Scrollbar(outer, orient="vertical", command=canvas.yview)
    canvas.configure(yscrollcommand=vbar.set)
    canvas.pack(side="left", fill="both", expand=True)
    vbar.pack(side="right", fill="y")

    inner = tk.Frame(canvas, bg=bg)
    window_id = canvas.create_window((0, 0), window=inner, anchor="nw")
    setattr(canvas, _SCROLL_CANVAS_ATTR, canvas)
    setattr(outer, _SCROLL_CANVAS_ATTR, canvas)
    setattr(canvas, _SCROLLBAR_SIDE_ATTR, "right")

    def _sync(_event: Any = None) -> None:
        bbox = canvas.bbox("all")
        if not bbox:
            return
        canvas.configure(scrollregion=bbox)
        # No reason to show a scrollbar when everything already fits (the
        # Holidays panel is short, yet used to show an empty outer bar).
        fits = (bbox[3] - bbox[1]) <= canvas.winfo_height() + 1
        if fits and vbar.winfo_ismapped():
            vbar.pack_forget()
        elif not fits and not vbar.winfo_ismapped():
            # Never hard-code "right": apply_rtl mirrors the vbar and caches the
            # new side on the canvas, so a heavy RTL panel keeps it on the left.
            vbar.pack(side=getattr(canvas, _SCROLLBAR_SIDE_ATTR, "right"), fill="y")

    def _resize(event: Any) -> None:
        canvas.itemconfigure(window_id, width=event.width)
        _sync()

    def _reveal_focused(event: Any) -> None:
        """Keyboard a11y: scroll a Tab-focused widget into view.

        Tk reports the focus event against the canvas *window item* (``inner``),
        not against the control that actually took focus, so the focused widget
        has to be looked up. Reading ``event.widget`` scrolled to ``inner``'s own
        position - the very top - which is why clicking any checkbox or radio
        button threw the panel back to the first card.
        """
        try:
            focused = canvas.focus_get()
        except Exception:
            focused = None
        if focused is None or focused is inner or focused is outer:
            return
        y = 0
        node: Any = focused
        while node is not None and node is not inner:
            try:
                y += int(node.winfo_y())
            except Exception:
                logger.debug("Ignored exception on a best-effort path", exc_info=True)
            node = getattr(node, "master", None)
        if node is not inner:
            return
        try:
            viewport = max(1, int(canvas.winfo_height()))
            box = canvas.bbox("all")
            content = max(1, (box[3] - box[1]) if box else int(inner.winfo_reqheight()))
            current_top = float(canvas.yview()[0]) * content
            fraction = _scroll_fraction_for_focus(
                y, y + max(1, int(focused.winfo_height())), viewport, content, current_top
            )
            if fraction is not None:
                canvas.yview_moveto(fraction)
        except Exception:
            return

    inner.bind("<Configure>", _sync)
    canvas.bind("<Configure>", _resize)
    inner.bind("<FocusIn>", _reveal_focused)
    outer.bind("<FocusIn>", _reveal_focused)
    return inner, outer


def _remember_layout(widget: tk.Misc) -> dict[str, Any]:
    """Store a widget's pre-RTL layout once so the mirror can be undone."""
    info = getattr(widget, "_tt_layout", None)
    if info is not None:
        return info
    manager = ""
    try:
        manager = widget.winfo_manager()
    except Exception:
        logger.debug("Ignored exception on a best-effort path", exc_info=True)
    original: dict[str, Any] = {"manager": manager}
    try:
        if manager == "pack":
            original["pack"] = widget.pack_info()
        elif manager == "grid":
            original["grid"] = widget.grid_info()
    except Exception:
        logger.debug("Ignored exception on a best-effort path", exc_info=True)
    for option in ("anchor", "justify"):
        try:
            original[option] = widget.cget(option)
        except Exception:
            logger.debug("Ignored exception on a best-effort path", exc_info=True)
    try:
        text_value = widget.cget("text")
        if text_value:
            # ttk::entry / ttk::spinbox / ttk::combobox report their
            # *textvariable name* from cget("text"). Writing that back through
            # the mirror would repoint the widget at a variable that does not
            # exist and blank the field, so anything bound to a variable keeps
            # no literal text here.
            bound_to_variable = ""
            try:
                bound_to_variable = str(widget.cget("textvariable") or "")
            except Exception:
                bound_to_variable = ""
            if not bound_to_variable:
                original["text"] = str(text_value)
    except Exception:
        logger.debug("Ignored exception on a best-effort path", exc_info=True)
    try:
        setattr(widget, "_tt_layout", original)
    except Exception:
        logger.debug("Ignored exception on a best-effort path", exc_info=True)
    return original


def apply_rtl(window: tk.Misc, lang: str) -> None:
    """Mirror a built widget tree for the given language (idempotent, reversible).

    English restores the original layout, so switching the language in Settings
    can call this again without rebuilding the window.
    """
    configure_rtl_widget_styles(lang)
    _apply_rtl_tree(window, lang)


def _apply_rtl_tree(parent: tk.Misc, lang: str) -> None:
    try:
        children = list(parent.winfo_children())
    except Exception:
        return
    max_column = 0
    for child in children:
        grid = _remember_layout(child).get("grid")
        if grid:
            try:
                max_column = max(max_column, int(grid.get("column", 0)))
            except Exception:
                logger.debug("Ignored exception on a best-effort path", exc_info=True)
    for child in children:
        _apply_rtl_widget(child, lang, max_column)
        _apply_rtl_tree(child, lang)


def _apply_rtl_widget(widget: tk.Misc, lang: str, max_column: int) -> None:
    info = _remember_layout(widget)
    rtl = is_rtl(lang)

    if "anchor" in info:
        try:
            widget.configure(anchor="e" if rtl else info["anchor"])
        except Exception:
            logger.debug("Ignored exception on a best-effort path", exc_info=True)
    if "justify" in info:
        try:
            widget.configure(justify="right" if rtl else info["justify"])
        except Exception:
            logger.debug("Ignored exception on a best-effort path", exc_info=True)
    if "text" in info:
        try:
            widget.configure(text=bidi_text(info["text"], lang))
        except Exception:
            logger.debug("Ignored exception on a best-effort path", exc_info=True)

    manager = info.get("manager")
    if manager == "pack" and "pack" in info:
        side = str(info["pack"].get("side", "top"))
        try:
            widget.pack_configure(side=flip_side(side, lang))
        except Exception:
            logger.debug("Ignored exception on a best-effort path", exc_info=True)
    elif manager == "grid" and "grid" in info:
        grid = info["grid"]
        try:
            column = int(grid.get("column", 0))
            sticky = str(grid.get("sticky", ""))
            widget.grid_configure(
                column=mirror_column(column, max_column, lang),
                sticky=flip_sticky(sticky, lang),
            )
        except Exception:
            logger.debug("Ignored exception on a best-effort path", exc_info=True)

    # Keep the scroll wrapper's cached side in step with the live mirror, so a
    # hidden scrollbar reappears on the correct side after an Arabic switch.
    if hasattr(widget, _SCROLL_CANVAS_ATTR) and hasattr(widget, _SCROLLBAR_SIDE_ATTR):
        setattr(widget, _SCROLLBAR_SIDE_ATTR, "left" if rtl else "right")


def _window_handle(root: tk.Misc) -> int:
    try:
        parent = ctypes.windll.user32.GetParent(root.winfo_id())
        return int(parent) or int(root.winfo_id())
    except Exception:
        return 0


def make_window_non_activating(root: tk.Misc) -> None:
    """Make a window topmost without ever stealing keyboard focus.

    ``WS_EX_NOACTIVATE`` keeps the user's typing in the application they are
    working in; the presence popup is dismissed by the global input poll or by a
    mouse click on the button.
    """
    if sys.platform != "win32":
        return
    hwnd = _window_handle(root)
    if not hwnd:
        return
    try:
        ex_style = int(ctypes.windll.user32.GetWindowLongW(hwnd, GWL_EXSTYLE))
        ctypes.windll.user32.SetWindowLongW(
            hwnd, GWL_EXSTYLE, ex_style | WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW
        )
    except Exception:
        logger.debug("Ignored exception on a best-effort path", exc_info=True)
    reassert_topmost(root, show=True)


def reassert_topmost(root: tk.Misc, show: bool = False) -> None:
    """Re-apply HWND_TOPMOST without activating (needed above fullscreen apps)."""
    if sys.platform != "win32":
        return
    hwnd = _window_handle(root)
    if not hwnd:
        return
    flags = SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE | (SWP_SHOWWINDOW if show else 0)
    try:
        ctypes.windll.user32.SetWindowPos(hwnd, HWND_TOPMOST, 0, 0, 0, 0, flags)
    except Exception:
        logger.debug("Ignored exception on a best-effort path", exc_info=True)


# =====================================================================
# 0. Active Presence Check ("Are You Active?")
# =====================================================================

def show_active_check_dialog_async(
    on_confirmed: Callable[[], None],
    on_timeout: Callable[[], None] | None = None,
    timeout_seconds: int = 60,
    lang: str = "en",
) -> None:
    """Show Cattr-style 'Are you active?' presence check popup."""
    global _is_dialog_active

    with _dialog_lock:
        if _is_dialog_active:
            return
        _is_dialog_active = True
        _touch_dialog_heartbeat()

    def _release_dialog_flag() -> None:
        """Release the single-dialog flag however the popup ends (P0-6)."""
        global _is_dialog_active
        with _dialog_lock:
            _is_dialog_active = False

    def _show() -> None:
        closed = False

        def cleanup() -> None:
            _release_dialog_flag()

        try:
            # Play a soft alert chime
            try:
                import winsound
                winsound.MessageBeep(winsound.MB_ICONASTERISK)
            except Exception:
                logger.debug("Ignored exception on a best-effort path", exc_info=True)

            master = ensure_ui_thread()
            root = tk.Toplevel(master)
            root.title(t("active_dialog_title", lang))
            root.resizable(False, False)
            root.attributes("-topmost", True)

            # v1.3.2: sized from the screen DPI and centered on the cursor monitor.
            fit_dialog(root, 360, 180)
            root.configure(bg=UI.card)

            # Show above fullscreen apps (Teams/Zoom/PowerPoint) without taking
            # keyboard focus away from whatever the user is typing in.
            apply_rtl(root, lang)
            root.update_idletasks()
            make_window_non_activating(root)

            header_frame = tk.Frame(root, bg=UI.info_bg, padx=15, pady=10)
            header_frame.pack(fill="x")

            tk.Label(
                header_frame,
                text="🔔 " + t("active_dialog_prompt", lang),
                font=("Segoe UI", 11, "bold"),
                bg=UI.info_bg,
                fg="#1d4ed8",
            ).pack(anchor="center")

            tk.Label(
                root,
                text=t("active_dialog_sub", lang),
                font=("Segoe UI", 8),
                bg=UI.card,
                fg=UI.muted,
                wraplength=320,
                justify="center",
            ).pack(anchor="center", pady=(12, 10), padx=15)

            def do_confirm() -> None:
                nonlocal closed
                if closed:
                    return
                closed = True
                cleanup()
                try:
                    root.destroy()
                except Exception:
                    logger.debug("Ignored exception on a best-effort path", exc_info=True)
                try:
                    on_confirmed()
                except Exception as e:
                    logger.error("Error in on_confirmed callback: %s", e)

            def do_timeout() -> None:
                nonlocal closed
                if closed:
                    return
                closed = True
                cleanup()
                try:
                    root.destroy()
                except Exception:
                    logger.debug("Ignored exception on a best-effort path", exc_info=True)
                if on_timeout:
                    try:
                        on_timeout()
                    except Exception as e:
                        logger.error("Error in on_timeout callback: %s", e)

            btn_frame = tk.Frame(root, bg=UI.card)
            btn_frame.pack(pady=8)

            confirm_btn = tk.Button(
                btn_frame,
                text=t("active_btn_confirm", lang),
                font=("Segoe UI", 10, "bold"),
                bg="#2563eb",
                fg="#ffffff",
                activebackground="#1d4ed8",
                activeforeground="#ffffff",
                relief="flat",
                cursor="hand2",
                padx=16,
                pady=6,
                command=do_confirm,
            )
            confirm_btn.pack()

            root.bind("<Return>", lambda e: do_confirm())
            root.bind("<space>", lambda e: do_confirm())
            root.protocol("WM_DELETE_WINDOW", do_timeout)

            # Never focus_force(): the popup must not capture the user's typing.
            reassert_topmost(root, show=True)

            # Input polling loop (every 200 ms).  A monotonic clock is used for the
            # timeout so a sleep/wake cycle can never make the remaining time
            # negative, and the popup is re-asserted above fullscreen windows twice
            # per second (display changes, lock/unlock, fullscreen apps).
            start_wall = time.monotonic()
            last_topmost_assert = 0.0

            class LASTINPUTINFO_POPUP(ctypes.Structure):
                _fields_ = [("cbSize", ctypes.c_uint), ("dwTime", ctypes.c_uint)]

            def _poll_input() -> None:
                nonlocal last_topmost_assert
                if closed:
                    return

                _touch_dialog_heartbeat()

                # Check timeout
                if (time.monotonic() - start_wall) >= timeout_seconds:
                    do_timeout()
                    return

                try:
                    lii = LASTINPUTINFO_POPUP()
                    lii.cbSize = ctypes.sizeof(LASTINPUTINFO_POPUP)
                    if ctypes.windll.user32.GetLastInputInfo(ctypes.byref(lii)):
                        sys_ticks = int(ctypes.windll.kernel32.GetTickCount64())
                        idle_ms = (sys_ticks & 0xFFFFFFFF) - int(lii.dwTime)
                        if idle_ms < 0:
                            idle_ms += 0x100000000
                        if (idle_ms / 1000.0) < 1.0:
                            do_confirm()
                            return
                except Exception:
                    logger.debug("Ignored exception on a best-effort path", exc_info=True)

                now_mono = time.monotonic()
                if (now_mono - last_topmost_assert) >= 0.5:
                    last_topmost_assert = now_mono
                    try:
                        reassert_topmost(root)
                        root.lift()
                    except Exception:
                        logger.debug("Ignored exception on a best-effort path", exc_info=True)

                try:
                    root.after(200, _poll_input)
                except Exception:
                    logger.debug("Ignored exception on a best-effort path", exc_info=True)

            root.after(200, _poll_input)

        except Exception as exc:
            cleanup()
            logger.error("Error displaying active check dialog: %s", exc)
            # Ensure the tracker's state machine is notified (treat as timeout)
            # so _active_check_popup_showing is released and idle mode engaged.
            if on_timeout is not None:
                try:
                    on_timeout()
                except Exception as cb_exc:
                    logger.error("Error in active check timeout callback: %s", cb_exc)

    try:
        dispatch_to_ui(_show)
    except Exception as exc:
        # UI thread could not be created/queued: never leave the flag set,
        # otherwise every future popup would be silently blocked.
        _release_dialog_flag()
        if on_timeout is not None:
            try:
                on_timeout()
            except Exception as cb_exc:
                logger.error("Error in active check timeout callback: %s", cb_exc)
        logger.error("Could not dispatch active check dialog to UI thread: %s", exc)


def show_smart_meeting_prompt_async(
    app_label: str,
    on_start: Callable[[], None],
    on_ignore: Callable[[], None] | None = None,
    lang: str = "en",
    timeout_seconds: int = 30,
) -> None:
    """Show non-intrusive smart meeting prompt offering 1-click meeting start.
    
    Includes native Win32 MessageBoxW fallback if Tcl/Tk is broken or unavailable.
    """
    global _is_dialog_active
    with _dialog_lock:
        if _is_dialog_active:
            return
        _is_dialog_active = True
        _touch_dialog_heartbeat()

    def cleanup() -> None:
        global _is_dialog_active
        with _dialog_lock:
            _is_dialog_active = False

    def _native_fallback() -> None:
        cleanup()
        title = t("smart_meeting_title", lang)
        msg = t("smart_meeting_prompt", lang, app=app_label)
        res = win32_message_box(title, msg, MB_YESNO | MB_ICONQUESTION)
        if res == IDYES:
            try:
                on_start()
            except Exception as e:
                logger.error("Error in on_start meeting callback: %s", e)
        else:
            if on_ignore:
                try:
                    on_ignore()
                except Exception as e:
                    logger.error("Error in on_ignore meeting callback: %s", e)

    if not _tk_available:
        threading.Thread(target=_native_fallback, daemon=True).start()
        return

    def _show() -> None:
        closed = False
        try:
            master = ensure_ui_thread()
            if master is None or not _tk_available:
                _native_fallback()
                return

            root = tk.Toplevel(master)
            root.title(t("smart_meeting_title", lang))
            root.resizable(False, False)
            root.attributes("-topmost", True)
            fit_dialog(root, 380, 190)
            root.configure(bg=UI.card)
            apply_rtl(root, lang)
            make_window_non_activating(root)

            # Header
            header_frame = tk.Frame(root, bg=UI.success_bg, padx=15, pady=10)
            header_frame.pack(fill="x")
            title_lbl = tk.Label(
                header_frame,
                text="📹 " + t("smart_meeting_title", lang),
                font=("Segoe UI", 11, "bold"),
                bg=UI.success_bg,
                fg="#166534",
            )
            title_lbl.pack(anchor="w" if lang != "ar" else "e")

            # Body text
            body_frame = tk.Frame(root, bg=UI.card, padx=15, pady=12)
            body_frame.pack(fill="both", expand=True)
            msg_text = t("smart_meeting_prompt", lang, app=app_label)
            prompt_lbl = tk.Label(
                body_frame,
                text=msg_text,
                font=("Segoe UI", 9),
                bg=UI.card,
                fg=UI.text,
                wraplength=340,
                justify="left" if lang != "ar" else "right",
            )
            prompt_lbl.pack(anchor="w" if lang != "ar" else "e")

            def do_start() -> None:
                nonlocal closed
                if closed:
                    return
                closed = True
                cleanup()
                try:
                    root.destroy()
                except Exception:
                    logger.debug("Ignored exception on a best-effort path", exc_info=True)
                try:
                    on_start()
                except Exception as e:
                    logger.error("Error in on_start: %s", e)

            def do_ignore() -> None:
                nonlocal closed
                if closed:
                    return
                closed = True
                cleanup()
                try:
                    root.destroy()
                except Exception:
                    logger.debug("Ignored exception on a best-effort path", exc_info=True)
                if on_ignore:
                    try:
                        on_ignore()
                    except Exception as e:
                        logger.error("Error in on_ignore: %s", e)

            # Wire the window-close button to the ignore path now that it is defined.
            root.protocol("WM_DELETE_WINDOW", do_ignore)

            # Buttons
            btn_frame = tk.Frame(root, bg=UI.card, padx=15, pady=10)
            btn_frame.pack(fill="x")

            start_btn = tk.Button(
                btn_frame,
                text="▶ " + t("smart_meeting_start", lang),
                font=("Segoe UI", 9, "bold"),
                bg="#16a34a",
                fg="#ffffff",
                activebackground="#15803d",
                activeforeground="#ffffff",
                relief="flat",
                padx=14,
                pady=5,
                cursor="hand2",
                command=do_start,
            )
            start_btn.pack(side="left" if lang != "ar" else "right", padx=5)

            ignore_btn = tk.Button(
                btn_frame,
                text=t("smart_meeting_ignore", lang),
                font=("Segoe UI", 9),
                bg=UI.surface_3,
                fg=UI.text,
                activebackground=UI.hover,
                activeforeground=UI.text,
                relief="flat",
                padx=12,
                pady=5,
                cursor="hand2",
                command=do_ignore,
            )
            ignore_btn.pack(side="right" if lang != "ar" else "left", padx=5)

            # Auto close after timeout
            root.after(timeout_seconds * 1000, do_ignore)

            def _heartbeat() -> None:
                if closed:
                    return
                _touch_dialog_heartbeat()
                try:
                    root.after(5000, _heartbeat)
                except Exception:
                    logger.debug("Ignored exception on a best-effort path", exc_info=True)

            _touch_dialog_heartbeat()
            root.after(5000, _heartbeat)

        except Exception as exc:
            logger.error("Tkinter error creating smart meeting dialog: %s. Using fallback.", exc, exc_info=True)
            _native_fallback()

    try:
        dispatch_to_ui(_show)
    except Exception as exc:
        logger.error("Could not dispatch smart meeting prompt to UI: %s. Executing fallback.", exc, exc_info=True)
        _native_fallback()


# =====================================================================
# 2. Meeting End Note Dialog
# =====================================================================

def show_meeting_end_note_dialog_async(
    duration_min: int,
    on_submit: Callable[[str], None],
    lang: str = "en",
) -> None:
    """Prompt for an optional note when ending a meeting."""
    def _show() -> None:
        try:
            master = ensure_ui_thread()
            if not _tk_available or master is None:
                raise RuntimeError("Tkinter unavailable")
            root = tk.Toplevel(master)
            root.title(t("note_dialog_title", lang))
            root.resizable(False, False)
            root.attributes("-topmost", True)

            fit_dialog(root, 420, 200)
            root.configure(bg=UI.bg)

            tk.Label(
                root,
                text=t("note_dialog_prompt", lang, duration=f"{duration_min} min"),
                font=("Segoe UI", 10, "bold"),
                bg=UI.bg,
                fg="#28a745",
                justify="center",
            ).pack(pady=(15, 5))

            note_entry = tk.Entry(root, font=("Segoe UI", 10), width=36)
            note_entry.pack(pady=8, padx=20)
            note_entry.focus_set()

            btn_frame = tk.Frame(root, bg=UI.bg)
            btn_frame.pack(pady=8)

            def on_save() -> None:
                note_text = note_entry.get().strip()
                root.destroy()
                on_submit(note_text)

            def on_skip() -> None:
                root.destroy()
                on_submit("")

            tk.Button(
                btn_frame,
                text=t("note_save", lang),
                font=("Segoe UI", 9, "bold"),
                width=12,
                bg="#007bff",
                fg="#ffffff",
                relief="flat",
                command=on_save,
            ).pack(side="left", padx=5)

            tk.Button(
                btn_frame,
                text=t("note_skip", lang),
                font=("Segoe UI", 9),
                width=10,
                bg=UI.surface_3,
                relief="flat",
                command=on_skip,
            ).pack(side="left", padx=5)

            root.bind("<Return>", lambda e: on_save())
            root.protocol("WM_DELETE_WINDOW", on_skip)
            apply_rtl(root, lang)
            root.update_idletasks()
            req_h = root.winfo_reqheight()
            if req_h > root.winfo_height():
                root.geometry(f"{root.winfo_width()}x{req_h}")
            root.lift()

        except Exception as exc:
            logger.error("Error showing meeting note dialog: %s", exc)
            try:
                on_submit("")
            except Exception as cb_exc:
                logger.error("Error in meeting note submit callback: %s", cb_exc)

    dispatch_to_ui(_show)


# =====================================================================
# 3. Retroactive Past Meeting Dialog
# =====================================================================

def show_past_meeting_dialog_async(
    on_submit: Callable[[str, str, str, str, str], None],
    lang: str = "en",
) -> None:
    """Dialog to add a missed meeting retroactively.

    ``on_submit(date_str, start_time_str, end_time_str, note, reason)``
    """
    def _show() -> None:
        try:
            master = ensure_ui_thread()
            if not _tk_available or master is None:
                raise RuntimeError("Tkinter unavailable")
            root = tk.Toplevel(master)
            root.title(t("past_dialog_title", lang))
            root.resizable(False, False)
            root.attributes("-topmost", True)

            fit_dialog(root, 460, 400)
            root.configure(bg=UI.bg)

            tk.Label(
                root,
                text=t("past_dialog_title", lang),
                font=("Segoe UI", 11, "bold"),
                bg=UI.bg,
                fg=UI.text,
            ).pack(pady=(12, 10))

            form = tk.Frame(root, bg=UI.bg)
            form.pack(padx=20, pady=5)

            # Date
            tk.Label(form, text=t("past_label_date", lang), font=("Segoe UI", 9), bg=UI.bg).grid(row=0, column=0, sticky="e", pady=4, padx=5)
            date_entry = tk.Entry(form, font=("Segoe UI", 9), width=18)
            date_entry.insert(0, date.today().isoformat())
            date_entry.grid(row=0, column=1, sticky="w", pady=4, padx=5)

            # Start time
            tk.Label(form, text=t("past_label_start", lang), font=("Segoe UI", 9), bg=UI.bg).grid(row=1, column=0, sticky="e", pady=4, padx=5)
            start_entry = tk.Entry(form, font=("Segoe UI", 9), width=18)
            start_entry.insert(0, "10:00")
            start_entry.grid(row=1, column=1, sticky="w", pady=4, padx=5)

            # End time
            tk.Label(form, text=t("past_label_end", lang), font=("Segoe UI", 9), bg=UI.bg).grid(row=2, column=0, sticky="e", pady=4, padx=5)
            end_entry = tk.Entry(form, font=("Segoe UI", 9), width=18)
            end_entry.insert(0, "11:00")
            end_entry.grid(row=2, column=1, sticky="w", pady=4, padx=5)

            # Note
            tk.Label(form, text=t("past_label_note", lang), font=("Segoe UI", 9), bg=UI.bg).grid(row=3, column=0, sticky="e", pady=4, padx=5)
            note_entry = tk.Entry(form, font=("Segoe UI", 9), width=24)
            note_entry.grid(row=3, column=1, sticky="w", pady=4, padx=5)

            tk.Label(
                form, text=t("past_label_reason", lang), font=("Segoe UI", 9), bg=UI.bg
            ).grid(row=4, column=0, sticky="e", pady=4, padx=5)
            if lang == "ar":
                past_reasons = ["إنجاز مشروع", "حالة طارئة", "تعويض ساعات", "عمل عام"]
            else:
                past_reasons = ["Project Work", "Urgent Emergency", "Work Compensation", "General Work"]
            past_reason_var = tk.StringVar(value=past_reasons[0])
            ttk.Combobox(
                form,
                textvariable=past_reason_var,
                values=past_reasons,
                state="readonly",
                width=22,
                font=("Segoe UI", 9),
            ).grid(row=4, column=1, sticky="w", pady=4, padx=5)

            def on_add() -> None:
                d_str = date_entry.get().strip()
                s_str = start_entry.get().strip()
                e_str = end_entry.get().strip()
                n_str = note_entry.get().strip()

                try:
                    dt_s = datetime.strptime(f"{d_str} {s_str}", "%Y-%m-%d %H:%M")
                    dt_e = datetime.strptime(f"{d_str} {e_str}", "%Y-%m-%d %H:%M")
                    # B16: reject dates that would break timestamp arithmetic.
                    if dt_s.date() < date(1970, 1, 2) or dt_s.date() > date.today():
                        messagebox.showerror("Error", t("past_err_date_range", lang), parent=root)
                        return
                    if dt_e <= dt_s:
                        messagebox.showerror("Error", t("past_err_time", lang), parent=root)
                        return
                    root.destroy()
                    on_submit(d_str, s_str, e_str, n_str, past_reason_var.get())
                except ValueError:
                    messagebox.showerror(
                        "Invalid Format",
                        t("past_err_format", lang),
                        parent=root,
                    )

            btn_frame = tk.Frame(root, bg=UI.bg)
            btn_frame.pack(pady=15)

            tk.Button(
                btn_frame,
                text=t("past_btn_add", lang),
                font=("Segoe UI", 9, "bold"),
                width=14,
                bg="#28a745",
                fg="#ffffff",
                relief="flat",
                command=on_add,
            ).pack(side="left", padx=5)

            tk.Button(
                btn_frame,
                text=t("past_btn_cancel", lang),
                font=("Segoe UI", 9),
                width=10,
                bg=UI.surface_3,
                relief="flat",
                command=root.destroy,
            ).pack(side="left", padx=5)

            apply_rtl(root, lang)
            root.update_idletasks()
            req_h = root.winfo_reqheight()
            if req_h > root.winfo_height():
                root.geometry(f"{root.winfo_width()}x{req_h}")
            root.lift()

        except Exception as exc:
            logger.error("Error in past meeting dialog: %s", exc)

    dispatch_to_ui(
        _show,
        fallback=lambda: (
            _unavailable_notice("Dialog unavailable — the past meeting was not added."),
            on_submit(None, None, None, None, None, None),
        ),
    )


# =====================================================================
# 4. Pause Tracking Dialog
# =====================================================================

def show_pause_dialog_async(
    on_pause_selected: Callable[[int], None],
    lang: str = "en",
) -> None:
    """Dialog to temporarily pause tracking for personal computer use.

    on_pause_selected(duration_minutes). 0 means until manually resumed.
    """
    def _show() -> None:
        try:
            master = ensure_ui_thread()
            if not _tk_available or master is None:
                raise RuntimeError("Tkinter unavailable")
            root = tk.Toplevel(master)
            root.title(t("pause_dialog_title", lang))
            root.resizable(False, False)
            root.attributes("-topmost", True)

            fit_dialog(root, 440, 350)
            root.configure(bg=UI.card)

            header_frame = tk.Frame(root, bg=UI.danger_bg, padx=20, pady=12)
            header_frame.pack(fill="x")

            tk.Label(
                header_frame,
                text="⏸ " + t("pause_dialog_title", lang),
                font=("Segoe UI", 12, "bold"),
                bg=UI.danger_bg,
                fg="#b91c1c",
            ).pack(anchor="center")

            tk.Label(
                header_frame,
                text=t("pause_prompt", lang),
                font=("Segoe UI", 8),
                bg=UI.danger_bg,
                fg=UI.muted,
                wraplength=390,
                justify="center",
            ).pack(anchor="center", pady=(4, 0))

            choice_var = tk.IntVar(value=30)
            opt_frame = tk.Frame(root, bg=UI.card, padx=30, pady=12)
            opt_frame.pack(fill="x")

            options = [
                (t("pause_min_15", lang), 15),
                (t("pause_min_30", lang), 30),
                (t("pause_min_60", lang), 60),
                (t("pause_min_manual", lang), 0),
            ]

            for text, val in options:
                make_selection_widget(
                    opt_frame, "Radiobutton",
                    text=text,
                    variable=choice_var,
                    value=val,
                    lang=lang,
                    font=("Segoe UI", 10),
                ).pack(anchor="w", pady=4)

            def on_confirm() -> None:
                dur = choice_var.get()
                root.destroy()
                on_pause_selected(dur)

            btn_frame = tk.Frame(root, bg=UI.card, padx=20, pady=10)
            btn_frame.pack(fill="x", side="bottom")

            ok_btn = tk.Button(
                btn_frame,
                text="✓  " + t("pause_btn_confirm", lang),
                font=("Segoe UI", 10, "bold"),
                bg="#dc2626",
                fg="#ffffff",
                activebackground="#b91c1c",
                activeforeground="#ffffff",
                relief="flat",
                cursor="hand2",
                padx=16,
                pady=6,
                command=on_confirm,
            )
            ok_btn.pack(side="left" if lang == "en" else "right", expand=True, fill="x", padx=4)

            cancel_btn = tk.Button(
                btn_frame,
                text=t("pause_btn_cancel", lang),
                font=("Segoe UI", 9),
                bg=UI.surface_3,
                fg=UI.muted,
                activebackground=UI.hover,
                activeforeground=UI.text,
                relief="flat",
                cursor="hand2",
                padx=12,
                pady=6,
                command=root.destroy,
            )
            cancel_btn.pack(side="right" if lang == "en" else "left", padx=4)

            root.bind("<Return>", lambda event: on_confirm())
            root.bind("<Escape>", lambda event: root.destroy())
            apply_rtl(root, lang)
            root.update_idletasks()
            req_h = root.winfo_reqheight()
            if req_h > root.winfo_height():
                root.geometry(f"{root.winfo_width()}x{req_h}")
            root.lift()

        except Exception as exc:
            logger.error("Error in pause dialog: %s", exc)

    dispatch_to_ui(
        _show,
        fallback=lambda: (
            _unavailable_notice("Dialog unavailable — pause was not changed."),
            on_pause_selected(None),
        ),
    )


# =====================================================================
# 5. Full Settings Dialog — lives in ``ui/settings_dialog.py`` (A8 / QUAL-01)
# =====================================================================

def show_settings_dialog_async(
    config: Config,
    on_save: Callable[[Config], None],
    db: Any | None = None,
    server_presence_check_minutes: int | None = None,
    api_client: Any | None = None,
) -> None:
    """Open the Settings window.

    The window itself lives in :mod:`time_tracker.ui.settings_dialog` (one
    builder per card, shared save/reset paths). This thin entry point keeps the
    historical ``dialogs.show_settings_dialog_async`` import used by the tray.
    """
    from time_tracker.ui.settings_dialog import show_settings_dialog_async as _show_settings

    _show_settings(
        config,
        on_save,
        db=db,
        server_presence_check_minutes=server_presence_check_minutes,
        api_client=api_client,
    )


# =====================================================================
# 5b. Local Update Available Dialog (offline update source)
# =====================================================================

def show_update_dialog_async(
    version: str,
    notes: str,
    on_install: Callable[[], None],
    on_later: Callable[[], None] | None = None,
    lang: str = "en",
) -> None:
    """Offer to run the newer installer found in the update source."""
    def _show() -> None:
        try:
            master = ensure_ui_thread()
            if not _tk_available or master is None:
                raise RuntimeError("Tkinter unavailable")
            root = tk.Toplevel(master)
            root.title(t("update_dialog_title", lang))
            root.resizable(False, False)
            root.attributes("-topmost", True)

            fit_dialog(root, 480, 300)
            root.configure(bg=UI.card)

            header = tk.Frame(root, bg=UI.navy, padx=20, pady=14)
            header.pack(fill="x")
            tk.Label(
                header,
                text="⬆ " + t("update_dialog_title", lang),
                font=("Segoe UI", 12, "bold"),
                bg=UI.navy,
                fg="#ffffff",
            ).pack(anchor="w")

            card = tk.Frame(root, bg=UI.card, padx=20, pady=15)
            card.pack(fill="both", expand=True)

            tk.Label(
                card,
                text=t("update_available_msg", lang, version=version),
                font=("Segoe UI", 9, "bold"),
                bg=UI.card,
                fg=UI.text,
                wraplength=420,
                justify="left",
            ).pack(anchor="w")

            if notes:
                tk.Label(
                    card,
                    text=t("update_notes_label", lang),
                    font=("Segoe UI", 8, "bold"),
                    bg=UI.card,
                    fg=UI.text,
                ).pack(anchor="w", pady=(10, 2))
                notes_box = tk.Text(card, height=5, wrap="word", font=("Segoe UI", 8), relief="flat", bg=UI.field)
                notes_box.insert("1.0", notes)
                notes_box.configure(state="disabled")
                notes_box.pack(fill="both", expand=True)

            btn_frame = tk.Frame(root, bg=UI.card, padx=20, pady=10)
            btn_frame.pack(fill="x")

            def do_install() -> None:
                root.destroy()
                on_install()

            def do_later() -> None:
                root.destroy()
                if on_later is not None:
                    on_later()

            tk.Button(
                btn_frame,
                text=t("update_btn_install", lang),
                font=("Segoe UI", 9, "bold"),
                bg="#16a34a",
                fg="#ffffff",
                relief="flat",
                padx=14,
                pady=5,
                command=do_install,
            ).pack(side="right", padx=4)

            tk.Button(
                btn_frame,
                text=t("update_btn_later", lang),
                font=("Segoe UI", 9),
                bg=UI.surface_3,
                fg=UI.text,
                relief="flat",
                padx=12,
                pady=5,
                command=do_later,
            ).pack(side="right", padx=4)

            root.protocol("WM_DELETE_WINDOW", do_later)

            apply_rtl(root, lang)
            root.update_idletasks()
            req_h = root.winfo_reqheight()
            if req_h > root.winfo_height():
                root.geometry(f"{root.winfo_width()}x{req_h}")
            root.lift()

        except Exception as exc:
            logger.error("Error showing update dialog: %s", exc)

    dispatch_to_ui(_show)


def show_download_progress_dialog(
    info: Any,
    on_success: Callable[[Path], None],
    lang: str = "en",
) -> None:
    """Display a smooth modal download progress dialog with progress bar."""
    import tempfile
    from time_tracker.system.updater import download_installer

    def _show() -> None:
        try:
            master = ensure_ui_thread()
            if not _tk_available or master is None:
                raise RuntimeError("Tkinter unavailable")
            root = tk.Toplevel(master)
            root.title(t("update_download_title", lang))
            root.resizable(False, False)
            root.attributes("-topmost", True)

            fit_dialog(root, 480, 240)
            root.configure(bg=UI.card)

            header = tk.Frame(root, bg=UI.navy, padx=20, pady=14)
            header.pack(fill="x")
            tk.Label(
                header,
                text="⬇ " + t("update_download_title", lang) + f" — v{info.version}",
                font=("Segoe UI", 12, "bold"),
                bg=UI.navy,
                fg="#ffffff",
            ).pack(anchor="w")

            card = tk.Frame(root, bg=UI.card, padx=20, pady=15)
            card.pack(fill="both", expand=True)

            status_lbl = tk.Label(
                card,
                text=t("update_downloading", lang, version=info.version),
                font=("Segoe UI", 9, "bold"),
                bg=UI.card,
                fg=UI.text,
                anchor="w",
            )
            status_lbl.pack(fill="x", pady=(0, 10))

            prog_bar = ttk.Progressbar(card, orient="horizontal", mode="determinate", length=440)
            prog_bar.pack(fill="x", pady=(0, 8))

            details_lbl = tk.Label(
                card,
                text="0.0 MB / ... (0%)",
                font=("Segoe UI", 8),
                bg=UI.card,
                fg=UI.muted,
                anchor="w",
            )
            details_lbl.pack(fill="x")

            btn_frame = tk.Frame(root, bg=UI.card, padx=20, pady=10)
            btn_frame.pack(fill="x")

            cancel_btn = tk.Button(
                btn_frame,
                text=t("btn_cancel", lang),
                font=("Segoe UI", 9),
                bg=UI.surface_3,
                fg=UI.text,
                relief="flat",
                padx=14,
                pady=5,
            )
            cancel_btn.pack(side="right")

            cancelled = False

            def do_cancel() -> None:
                nonlocal cancelled
                cancelled = True
                root.destroy()

            cancel_btn.configure(command=do_cancel)
            root.protocol("WM_DELETE_WINDOW", do_cancel)

            # SEC-03: never build a filesystem path from a raw manifest version.
            dest_path = (
                Path(tempfile.gettempdir())
                / f"TimeTracker_Setup_{safe_version_slug(info.version)}_{uuid.uuid4().hex[:8]}.exe"
            )

            def update_progress(downloaded: int, total: int) -> None:
                if cancelled:
                    return
                try:
                    if not root.winfo_exists():
                        return
                    if total > 0:
                        pct = min(100.0, (downloaded / total) * 100)
                        prog_bar["value"] = pct
                        dl_mb = downloaded / (1024 * 1024)
                        tot_mb = total / (1024 * 1024)
                        details_lbl.configure(text=f"{dl_mb:.1f} MB / {tot_mb:.1f} MB ({int(pct)}%)")
                    else:
                        dl_mb = downloaded / (1024 * 1024)
                        details_lbl.configure(text=f"{dl_mb:.1f} MB")
                except Exception:
                    logger.debug("Ignored exception on a best-effort path", exc_info=True)

            def worker() -> None:
                ok = download_installer(
                    download_url=info.download_url,
                    dest_path=dest_path,
                    expected_sha256=info.sha256,
                    progress_callback=lambda d, t: root.after(0, update_progress, d, t),
                    cancel_flag=lambda: cancelled,
                )
                if cancelled:
                    return

                def on_done() -> None:
                    try:
                        if not root.winfo_exists():
                            return
                        if ok:
                            status_lbl.configure(
                                text=t("update_download_complete", lang),
                                fg="#16a34a",
                            )
                            prog_bar["value"] = 100
                            cancel_btn.configure(state="disabled")
                            root.after(800, lambda: [root.destroy(), on_success(dest_path)])
                        else:
                            status_lbl.configure(
                                text=t("update_download_failed", lang),
                                fg="#dc2626",
                            )
                            cancel_btn.configure(text=bidi_text(t("btn_close", lang), lang), command=root.destroy)
                    except Exception:
                        logger.debug("Ignored exception on a best-effort path", exc_info=True)

                try:
                    root.after(0, on_done)
                except Exception:
                    logger.debug("Ignored exception on a best-effort path", exc_info=True)

            threading.Thread(target=worker, daemon=True).start()

            apply_rtl(root, lang)
            root.update_idletasks()
            req_h = root.winfo_reqheight()
            if req_h > root.winfo_height():
                root.geometry(f"{root.winfo_width()}x{req_h}")
            root.lift()

        except Exception as exc:
            logger.error("Error showing download dialog: %s", exc)

    dispatch_to_ui(_show)


def show_info_dialog_async(
    title: str,
    message: str,
    lang: str = "en",
    is_success: bool = True,
) -> None:
    """Show a neat modal information or notification dialog with RTL support."""
    def _show() -> None:
        try:
            master = ensure_ui_thread()
            if not _tk_available or master is None:
                raise RuntimeError("Tkinter unavailable")
            root = tk.Toplevel(master)
            root.title(title)
            root.resizable(False, False)
            root.attributes("-topmost", True)

            fit_dialog(root, 440, 220)
            root.configure(bg=UI.card)

            header_bg = UI.navy if is_success else UI.danger
            header = tk.Frame(root, bg=header_bg, padx=20, pady=12)
            header.pack(fill="x")

            icon = "✓ " if is_success else "⚠ "
            tk.Label(
                header,
                text=icon + title,
                font=("Segoe UI", 11, "bold"),
                bg=header_bg,
                fg="#ffffff",
            ).pack(anchor="w")

            card = tk.Frame(root, bg=UI.card, padx=20, pady=16)
            card.pack(fill="both", expand=True)

            align = "right" if lang == "ar" else "left"
            anchor = "e" if lang == "ar" else "w"

            tk.Label(
                card,
                text=message,
                font=("Segoe UI", 9),
                bg=UI.card,
                fg=UI.text,
                wraplength=390,
                justify=align,
                anchor=anchor,
            ).pack(fill="both", expand=True)

            btn_frame = tk.Frame(root, bg=UI.field, padx=16, pady=10)
            btn_frame.pack(fill="x")

            btn = tk.Button(
                btn_frame,
                text=t("btn_ok", lang),
                font=("Segoe UI", 9, "bold"),
                bg=UI.navy,
                fg="#ffffff",
                relief="flat",
                padx=20,
                pady=4,
                command=root.destroy,
            )
            btn.pack(side="right")

            apply_rtl(root, lang)
            root.update_idletasks()
            req_h = root.winfo_reqheight()
            if req_h > root.winfo_height():
                root.geometry(f"{root.winfo_width()}x{req_h}")
            root.lift()

        except Exception as exc:
            logger.error("Error showing info dialog: %s", exc)

    dispatch_to_ui(_show)


# =====================================================================
# 6. About Dialog (BUSSMA_TTS — Bussma)
# =====================================================================

def show_about_dialog_async(version: str = "1.2.0", lang: str = "en") -> None:
    """Show About BUSSMA_TTS dialog asynchronously."""
    def _show() -> None:
        try:
            master = ensure_ui_thread()
            if not _tk_available or master is None:
                raise RuntimeError("Tkinter unavailable")
            root = tk.Toplevel(master)
            root.title(t("about_title", lang))
            root.resizable(False, False)
            root.attributes("-topmost", True)

            fit_dialog(root, 580, 520)
            root.configure(bg=UI.card)

            header_frame = tk.Frame(root, bg=UI.navy, padx=20, pady=16)
            header_frame.pack(fill="x")

            title_label = tk.Label(
                header_frame,
                text="BUSSMA_TTS",
                font=("Segoe UI", 16, "bold"),
                bg=UI.navy,
                fg="#ffffff",
            )
            title_label.pack(anchor="w")

            sub_label = tk.Label(
                header_frame,
                text=t("about_company_sub", lang, version=version),
                font=("Segoe UI", 9),
                bg=UI.navy,
                fg=UI.muted,
            )
            sub_label.pack(anchor="w", pady=(2, 0))

            card_frame = tk.Frame(root, bg=UI.card, padx=20, pady=15)
            card_frame.pack(fill="both", expand=True)

            text_area = tk.Text(
                card_frame,
                wrap="word",
                font=("Segoe UI", 9),
                bg=UI.field,
                fg=UI.text,
                relief="flat",
                padx=12,
                pady=12,
            )
            text_area.pack(fill="both", expand=True)

            if lang == "ar":
                about_text = (
                    "شركة بصمة (Bussma) — رائدة التحول الرقمي وتطوير الحلول البرمجية المتكاملة.\n\n"
                    "رؤيتنا:\n"
                    "تمكين المؤسسات والشركات من إدارة الوقت والموارد البشرية بأعلى درجات الكفاءة والشفافية.\n\n"
                    "مبادئ نظام BUSSMA_TTS:\n"
                    "• الخصوصية أولاً (Privacy by Design): بياناتك مشفرة ومحفوظة محلياً 100% على جهازك.\n"
                    "• لا يتم تسجيل أي محتوى حساس، ولا صور شاشة، ولا تسجيل ضغطات مفاتيح.\n"
                    "• احتساب ذكي ومحايد لساعات العمل والاجتماعات والاستراحات والعمل الإضافي.\n\n"
                    "الموقع الرسمي: https://www.bussma.com\n"
                    "جميع الحقوق محفوظة © شركة بصمة."
                )
            else:
                about_text = (
                    "Bussma — Pioneering digital transformation and integrated enterprise software.\n\n"
                    "Our Vision:\n"
                    "Empowering modern teams to manage their work hours with absolute transparency, "
                    "accuracy, and mutual trust.\n\n"
                    "Core Principles of BUSSMA_TTS:\n"
                    "• Privacy-First: 100% local database stored strictly on your workstation.\n"
                    "• Zero keystroke recording, zero screenshots, zero URL tracking.\n"
                    "• Trailing grace activity model ensuring fair and effortless time attribution.\n\n"
                    "Official Website: https://www.bussma.com\n"
                    "Copyright © Bussma. All rights reserved."
                )

            text_area.insert("1.0", about_text)
            text_area.configure(state="disabled")

            btn_frame = tk.Frame(root, bg=UI.card, padx=20, pady=10)
            btn_frame.pack(fill="x")

            close_btn = tk.Button(
                btn_frame,
                text=t("about_btn_close", lang),
                font=("Segoe UI", 9, "bold"),
                bg=UI.navy,
                fg="#ffffff",
                relief="flat",
                padx=16,
                pady=6,
                command=root.destroy,
            )
            close_btn.pack(side="right")

            apply_rtl(root, lang)
            root.update_idletasks()
            req_h = root.winfo_reqheight()
            if req_h > root.winfo_height():
                root.geometry(f"{root.winfo_width()}x{req_h}")
            root.lift()

        except Exception as exc:
            logger.error("Error showing about dialog: %s", exc)

    dispatch_to_ui(_show)


# =====================================================================
# 7. First-Run Transparency & Privacy Consent Dialog
# =====================================================================

def show_consent_dialog_async(
    on_accept: Callable[[], None],
    on_decline: Callable[[], None],
    lang: str = "en",
) -> None:
    """Show transparency & privacy consent dialog on first run."""
    def _show() -> None:
        answered = False
        try:
            master = ensure_ui_thread()
            win = tk.Toplevel(master)
            win.title(t("consent_title", lang))
            win.resizable(False, False)
            win.attributes("-topmost", True)

            fit_dialog(win, 580, 540)
            win.configure(bg=UI.bg)

            # Top Header Banner
            header_frame = tk.Frame(win, bg=UI.navy, padx=20, pady=16)
            header_frame.pack(fill="x")

            tk.Label(
                header_frame,
                text=t("consent_header", lang),
                font=("Segoe UI", 12, "bold"),
                bg=UI.navy,
                fg="#ffffff",
            ).pack(anchor="w" if lang == "en" else "e")

            consent_sub = tk.Label(
                header_frame,
                text=t("consent_sub", lang),
                font=("Segoe UI", 9),
                bg=UI.navy,
                fg=UI.muted,
                justify="left" if lang == "en" else "right",
                anchor="w" if lang == "en" else "e",
            )
            consent_sub.pack(fill="x", pady=(4, 0))
            _wrap_label_to_width(consent_sub)

            # Localised Arabic copy is longer than English; keep the privacy
            # text reachable with the wheel/keyboard instead of clipping it.
            content_frame, content_outer = make_scrollable(win, bg=UI.bg)
            content_outer.pack(fill="both", expand=True, padx=20, pady=12)

            # Tracked Box (Green accent)
            box_tracked = tk.LabelFrame(
                content_frame,
                text=f" {t('consent_tracked_title', lang)} ",
                font=("Segoe UI", 9, "bold"),
                bg=UI.card,
                fg="#047857",
                padx=12,
                pady=8,
                relief="groove",
            )
            box_tracked.pack(fill="x", pady=6)

            tracked_body_label = tk.Label(
                box_tracked,
                text=t("consent_tracked_body", lang),
                font=("Segoe UI", 9),
                bg=UI.card,
                fg=UI.text,
                justify="left" if lang == "en" else "right",
                anchor="w" if lang == "en" else "e",
            )
            tracked_body_label.pack(fill="x")
            _wrap_label_to_width(tracked_body_label)

            # Never Tracked Box (Red/Slate accent)
            box_never = tk.LabelFrame(
                content_frame,
                text=f" {t('consent_never_tracked_title', lang)} ",
                font=("Segoe UI", 9, "bold"),
                bg=UI.card,
                fg="#b91c1c",
                padx=12,
                pady=8,
                relief="groove",
            )
            box_never.pack(fill="x", pady=6)

            never_tracked_body_label = tk.Label(
                box_never,
                text=t("consent_never_tracked_body", lang),
                font=("Segoe UI", 9),
                bg=UI.card,
                fg=UI.text,
                justify="left" if lang == "en" else "right",
                anchor="w" if lang == "en" else "e",
            )
            never_tracked_body_label.pack(fill="x")
            _wrap_label_to_width(never_tracked_body_label)

            # Buttons
            btn_frame = tk.Frame(win, bg=UI.bg, padx=20, pady=12)
            btn_frame.pack(fill="x")

            def accept() -> None:
                nonlocal answered
                if answered:
                    return
                answered = True
                win.destroy()
                on_accept()

            def decline() -> None:
                nonlocal answered
                if answered:
                    return
                answered = True
                win.destroy()
                on_decline()

            win.protocol("WM_DELETE_WINDOW", decline)
            # Keyboard a11y: Enter activates the focused "agree" button, Escape
            # is the safe decline (same as closing the window).
            win.bind("<Escape>", lambda _event: decline())

            agree_btn = tk.Button(
                btn_frame,
                text=t("consent_agree_btn", lang),
                font=("Segoe UI", 10, "bold"),
                bg="#059669",
                fg="#ffffff",
                relief="flat",
                padx=16,
                pady=6,
                cursor="hand2",
                command=accept,
            )
            agree_btn.pack(side="left" if lang == "en" else "right", padx=6)

            exit_btn = tk.Button(
                btn_frame,
                text=t("consent_exit_btn", lang),
                font=("Segoe UI", 9),
                bg=UI.surface_3,
                fg=UI.text,
                relief="flat",
                padx=12,
                pady=6,
                cursor="hand2",
                command=decline,
            )
            exit_btn.pack(side="left" if lang == "en" else "right", padx=6)

            apply_rtl(win, lang)
            win.lift()
            win.focus_force()
            agree_btn.focus_set()

        except Exception as exc:
            logger.error("Error in consent dialog: %s", exc)
            if not answered:
                on_decline()

    dispatch_to_ui(_show)


def show_tracker_login_dialog_async(
    on_submit: Callable[[str, str, str, str], None],
    on_cancel: Callable[[], None],
    *,
    tenant: str = "",
    email: str = "",
    server_url: str = "https://apiv2.bussma.com",
    server_url_expanded: bool = False,
    error_message: str | None = None,
    lang: str = "en",
) -> None:
    """Collect required ERP sign-in details without saving the employee password."""
    def _show() -> None:
        answered = False
        try:
            master = ensure_ui_thread()
            if not _tk_available or master is None:
                raise RuntimeError("Tkinter unavailable")

            win = tk.Toplevel(master)
            win.title(t("tracker_login_title", lang))
            win.resizable(False, False)
            win.attributes("-topmost", True)
            fit_dialog(win, 460, 430 if error_message else 390)
            win.configure(bg=UI.bg)

            header = tk.Frame(win, bg=UI.navy, padx=22, pady=11)
            header.pack(fill="x")
            tk.Label(
                header,
                text=t("tracker_login_title", lang),
                font=("Segoe UI", 11, "bold"),
                bg=UI.navy,
                fg="#ffffff",
            ).pack(anchor="w" if lang == "en" else "e")

            body = tk.Frame(win, bg=UI.bg, padx=24, pady=12)
            body.pack(fill="both", expand=True)
            align = "left" if lang == "en" else "right"
            anchor = "w" if lang == "en" else "e"
            tk.Label(
                body,
                text=t("tracker_login_notice", lang),
                font=("Segoe UI", 9),
                bg=UI.bg,
                fg=UI.text,
                justify=align,
                anchor=anchor,
                wraplength=410,
            ).pack(fill="x", pady=(0, 8))

            status = tk.Label(
                body,
                text=error_message or "",
                font=("Segoe UI", 9),
                bg=UI.bg,
                fg="#b91c1c",
                justify=align,
                anchor=anchor,
                wraplength=410,
            )
            if error_message:
                status.pack(fill="x", pady=(0, 6))

            tenant_var = tk.StringVar(value=tenant)
            email_var = tk.StringVar(value=email)
            password_var = tk.StringVar()
            server_url_var = tk.StringVar(value=server_url)

            def add_field(
                label_key: str,
                variable: tk.StringVar,
                *,
                secret: bool = False,
            ) -> tuple[tk.Label, ttk.Entry]:
                label = tk.Label(
                    body,
                    text=t(label_key, lang),
                    font=("Segoe UI", 9, "bold"),
                    bg=UI.bg,
                    fg=UI.text,
                    anchor=anchor,
                )
                label.pack(fill="x", pady=(4, 2))
                entry = ttk.Entry(body, textvariable=variable, show="*" if secret else "")
                entry.pack(fill="x")
                return label, entry

            tenant_label, tenant_entry = add_field("tracker_login_tenant", tenant_var)
            add_field("tracker_login_email", email_var)
            _, password_entry = add_field("tracker_login_password", password_var, secret=True)

            server_panel = tk.Frame(body, bg=UI.bg)
            tk.Label(
                server_panel,
                text=t("tracker_login_server_url", lang),
                font=("Segoe UI", 9, "bold"),
                bg=UI.bg,
                fg=UI.text,
            ).pack(fill="x", pady=(4, 3))
            ttk.Entry(server_panel, textvariable=server_url_var).pack(fill="x")
            server_expanded = [server_url_expanded]

            def toggle_server_url() -> None:
                server_expanded[0] = not server_expanded[0]
                if server_expanded[0]:
                    server_panel.pack(fill="x", pady=(0, 5))
                    server_button.configure(text=bidi_text(t("tracker_login_server_url_hide", lang), lang))
                else:
                    server_panel.pack_forget()
                    server_button.configure(text=bidi_text(t("tracker_login_server_url_show", lang), lang))
                fit_dialog(win, 460, 450 if server_expanded[0] else 390)

            server_button = ttk.Button(
                body,
                text=t(
                    "tracker_login_server_url_hide" if server_expanded[0] else "tracker_login_server_url_show",
                    lang,
                ),
                command=toggle_server_url,
            )
            server_button.pack(anchor="w" if lang == "en" else "e", pady=(8, 2))
            if server_expanded[0]:
                server_panel.pack(fill="x", pady=(0, 5))

            custom_warn = tk.Label(
                body,
                text="",
                font=("Segoe UI", 8),
                bg=UI.bg,
                fg="#b91c1c",
                justify=align,
                anchor=anchor,
                wraplength=410,
            )

            def _update_custom_warning(*_args: object) -> None:
                if not _is_official_server(server_url_var.get().strip()):
                    custom_warn.configure(
                        text=bidi_text(t("tracker_login_custom_server_warning", lang), lang)
                    )
                    if not custom_warn.winfo_manager():
                        custom_warn.pack(fill="x", pady=(2, 0))
                else:
                    custom_warn.pack_forget()

            server_url_var.trace_add("write", _update_custom_warning)
            _update_custom_warning()

            buttons = tk.Frame(win, bg=UI.bg, padx=20, pady=10)
            buttons.pack(fill="x")

            def show_status(message: str) -> None:
                status.configure(text=bidi_text(message, lang))
                if not status.winfo_manager():
                    status.pack(fill="x", pady=(0, 6), before=tenant_label)
                    fit_dialog(win, 460, 430 if server_expanded[0] else 410)

            def cancel() -> None:
                nonlocal answered
                if answered:
                    return
                answered = True
                win.destroy()
                on_cancel()

            def submit() -> None:
                nonlocal answered
                if answered:
                    return
                clean_tenant = tenant_var.get().strip()
                clean_email = email_var.get().strip()
                password = password_var.get()
                clean_server_url = server_url_var.get().strip()
                if not clean_tenant or not clean_email or not password:
                    show_status(t("tracker_login_required", lang))
                    return
                if not clean_server_url:
                    show_status(t("tracker_login_server_url_required", lang))
                    return
                if not _is_official_server(clean_server_url):
                    answer = win32_message_box(
                        t("tracker_login_custom_server_title", lang),
                        t("tracker_login_custom_server_confirm", lang, server=clean_server_url),
                        MB_YESNO | MB_ICONWARNING,
                    )
                    if answer != IDYES:
                        return
                answered = True
                win.destroy()
                on_submit(clean_tenant, clean_email, password, clean_server_url)

            win.protocol("WM_DELETE_WINDOW", cancel)
            win.bind("<Escape>", lambda _event: cancel())
            win.bind("<Return>", lambda _event: submit())
            tk.Button(
                buttons,
                text=t("tracker_login_submit", lang),
                command=submit,
                font=("Segoe UI", 9, "bold"),
                bg=UI.navy,
                fg="#ffffff",
                activebackground=UI.navy_soft,
                activeforeground="#ffffff",
                relief="flat",
                padx=16,
                pady=6,
                cursor="hand2",
            ).pack(
                side="right" if lang == "en" else "left", padx=5
            )
            tk.Button(
                buttons,
                text=t("tracker_login_exit", lang),
                command=cancel,
                font=("Segoe UI", 9),
                bg=UI.surface_3,
                fg=UI.text,
                activebackground=UI.hover,
                relief="flat",
                padx=12,
                pady=6,
                cursor="hand2",
            ).pack(
                side="right" if lang == "en" else "left", padx=5
            )

            apply_rtl(win, lang)
            win.lift()
            win.focus_force()
            (tenant_entry if not tenant else password_entry).focus_set()
        except Exception as exc:
            logger.error("Error showing TTS login dialog: %s", exc, exc_info=True)
            if not answered:
                on_cancel()

    dispatch_to_ui(_show, fallback=on_cancel)


def show_opt_out_confirm_dialog_async(
    lang: str,
    on_confirmed: Callable[[], None],
    on_cancelled: Callable[[], None],
) -> None:
    """Native Yes/No confirmation before opting out of activity recording."""
    def _show() -> None:
        answer = win32_message_box(
            t("optout_confirm_title", lang),
            t("optout_confirm_message", lang),
            MB_YESNO | MB_ICONWARNING,
        )
        if answer == IDYES:
            on_confirmed()
        else:
            on_cancelled()

    # When Tk is unavailable dispatch_to_ui runs _show on a worker thread,
    # so both callbacks still fire exactly once.
    dispatch_to_ui(_show)


_status_summary_win: tk.Toplevel | None = None
_WEEKDAY_KEYS: tuple[str, ...] = (
    "weekday_mon",
    "weekday_tue",
    "weekday_wed",
    "weekday_thu",
    "weekday_fri",
    "weekday_sat",
    "weekday_sun",
)


def _local_time_from_iso(value: Any) -> datetime | None:
    """Parse a Server-style UTC ISO string into a local aware datetime."""
    try:
        text = str(value or "").strip()
        if not text:
            return None
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        parsed = datetime.fromisoformat(text)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone()
    except (TypeError, ValueError):
        return None


# =====================================================================
# Event alert dialog (A2)
# =====================================================================

_event_alert_win: tk.Toplevel | None = None


def show_event_dialog_async(
    title: str,
    message: str,
    lang: str = "en",
    level: str = "info",
    on_close: Callable[[], None] | None = None,
) -> None:
    """Show one important tracker event as a normal dismissible dialog.

    The Events Center keeps the full history; this dialog is the live alert
    that replaces the Windows corner toast: a normal window with an OK button,
    a title-bar X, Escape and Enter all dismissing it. ``on_close`` fires
    exactly once.
    """
    closed = {"done": False}

    def _notify_closed() -> None:
        if closed["done"]:
            return
        closed["done"] = True
        if on_close is not None:
            try:
                on_close()
            except Exception as exc:
                logger.error("Event dialog close callback failed: %s", exc)

    def _fallback() -> None:
        try:
            win32_message_box(title, message, MB_OK | MB_ICONWARNING | MB_TOPMOST)
        finally:
            _notify_closed()

    def _show() -> None:
        global _event_alert_win
        try:
            master = ensure_ui_thread()
            if not _tk_available or master is None:
                raise RuntimeError("Tkinter unavailable")

            root = tk.Toplevel(master)
            _event_alert_win = root
            root.title(title)
            root.resizable(False, False)
            root.attributes("-topmost", True)
            fit_dialog(root, 470, 215)
            root.configure(bg=UI.card)

            accent = {
                "error": UI.danger,
                "warning": "#b45309",
                "success": UI.primary,
            }.get(level, UI.navy)
            icon = {"error": "✕", "warning": "⚠", "success": "✓"}.get(level, "ℹ")

            header = tk.Frame(root, bg=accent, padx=20, pady=12)
            header.pack(fill="x")
            tk.Label(
                header,
                text=f"{icon}  {title}",
                font=("Segoe UI", 11, "bold"),
                bg=accent,
                fg="#ffffff",
                anchor="w",
                justify="left",
                wraplength=410,
            ).pack(anchor="w", fill="x")

            card = tk.Frame(root, bg=UI.card, padx=20, pady=16)
            card.pack(fill="both", expand=True)
            align = "right" if lang == "ar" else "left"
            anchor = "e" if lang == "ar" else "w"
            tk.Label(
                card,
                text=message,
                font=("Segoe UI", 10),
                bg=UI.card,
                fg=UI.text,
                wraplength=415,
                justify=align,
                anchor=anchor,
            ).pack(fill="both", expand=True)

            btn_frame = tk.Frame(root, bg=UI.field, padx=16, pady=10)
            btn_frame.pack(fill="x")

            def _close() -> None:
                global _event_alert_win
                if _event_alert_win is root:
                    _event_alert_win = None
                try:
                    if root.winfo_exists():
                        root.destroy()
                except Exception:
                    logger.debug("Ignored exception on a best-effort path", exc_info=True)
                _notify_closed()

            btn = tk.Button(
                btn_frame,
                text=t("btn_ok", lang),
                font=("Segoe UI", 9, "bold"),
                bg=accent,
                fg="#ffffff",
                relief="flat",
                padx=22,
                pady=4,
                cursor="hand2",
                command=_close,
            )
            btn.pack(side="right")

            root.protocol("WM_DELETE_WINDOW", _close)
            root.bind("<Escape>", lambda _event: _close())
            root.bind("<Return>", lambda _event: _close())
            apply_rtl(root, lang)
            root.update_idletasks()
            req_h = root.winfo_reqheight()
            if req_h > root.winfo_height():
                root.geometry(f"{root.winfo_width()}x{req_h}")
            root.lift()
            try:
                root.focus_force()
            except Exception:
                logger.debug("Ignored exception on a best-effort path", exc_info=True)

        except Exception as exc:
            logger.error("Error showing event dialog: %s", exc)
            _notify_closed()

    dispatch_to_ui(_show, fallback=_fallback)


# =====================================================================
# "My Day" window (A1): today + 7-day bars + digest + queue + events
# =====================================================================

def show_status_summary_dialog_async(
    summary: dict[str, Any],
    lang: str = "en",
    on_open_dashboard: Callable[[], None] | None = None,
    on_retry: Callable[[], None] | None = None,
    on_pause: Callable[[], None] | None = None,
    pause_label: str | None = None,
    on_sync_now: Callable[[], None] | None = None,
    on_refresh: Callable[[], None] | None = None,
    on_mark_events_read: Callable[[], None] | None = None,
    on_clear_events: Callable[[], None] | None = None,
    history: list[dict[str, Any]] | None = None,
    events: list[dict[str, Any]] | None = None,
    outbox: dict[str, Any] | None = None,
) -> None:
    """Show the "My Day" window (left-click on the tray icon).

    Sections: today's numbers (worked / meetings / project), the last 7 days
    as small bars, a rule-based digest, the tracker and ERP status rows, the
    upload queue (A3) and the Events Center (A2) with the latest events.
    Every extra argument is optional so the window still renders with a plain
    ``summary`` dict.
    """

    def _show() -> None:
        global _status_summary_win
        try:
            master = ensure_ui_thread()
            if not _tk_available or master is None:
                raise RuntimeError("Tkinter unavailable")

            if _status_summary_win is not None:
                try:
                    if _status_summary_win.winfo_exists():
                        _status_summary_win.destroy()
                except Exception:
                    logger.debug("Ignored exception on a best-effort path", exc_info=True)
                _status_summary_win = None

            root = tk.Toplevel(master)
            _status_summary_win = root
            root.title(t("status_summary_title", lang))
            root.resizable(False, False)
            root.attributes("-topmost", True)

            fit_dialog(root, 540, 660)
            root.configure(bg=UI.bg)

            def _close() -> None:
                global _status_summary_win
                if _status_summary_win is root:
                    _status_summary_win = None
                try:
                    if root.winfo_exists():
                        root.destroy()
                except Exception:
                    logger.debug("Ignored exception on a best-effort path", exc_info=True)

            def _run_and_close(callback: Callable[[], None] | None) -> Callable[[], None]:
                def _action() -> None:
                    _close()
                    if callback is not None:
                        try:
                            callback()
                        except Exception as exc:
                            logger.error("My Day action failed: %s", exc)
                return _action

            # ── Brand header ────────────────────────────────────────
            header = tk.Frame(root, bg=UI.navy, padx=20, pady=14)
            header.pack(fill="x")

            tk.Label(
                header,
                text=t("status_summary_title", lang),
                font=("Segoe UI", 13, "bold"),
                bg=UI.navy,
                fg=UI.on_navy,
                anchor="w",
            ).pack(anchor="w")

            tk.Label(
                header,
                text=t("status_summary_subtitle", lang),
                font=("Segoe UI", 9),
                bg=UI.navy,
                fg=UI.on_navy_muted,
                anchor="w",
            ).pack(anchor="w", pady=(2, 0))

            conn_ok = bool(summary.get("connection_ok", False))
            rec_ok = bool(summary.get("recording_ok", False))
            pill_bg = UI.primary if (conn_ok and rec_ok) else (UI.danger if not conn_ok else UI.navy_soft)
            pill_text = f"{summary.get('tracker_status', '')}  •  {summary.get('connection_status', '')}"
            tk.Label(
                header,
                text=bidi_text(pill_text, lang),
                font=("Segoe UI", 8, "bold"),
                bg=pill_bg,
                fg="#ffffff",
                padx=10,
                pady=4,
                wraplength=470,
                justify="right" if lang == "ar" else "left",
            ).pack(anchor="w", pady=(10, 0))

            # ── Scrollable body ─────────────────────────────────────
            inner, outer = make_scrollable(root, bg=UI.bg)
            outer.pack(fill="both", expand=True, padx=16, pady=(12, 8))

            align = "right" if lang == "ar" else "left"
            val_anchor = "e" if lang == "ar" else "w"

            def _section(title_text: str) -> tk.Frame:
                tk.Label(
                    inner,
                    text=title_text,
                    font=("Segoe UI", 10, "bold"),
                    bg=UI.bg,
                    fg=UI.text,
                    anchor=val_anchor,
                ).pack(fill="x", pady=(6, 4))
                card = tk.Frame(
                    inner,
                    bg=UI.card,
                    highlightthickness=1,
                    highlightbackground=UI.border,
                    padx=14,
                    pady=10,
                )
                card.pack(fill="x", pady=(0, 8))
                return card

            def _add_rows(card: tk.Frame, rows: list[tuple[str, str]]) -> None:
                for idx, (label_text, value_text) in enumerate(rows):
                    row = tk.Frame(card, bg=UI.card)
                    row.pack(fill="x", pady=4)
                    tk.Label(
                        row,
                        text=label_text,
                        font=("Segoe UI", 9),
                        bg=UI.card,
                        fg=UI.muted,
                        width=16,
                        anchor=val_anchor,
                    ).pack(side="left")
                    tk.Label(
                        row,
                        text=bidi_text(value_text, lang),
                        font=("Segoe UI", 9, "bold"),
                        bg=UI.card,
                        fg=UI.text,
                        justify=align,
                        anchor=val_anchor,
                        wraplength=300,
                    ).pack(side="left", fill="x", expand=True, padx=(8, 0))
                    if idx < len(rows) - 1:
                        tk.Frame(card, bg=UI.border, height=1).pack(fill="x")

            # ── 1. Today hero ───────────────────────────────────────
            hero = tk.Frame(
                inner,
                bg=UI.card,
                highlightthickness=1,
                highlightbackground=UI.border,
                padx=16,
                pady=12,
            )
            hero.pack(fill="x", pady=(0, 8))

            today_worked = str(summary.get("today_worked", "") or "0h 00m")
            meetings_text = str(summary.get("today_meetings", "") or "")
            project_text = str(summary.get("project", "") or "")

            tk.Label(
                hero,
                text=t("myday_worked", lang),
                font=("Segoe UI", 8),
                bg=UI.card,
                fg=UI.muted,
                anchor=val_anchor,
            ).pack(fill="x")
            tk.Label(
                hero,
                text=bidi_text(today_worked, lang),
                font=("Segoe UI", 26, "bold"),
                bg=UI.card,
                fg=UI.primary if rec_ok else UI.text,
                anchor=val_anchor,
            ).pack(fill="x")

            facts_row = tk.Frame(hero, bg=UI.card)
            facts_row.pack(fill="x", pady=(6, 0))
            if meetings_text:
                tk.Label(
                    facts_row,
                    text=bidi_text(f"{t('myday_meetings', lang)}: {meetings_text}", lang),
                    font=("Segoe UI", 9, "bold"),
                    bg=UI.card,
                    fg=UI.text,
                    anchor=val_anchor,
                ).pack(side="left")
            if project_text:
                tk.Label(
                    facts_row,
                    text=bidi_text(f"{t('myday_project', lang)}: {project_text}", lang),
                    font=("Segoe UI", 9),
                    bg=UI.card,
                    fg=UI.muted,
                    anchor=val_anchor,
                ).pack(side="left", padx=(16, 0))

            # ── 2. Last 7 days bars ─────────────────────────────────
            history_rows = list(history or [])
            if history_rows:
                week_card = _section(t("myday_week_title", lang))
                canvas_w, canvas_h = 470, 96
                cvs = tk.Canvas(
                    week_card, width=canvas_w, height=canvas_h,
                    bg=UI.card, highlightthickness=0, bd=0,
                )
                cvs.pack(fill="x")
                try:
                    max_secs = max(
                        [int(item.get("seconds") or 0) for item in history_rows] + [1]
                    )
                    slot = canvas_w / max(1, len(history_rows))
                    bar_w = max(8.0, slot * 0.52)
                    ordered = (
                        list(reversed(history_rows)) if lang == "ar" else list(history_rows)
                    )
                    for idx, item in enumerate(ordered):
                        secs = int(item.get("seconds") or 0)
                        bar_h = max(2, int((secs / max_secs) * (canvas_h - 30))) if secs > 0 else 2
                        x0 = idx * slot + (slot - bar_w) / 2
                        y1 = canvas_h - 20
                        y0 = y1 - bar_h
                        is_today = bool(item.get("is_today"))
                        fill = UI.primary if is_today else UI.navy_soft
                        cvs.create_rectangle(x0, y0, x0 + bar_w, y1, fill=fill, outline="")
                        try:
                            wd = int(item.get("weekday", 0)) % 7
                            wd_label = t(_WEEKDAY_KEYS[wd], lang)
                        except Exception:
                            wd_label = ""
                        cvs.create_text(
                            x0 + bar_w / 2, canvas_h - 10,
                            text=wd_label, fill=UI.muted, font=("Segoe UI", 8),
                        )
                except Exception as exc:
                    logger.debug("Could not draw the 7-day bars: %s", exc)

            # ── 3. Digest (rule-based, no AI) ───────────────────────
            digest_lines: list[str] = []
            if today_worked and today_worked not in ("0h 00m", "0h 0m", "0:00"):
                digest_lines.append(
                    t("myday_digest_worked", lang, worked=today_worked)
                )
            else:
                digest_lines.append(t("myday_digest_none", lang))
            if meetings_text and meetings_text not in ("0h 00m", "0h 0m"):
                digest_lines.append(t("myday_digest_meetings", lang, duration=meetings_text))
            top_app = str(summary.get("top_app", "") or "").strip()
            if top_app and top_app not in ("—", "-"):
                digest_lines.append(t("myday_digest_top_app", lang, app=top_app))
            if history_rows:
                try:
                    past = [
                        int(item.get("seconds") or 0)
                        for item in history_rows
                        if not item.get("is_today")
                    ]
                    if past and sum(past) > 0:
                        avg_secs = sum(past) // len(past)
                        digest_lines.append(
                            t("myday_digest_avg", lang, duration=format_duration_hm(avg_secs))
                        )
                    best = max(history_rows, key=lambda item: int(item.get("seconds") or 0))
                    best_secs = int(best.get("seconds") or 0)
                    if best_secs > 0:
                        try:
                            best_wd = t(_WEEKDAY_KEYS[int(best.get("weekday", 0)) % 7], lang)
                        except Exception:
                            best_wd = ""
                        digest_lines.append(
                            t(
                                "myday_digest_best_day",
                                lang,
                                day=best_wd,
                                duration=format_duration_hm(best_secs),
                            )
                        )
                except Exception as exc:
                    logger.debug("Could not build the digest averages: %s", exc)

            digest_card = _section(t("myday_digest_title", lang))
            for line in digest_lines:
                tk.Label(
                    digest_card,
                    text="•  " + line if lang != "ar" else line + "  •",
                    font=("Segoe UI", 9),
                    bg=UI.card,
                    fg=UI.text,
                    anchor=val_anchor,
                    justify=align,
                    wraplength=430,
                ).pack(fill="x", pady=1)

            # ── 4. Tracker rows ─────────────────────────────────────
            tracker_card = _section(t("status_summary_tracker_section", lang))
            _add_rows(
                tracker_card,
                [
                    (t("status_summary_lbl_tracker_state", lang), str(summary.get("tracker_status", ""))),
                    (t("status_summary_lbl_current_app", lang), str(summary.get("current_app", ""))),
                    (t("status_summary_lbl_top_app", lang), str(summary.get("top_app", ""))),
                ],
            )

            # ── 5. ERP rows ─────────────────────────────────────────
            erp_card = _section(t("status_summary_erp_section", lang))
            erp_rows = [
                (t("status_summary_lbl_employee", lang), str(summary.get("employee", ""))),
                (t("status_summary_lbl_connection", lang), str(summary.get("connection_status", ""))),
                (t("status_summary_lbl_session", lang), str(summary.get("session_status", ""))),
                (t("status_summary_lbl_project", lang), str(summary.get("project", ""))),
                (t("status_summary_lbl_tracking_access", lang), str(summary.get("tracking_allowed", ""))),
                (t("status_summary_lbl_recording", lang), str(summary.get("recording", ""))),
                (t("status_summary_lbl_last_sync", lang), str(summary.get("last_sync", ""))),
            ]
            shift_reason = summary.get("shift_reason_text")
            if shift_reason:
                erp_rows.append(
                    (t("status_summary_lbl_shift_reason", lang), str(shift_reason))
                )
            _add_rows(erp_card, erp_rows)

            # ── 6. Upload queue (A3) ────────────────────────────────
            if outbox is not None:
                outbox_card = _section(t("myday_outbox_title", lang))
                try:
                    waiting = int(outbox.get("waiting") or 0)
                    failed = int(outbox.get("failed") or 0)
                    conflict = int(outbox.get("conflict") or 0)
                except (TypeError, ValueError):
                    waiting = failed = conflict = 0
                if waiting <= 0 and conflict <= 0:
                    queue_text = t("myday_outbox_empty", lang)
                    queue_color = UI.primary
                else:
                    queue_text = t("myday_outbox_waiting", lang, count=waiting)
                    queue_color = "#b45309" if failed else UI.text
                tk.Label(
                    outbox_card,
                    text="•  " + queue_text if lang != "ar" else queue_text + "  •",
                    font=("Segoe UI", 9, "bold"),
                    bg=UI.card,
                    fg=queue_color,
                    anchor=val_anchor,
                    justify=align,
                    wraplength=430,
                ).pack(fill="x")
                if failed > 0:
                    tk.Label(
                        outbox_card,
                        text=t("myday_outbox_failed", lang, count=failed),
                        font=("Segoe UI", 9),
                        bg=UI.card,
                        fg=UI.danger,
                        anchor=val_anchor,
                        justify=align,
                    ).pack(fill="x", pady=(2, 0))
                if conflict > 0:
                    tk.Label(
                        outbox_card,
                        text=t("myday_outbox_failed", lang, count=conflict),
                        font=("Segoe UI", 9),
                        bg=UI.card,
                        fg=UI.danger,
                        anchor=val_anchor,
                        justify=align,
                    ).pack(fill="x", pady=(2, 0))
                oldest_dt = _local_time_from_iso(outbox.get("oldest_created_utc"))
                if oldest_dt is not None and waiting > 0:
                    tk.Label(
                        outbox_card,
                        text=t(
                            "myday_outbox_oldest",
                            lang,
                            time=fmt_clock(oldest_dt, lang),
                        ),
                        font=("Segoe UI", 8),
                        bg=UI.card,
                        fg=UI.muted,
                        anchor=val_anchor,
                        justify=align,
                    ).pack(fill="x", pady=(2, 0))
                last_error = str(outbox.get("last_error_code") or "").strip()
                if last_error:
                    tk.Label(
                        outbox_card,
                        text=t("myday_outbox_error", lang, code=last_error),
                        font=("Segoe UI", 8),
                        bg=UI.card,
                        fg=UI.muted,
                        anchor=val_anchor,
                        justify=align,
                        wraplength=430,
                    ).pack(fill="x", pady=(2, 0))
                if on_sync_now is not None and (waiting > 0 or failed > 0):
                    tk.Button(
                        outbox_card,
                        text=t("myday_sync_now", lang),
                        font=("Segoe UI", 9),
                        bg=UI.surface_3,
                        fg=UI.text,
                        relief="flat",
                        padx=12,
                        pady=3,
                        cursor="hand2",
                        command=_run_and_close(on_sync_now),
                    ).pack(anchor=val_anchor, pady=(8, 0))

            # ── 7. Events Center (A2) ───────────────────────────────
            events_list = list(events or [])
            events_card = _section(t("events_title", lang))
            events_state = {"expanded": False}

            events_head = tk.Frame(events_card, bg=UI.card)
            events_head.pack(fill="x")
            events_box = tk.Frame(events_card, bg=UI.card)
            events_box.pack(fill="x", pady=(4, 0))

            toggle_btn_ref: dict[str, Any] = {}

            def _render_events() -> None:
                for child in events_box.winfo_children():
                    child.destroy()
                if not events_list:
                    tk.Label(
                        events_box,
                        text=t("events_empty", lang),
                        font=("Segoe UI", 9),
                        bg=UI.card,
                        fg=UI.muted,
                        anchor=val_anchor,
                    ).pack(fill="x")
                    return
                limit = 50 if events_state["expanded"] else 5
                side = flip_side("left", lang)
                for ev in events_list[:limit]:
                    lvl = str(ev.get("level") or "info").strip().lower()
                    dot_color = {
                        "error": UI.danger,
                        "warning": "#b45309",
                        "success": UI.primary,
                    }.get(lvl, UI.navy_soft)
                    row = tk.Frame(events_box, bg=UI.card)
                    row.pack(fill="x", pady=3)
                    tk.Label(
                        row, text="●", font=("Segoe UI", 9), bg=UI.card, fg=dot_color,
                    ).pack(side=side, anchor="n")
                    text_col = tk.Frame(row, bg=UI.card)
                    text_col.pack(side=side, fill="x", expand=True, padx=(6, 0))
                    try:
                        when = fmt_clock(datetime.fromtimestamp(float(ev.get("ts") or 0)), lang)
                    except (TypeError, ValueError, OSError, OverflowError):
                        when = ""
                    title_text = str(ev.get("title") or "").strip()
                    msg_text = str(ev.get("message") or "").strip()
                    head = f"{when}  ·  {title_text}" if title_text else when
                    tk.Label(
                        text_col,
                        text=bidi_text(head, lang),
                        font=("Segoe UI", 9, "bold"),
                        bg=UI.card,
                        fg=UI.text,
                        anchor=val_anchor,
                        justify=align,
                    ).pack(fill="x")
                    if msg_text:
                        tk.Label(
                            text_col,
                            text=bidi_text(msg_text, lang),
                            font=("Segoe UI", 9),
                            bg=UI.card,
                            fg=UI.muted,
                            anchor=val_anchor,
                            justify=align,
                            wraplength=400,
                        ).pack(fill="x")
                toggle = toggle_btn_ref.get("button")
                if toggle is not None:
                    try:
                        if len(events_list) > 5:
                            toggle.configure(
                                text=t(
                                    "events_show_less" if events_state["expanded"] else "events_show_all",
                                    lang,
                                    count=len(events_list),
                                )
                            )
                        else:
                            toggle.pack_forget()
                    except Exception:
                        logger.debug("Ignored exception on a best-effort path", exc_info=True)

            def _toggle_events() -> None:
                events_state["expanded"] = not events_state["expanded"]
                _render_events()

            _render_events()

            actions_row = tk.Frame(events_card, bg=UI.card)
            actions_row.pack(fill="x", pady=(6, 0))

            if len(events_list) > 5:
                toggle_btn = tk.Button(
                    actions_row,
                    text=t("events_show_all", lang, count=len(events_list)),
                    font=("Segoe UI", 8),
                    bg=UI.surface_3,
                    fg=UI.text,
                    relief="flat",
                    padx=10,
                    pady=2,
                    cursor="hand2",
                    command=_toggle_events,
                )
                toggle_btn.pack(side="left")
                toggle_btn_ref["button"] = toggle_btn

            if events_list and on_mark_events_read is not None:
                def _mark_read() -> None:
                    try:
                        on_mark_events_read()
                    except Exception as exc:
                        logger.error("Could not mark events as read: %s", exc)
                    _close()

                tk.Button(
                    actions_row,
                    text=t("events_mark_read", lang),
                    font=("Segoe UI", 8),
                    bg=UI.surface_3,
                    fg=UI.text,
                    relief="flat",
                    padx=10,
                    pady=2,
                    cursor="hand2",
                    command=_mark_read,
                ).pack(side="left", padx=(6, 0))

            if events_list and on_clear_events is not None:
                def _clear_events() -> None:
                    try:
                        on_clear_events()
                    except Exception as exc:
                        logger.error("Could not clear events: %s", exc)
                    _close()

                tk.Button(
                    actions_row,
                    text=t("events_clear", lang),
                    font=("Segoe UI", 8),
                    bg=UI.surface_3,
                    fg=UI.text,
                    relief="flat",
                    padx=10,
                    pady=2,
                    cursor="hand2",
                    command=_clear_events,
                ).pack(side="left", padx=(6, 0))

            # ── Footer buttons ──────────────────────────────────────
            btn_frame = tk.Frame(root, bg=UI.field, padx=16, pady=10)
            btn_frame.pack(fill="x")

            tk.Button(
                btn_frame,
                text=t("btn_close", lang),
                font=("Segoe UI", 9, "bold"),
                bg=UI.navy,
                fg=UI.on_navy,
                relief="flat",
                padx=18,
                pady=5,
                cursor="hand2",
                command=_close,
            ).pack(side="right")

            if on_pause is not None:
                tk.Button(
                    btn_frame,
                    text=pause_label or t("myday_pause", lang),
                    font=("Segoe UI", 9, "bold"),
                    bg=UI.surface_3,
                    fg=UI.text,
                    relief="flat",
                    padx=12,
                    pady=5,
                    cursor="hand2",
                    command=_run_and_close(on_pause),
                ).pack(side="right", padx=(0, 8))

            if on_open_dashboard is not None:
                tk.Button(
                    btn_frame,
                    text=t("status_summary_btn_dashboard", lang),
                    font=("Segoe UI", 9),
                    bg=UI.surface_3,
                    fg=UI.text,
                    relief="flat",
                    padx=12,
                    pady=5,
                    cursor="hand2",
                    command=_run_and_close(on_open_dashboard),
                ).pack(side="right", padx=(0, 8))

            if on_refresh is not None:
                tk.Button(
                    btn_frame,
                    text=t("myday_refresh", lang),
                    font=("Segoe UI", 9),
                    bg=UI.surface_3,
                    fg=UI.text,
                    relief="flat",
                    padx=12,
                    pady=5,
                    cursor="hand2",
                    command=_run_and_close(on_refresh),
                ).pack(side="right", padx=(0, 8))

            if on_retry is not None and (not conn_ok or bool(summary.get("sync_failed", False))):
                tk.Button(
                    btn_frame,
                    text=t("status_summary_btn_retry", lang),
                    font=("Segoe UI", 9),
                    bg=UI.surface_3,
                    fg=UI.text,
                    relief="flat",
                    padx=12,
                    pady=5,
                    cursor="hand2",
                    command=_run_and_close(on_retry),
                ).pack(side="left")

            root.protocol("WM_DELETE_WINDOW", _close)
            root.bind("<Escape>", lambda _event: _close())
            apply_rtl(root, lang)
            root.update_idletasks()
            req_h = root.winfo_reqheight()
            if req_h > root.winfo_height():
                root.geometry(f"{root.winfo_width()}x{req_h}")
            root.lift()
            root.focus_force()

        except Exception as exc:
            logger.error("Error showing status summary dialog: %s", exc)

    dispatch_to_ui(_show)


# =====================================================================
# Remote Meeting Project-Switch Dialogs (Start & End)
# =====================================================================

def remote_meeting_other_projects(
    current_project_name: str,
    remote_projects: list[tuple[int, str]],
    current_project_id: int | None = None,
) -> list[tuple[int, str]]:
    """Projects offered after "another project" — never the current one.

    Choosing the project the employee is already clocked into used to clock
    out and straight back in on the same attendance. That is not a switch:
    it manufactures a fresh session (and a fresh meeting boundary) without
    changing project, so the option must not be offered at all. When the
    current project id is unknown, fall back to matching by name.
    """
    if current_project_id is not None:
        return [
            (pid, name)
            for pid, name in remote_projects
            if pid != current_project_id
        ]
    return [
        (pid, name)
        for pid, name in remote_projects
        if name != current_project_name
    ]


def show_remote_meeting_start_dialog_async(
    current_project_name: str,
    remote_projects: list[tuple[int, str]],
    on_result: Callable[[str, int | None, str | None], None],
    lang: str = "en",
    current_project_id: int | None = None,
) -> None:
    """Ask whether a detected meeting belongs to the current remote project or another.

    ``current_project_id`` hides the active project from the "another project"
    picker, so the dialog cannot produce a no-op clock-out/clock-in on it.

    ``on_result(choice, project_id, project_name)`` receives:
    - ``("same", None, None)``
    - ``("switch", project_id, project_name)``
    - ``("unlisted", None, None)``
    """
    if not is_tkinter_available():
        on_result("same", None, None)
        return

    def _show() -> None:
        closed = False
        # Held outside the ``try`` so a failure halfway through the build can
        # destroy the half-drawn window: a crash between the title and the
        # buttons used to leave an empty "Meeting Detected" box on screen.
        root: tk.Toplevel | None = None
        try:
            master = ensure_ui_thread()
            if master is None:
                on_result("same", None, None)
                return
            root = tk.Toplevel(master)
            root.title(t("remote_meeting_start_title", lang))
            root.attributes("-topmost", True)
            root.resizable(False, False)
            fit_dialog(root, 420, 220)
            root.configure(bg=UI.bg)

            frame = tk.Frame(root, bg=UI.bg, padx=16, pady=14)
            frame.pack(fill="both", expand=True)

            tk.Label(
                frame,
                text="📹 " + t("remote_meeting_start_title", lang),
                font=("Segoe UI", 11, "bold"),
                bg=UI.bg,
                fg=UI.accent,
                anchor="w",
            ).pack(fill="x", pady=(0, 6))

            tk.Label(
                frame,
                text=t("remote_meeting_start_prompt", lang, project=current_project_name or "-"),
                font=("Segoe UI", 10),
                bg=UI.bg,
                fg=UI.text,
                wraplength=380,
                justify="right" if lang == "ar" else "left",
                anchor="w",
            ).pack(fill="x", pady=(0, 10))

            picker_frame = tk.Frame(frame, bg=UI.bg)
            not_in_list_label = t("remote_meeting_not_in_list", lang)
            other_projects = remote_meeting_other_projects(
                current_project_name, remote_projects, current_project_id
            )
            option_labels = [name for _pid, name in other_projects] + [not_in_list_label]
            # Combobox shows bidi-wrapped names; comparisons below strip the
            # invisible marks first so raw Server names still match.
            display_labels = [bidi_text(lbl, lang) for lbl in option_labels]
            selected_var = tk.StringVar(
                value=bidi_text(option_labels[0], lang) if option_labels else bidi_text(not_in_list_label, lang)
            )

            tk.Label(
                picker_frame,
                text=t("remote_meeting_pick_project", lang),
                font=("Segoe UI", 9),
                bg=UI.bg,
                fg=UI.muted,
                anchor="w",
            ).pack(fill="x", pady=(0, 4))

            combo = ttk.Combobox(
                picker_frame,
                textvariable=selected_var,
                values=display_labels,
                state="readonly",
                width=44,
            )
            combo.pack(fill="x", pady=(0, 8))

            def _finish(choice: str, pid: int | None = None, pname: str | None = None) -> None:
                nonlocal closed
                if closed:
                    return
                closed = True
                try:
                    root.destroy()
                except Exception:
                    pass
                try:
                    on_result(choice, pid, pname)
                except Exception as exc:
                    logger.error("Error in remote meeting start callback: %s", exc)

            def _on_confirm_other() -> None:
                chosen = strip_bidi(selected_var.get())
                if chosen == not_in_list_label:
                    _finish("unlisted", None, None)
                    return
                for pid, name in other_projects:
                    if name == chosen:
                        _finish("switch", pid, name)
                        return
                _finish("unlisted", None, None)

            picker_btn_frame = tk.Frame(picker_frame, bg=UI.bg)
            picker_btn_frame.pack(fill="x")

            btn_frame = tk.Frame(frame, bg=UI.bg)
            btn_frame.pack(fill="x", pady=(4, 0))

            def _show_main() -> None:
                picker_frame.pack_forget()
                btn_frame.pack(fill="x", pady=(4, 0))
                root.update_idletasks()
                req_h = root.winfo_reqheight()
                if req_h != root.winfo_height():
                    root.geometry(f"{root.winfo_width()}x{max(220, req_h + 8)}")

            def _show_other() -> None:
                btn_frame.pack_forget()
                picker_frame.pack(fill="x", pady=(0, 4))
                root.update_idletasks()
                req_h = root.winfo_reqheight()
                if req_h > root.winfo_height():
                    root.geometry(f"{root.winfo_width()}x{req_h + 10}")

            confirm_btn = tk.Button(
                picker_btn_frame,
                text=t("remote_meeting_confirm", lang),
                font=("Segoe UI", 9, "bold"),
                bg=UI.accent,
                fg="#ffffff",
                relief="flat",
                padx=14,
                pady=5,
                cursor="hand2",
                command=_on_confirm_other,
            )
            confirm_btn.pack(side="right" if lang != "ar" else "left", padx=4)

            back_btn = tk.Button(
                picker_btn_frame,
                text=t("remote_meeting_back", lang),
                font=("Segoe UI", 9),
                bg=UI.surface_3,
                fg=UI.text,
                relief="flat",
                padx=12,
                pady=5,
                cursor="hand2",
                command=_show_main,
            )
            back_btn.pack(side="left" if lang != "ar" else "right", padx=4)

            same_btn = tk.Button(
                btn_frame,
                text=t("remote_meeting_same_project", lang),
                font=("Segoe UI", 9, "bold"),
                bg=UI.accent,
                fg="#ffffff",
                relief="flat",
                padx=12,
                pady=5,
                cursor="hand2",
                command=lambda: _finish("same", None, None),
            )
            same_btn.pack(side="left" if lang != "ar" else "right", padx=4)

            other_btn = tk.Button(
                btn_frame,
                text=t("remote_meeting_other_project", lang),
                font=("Segoe UI", 9),
                bg=UI.surface_3,
                fg=UI.text,
                relief="flat",
                padx=12,
                pady=5,
                cursor="hand2",
                command=_show_other,
            )
            other_btn.pack(side="right" if lang != "ar" else "left", padx=4)

            root.protocol("WM_DELETE_WINDOW", lambda: _finish("same", None, None))
            apply_rtl(root, lang)
            root.update_idletasks()
            req_h = root.winfo_reqheight()
            if req_h > root.winfo_height():
                root.geometry(f"{root.winfo_width()}x{req_h + 8}")
            root.lift()
            root.focus_force()
        except Exception as exc:
            logger.error("Error showing remote meeting start dialog: %s", exc)
            if root is not None:
                try:
                    root.destroy()
                except Exception:
                    pass
            on_result("same", None, None)

    dispatch_to_ui(_show)


def remote_meeting_end_mode(
    mode: str,
    prev_project_name: str | None,
    curr_project_name: str | None,
    prev_project_id: int | None = None,
    curr_project_id: int | None = None,
) -> str:
    """Treat a "switched" meeting that ended on the same project as "same".

    A session left over from the old same-project clock-out/clock-in path can
    reach the end dialog with ``mode="switched"`` while both projects are the
    same. Offering both "return to X" and "continue on X" there is misleading,
    and "return" would close and reopen the very same attendance.
    """
    if mode != "switched":
        return mode
    if prev_project_id is not None and curr_project_id is not None:
        same = str(prev_project_id) == str(curr_project_id)
    else:
        same = bool(prev_project_name) and prev_project_name == curr_project_name
    return "same" if same else mode


def show_remote_meeting_end_dialog_async(
    mode: str,
    prev_project_name: str | None,
    curr_project_name: str | None,
    remote_projects: list[tuple[int, str]],
    on_result: Callable[[str, int | None, str | None], None],
    lang: str = "en",
    timeout_seconds: int = 120,
    prev_project_id: int | None = None,
    curr_project_id: int | None = None,
) -> None:
    """Prompt when a meeting ends in remote mode, with a 120s auto-clock-out timeout.

    ``mode`` is ``"same"``, ``"switched"``, or ``"unlisted"``. A nominal switch
    between the same project is collapsed to ``"same"`` so the dialog never
    offers two equivalent choices (or a needless clock-out/clock-in).

    ``on_result(action, project_id, project_name)`` receives:
    - ``("return_prev", None, None)``
    - ``("keep_curr", None, None)``
    - ``("project", project_id, project_name)``
    - ``("clockout", None, None)``
    """
    if not is_tkinter_available():
        on_result("clockout", None, None)
        return

    effective_mode = remote_meeting_end_mode(
        mode, prev_project_name, curr_project_name, prev_project_id, curr_project_id
    )

    def _show() -> None:
        closed = False
        remaining = max(5, int(timeout_seconds))
        root: tk.Toplevel | None = None
        try:
            master = ensure_ui_thread()
            if master is None:
                on_result("clockout", None, None)
                return
            root = tk.Toplevel(master)
            root.title(t("remote_meeting_end_title", lang))
            root.attributes("-topmost", True)
            root.resizable(False, False)
            # 510px: the three action buttons (return / continue / clock-out)
            # used to clip the clock-out label in Arabic with long project
            # names at 440px.
            fit_dialog(root, 510, 230)
            root.configure(bg=UI.bg)

            frame = tk.Frame(root, bg=UI.bg, padx=16, pady=14)
            frame.pack(fill="both", expand=True)

            tk.Label(
                frame,
                text="✅ " + t("remote_meeting_end_title", lang),
                font=("Segoe UI", 11, "bold"),
                bg=UI.bg,
                fg=UI.accent,
                anchor="w",
            ).pack(fill="x", pady=(0, 6))

            if effective_mode == "switched":
                prompt_text = t(
                    "remote_meeting_end_prompt_switched",
                    lang,
                    prev=prev_project_name or "-",
                    curr=curr_project_name or "-",
                )
            elif effective_mode == "unlisted":
                prompt_text = t("remote_meeting_end_prompt_unlisted", lang)
            else:
                prompt_text = t(
                    "remote_meeting_end_prompt_same",
                    lang,
                    curr=curr_project_name or "-",
                )

            tk.Label(
                frame,
                text=prompt_text,
                font=("Segoe UI", 10),
                bg=UI.bg,
                fg=UI.text,
                wraplength=400,
                justify="right" if lang == "ar" else "left",
                anchor="w",
            ).pack(fill="x", pady=(0, 8))

            timeout_lbl = tk.Label(
                frame,
                text=bidi_text(t("remote_meeting_timeout_note", lang, seconds=remaining), lang),
                font=("Segoe UI", 9),
                bg=UI.bg,
                fg=UI.muted,
                anchor="w",
            )
            timeout_lbl.pack(fill="x", pady=(0, 10))

            def _finish(action: str, pid: int | None = None, pname: str | None = None) -> None:
                nonlocal closed
                if closed:
                    return
                closed = True
                try:
                    root.destroy()
                except Exception:
                    pass
                try:
                    on_result(action, pid, pname)
                except Exception as exc:
                    logger.error("Error in remote meeting end callback: %s", exc)

            if effective_mode == "unlisted":
                not_in_list_label = t("remote_meeting_not_in_list", lang)
                option_labels = [name for _pid, name in remote_projects] + [not_in_list_label]
                display_labels = [bidi_text(lbl, lang) for lbl in option_labels]
                selected_var = tk.StringVar(
                    value=bidi_text(option_labels[0], lang) if option_labels else bidi_text(not_in_list_label, lang)
                )
                combo = ttk.Combobox(
                    frame,
                    textvariable=selected_var,
                    values=display_labels,
                    state="readonly",
                    width=46,
                )
                combo.pack(fill="x", pady=(0, 10))

                def _confirm_unlisted() -> None:
                    chosen = strip_bidi(selected_var.get())
                    if chosen == not_in_list_label:
                        _finish("clockout", None, None)
                        return
                    for pid, name in remote_projects:
                        if name == chosen:
                            _finish("project", pid, name)
                            return
                    _finish("clockout", None, None)

                tk.Button(
                    frame,
                    text=t("remote_meeting_confirm", lang),
                    font=("Segoe UI", 9, "bold"),
                    bg=UI.accent,
                    fg="#ffffff",
                    relief="flat",
                    padx=14,
                    pady=5,
                    cursor="hand2",
                    command=_confirm_unlisted,
                ).pack(anchor="e" if lang != "ar" else "w")
            else:
                actions_frame = tk.Frame(frame, bg=UI.bg)
                actions_frame.pack(fill="x", pady=(4, 0))
                btn_frame = tk.Frame(actions_frame, bg=UI.bg)
                btn_frame.pack(fill="x")

                # Same idea as the start prompt: after the meeting the
                # employee can pick *any* other project to continue on from a
                # dropdown, which clocks out the current attendance and
                # clocks in on the chosen one.
                picker_frame = tk.Frame(frame, bg=UI.bg)
                other_projects = remote_meeting_other_projects(
                    curr_project_name or "", remote_projects, curr_project_id
                )
                option_labels = [name for _pid, name in other_projects]
                display_labels = [bidi_text(lbl, lang) for lbl in option_labels]
                selected_var = tk.StringVar(
                    value=bidi_text(option_labels[0], lang) if option_labels else ""
                )

                tk.Label(
                    picker_frame,
                    text=t("remote_meeting_end_pick_project", lang),
                    font=("Segoe UI", 9),
                    bg=UI.bg,
                    fg=UI.muted,
                    anchor="w",
                ).pack(fill="x", pady=(0, 4))

                combo = ttk.Combobox(
                    picker_frame,
                    textvariable=selected_var,
                    values=display_labels,
                    state="readonly",
                    width=44,
                )
                combo.pack(fill="x", pady=(0, 8))

                picker_btn_frame = tk.Frame(picker_frame, bg=UI.bg)
                picker_btn_frame.pack(fill="x")

                def _on_confirm_project() -> None:
                    chosen = strip_bidi(selected_var.get())
                    for pid, name in other_projects:
                        if name == chosen:
                            _finish("project", pid, name)
                            return

                def _show_buttons() -> None:
                    picker_frame.pack_forget()
                    actions_frame.pack(fill="x", pady=(4, 0))
                    root.update_idletasks()
                    req_h = root.winfo_reqheight()
                    if req_h != root.winfo_height():
                        root.geometry(f"{root.winfo_width()}x{max(230, req_h + 8)}")

                def _show_picker() -> None:
                    actions_frame.pack_forget()
                    picker_frame.pack(fill="x", pady=(0, 4))
                    root.update_idletasks()
                    req_h = root.winfo_reqheight()
                    if req_h > root.winfo_height():
                        root.geometry(f"{root.winfo_width()}x{req_h + 10}")

                tk.Button(
                    picker_btn_frame,
                    text=t("remote_meeting_confirm", lang),
                    font=("Segoe UI", 9, "bold"),
                    bg=UI.accent,
                    fg="#ffffff",
                    relief="flat",
                    padx=14,
                    pady=5,
                    cursor="hand2",
                    command=_on_confirm_project,
                ).pack(side="right" if lang != "ar" else "left", padx=4)

                tk.Button(
                    picker_btn_frame,
                    text=t("remote_meeting_back", lang),
                    font=("Segoe UI", 9),
                    bg=UI.surface_3,
                    fg=UI.text,
                    relief="flat",
                    padx=12,
                    pady=5,
                    cursor="hand2",
                    command=_show_buttons,
                ).pack(side="left" if lang != "ar" else "right", padx=4)

                if effective_mode == "switched":
                    tk.Button(
                        btn_frame,
                        text=t("remote_meeting_return_prev", lang, prev=prev_project_name or "-"),
                        font=("Segoe UI", 9, "bold"),
                        bg=UI.accent,
                        fg="#ffffff",
                        relief="flat",
                        padx=10,
                        pady=5,
                        cursor="hand2",
                        command=lambda: _finish("return_prev", None, None),
                    ).pack(side="left" if lang != "ar" else "right", padx=3)

                tk.Button(
                    btn_frame,
                    text=t("remote_meeting_keep_curr", lang, curr=curr_project_name or "-"),
                    font=("Segoe UI", 9, "bold" if effective_mode != "switched" else "normal"),
                    bg=UI.accent if effective_mode != "switched" else UI.surface_3,
                    fg="#ffffff" if effective_mode != "switched" else UI.text,
                    relief="flat",
                    padx=10,
                    pady=5,
                    cursor="hand2",
                    command=lambda: _finish("keep_curr", None, None),
                ).pack(side="left" if lang != "ar" else "right", padx=3)

                tk.Button(
                    btn_frame,
                    text=t("remote_meeting_clock_out", lang),
                    font=("Segoe UI", 9),
                    bg="#b91c1c",
                    fg="#ffffff",
                    relief="flat",
                    padx=10,
                    pady=5,
                    cursor="hand2",
                    command=lambda: _finish("clockout", None, None),
                ).pack(side="right" if lang != "ar" else "left", padx=3)

                if option_labels:
                    btn_row2 = tk.Frame(actions_frame, bg=UI.bg)
                    btn_row2.pack(fill="x")
                    tk.Button(
                        btn_row2,
                        text=t("remote_meeting_other_project", lang),
                        font=("Segoe UI", 9),
                        bg=UI.surface_3,
                        fg=UI.text,
                        relief="flat",
                        padx=10,
                        pady=5,
                        cursor="hand2",
                        command=_show_picker,
                    ).pack(anchor="e" if lang != "ar" else "w", pady=(6, 0))

            def _countdown() -> None:
                nonlocal remaining
                if closed:
                    return
                remaining -= 1
                if remaining <= 0:
                    _finish("clockout", None, None)
                    return
                try:
                    timeout_lbl.config(
                        text=bidi_text(t("remote_meeting_timeout_note", lang, seconds=remaining), lang)
                    )
                    root.after(1000, _countdown)
                except Exception:
                    pass

            root.after(1000, _countdown)
            root.protocol("WM_DELETE_WINDOW", lambda: _finish("clockout", None, None))
            apply_rtl(root, lang)
            root.update_idletasks()
            req_h = root.winfo_reqheight()
            if req_h > root.winfo_height():
                root.geometry(f"{root.winfo_width()}x{req_h + 10}")
            root.lift()
            root.focus_force()
        except Exception as exc:
            logger.error("Error showing remote meeting end dialog: %s", exc)
            if root is not None:
                try:
                    root.destroy()
                except Exception:
                    pass
            on_result("clockout", None, None)

    dispatch_to_ui(_show)
