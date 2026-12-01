"""
Missing Clock-in Banner — FR-04.3 & FR-05.1

Non-modal Tkinter Toplevel that persists on screen. Must be created and
 manipulated on the dedicated UI thread via ``dispatch_to_ui``.
"""

from __future__ import annotations

import logging
import threading
import tkinter as tk
from tkinter import ttk
from datetime import datetime, timezone
from typing import Callable

from time_tracker.localization.i18n import t

logger = logging.getLogger(__name__)

BANNER_WARNING_BG = "#FFF8E1"
BANNER_WARNING_FG = "#5D4037"
BANNER_WARNING_BORDER = "#F9A825"
BANNER_SUCCESS_BG = "#E8F5E9"
BANNER_SUCCESS_FG = "#1B5E20"
BANNER_SUCCESS_BORDER = "#43A047"
BANNER_WIDTH = 520


class MissingClockinBanner:
    """Persistent banner with a warning mode and a Remote Active mode."""

    def __init__(
        self,
        parent: tk.Tk | tk.Toplevel,
        lang: str,
        *,
        project_name: str | None = None,
        on_retry: Callable[[], None] | None = None,
        on_opt_out: Callable[[], None] | None = None,
        on_hide: Callable[[], None] | None = None,
    ) -> None:
        self._lang = lang
        self._project_name = project_name
        self._on_retry = on_retry
        self._on_opt_out = on_opt_out
        self._on_hide = on_hide
        self._retry_btn: ttk.Button | None = None
        self._status_label: tk.Label | None = None
        self._window: tk.Toplevel | None = None
        self._live_timer_id: str | None = None
        self._start_utc: datetime | None = None
        self._build(parent)

    def _build(self, parent: tk.Tk | tk.Toplevel) -> None:
        win = tk.Toplevel(parent)
        win.withdraw()
        win.title("")
        win.resizable(False, False)
        win.overrideredirect(True)
        win.attributes("-topmost", True)
        win.configure(bg=BANNER_WARNING_BG)

        frame = tk.Frame(win, bg=BANNER_WARNING_BORDER, bd=2)
        frame.pack(fill="both", expand=True)
        inner = tk.Frame(frame, bg=BANNER_WARNING_BG, padx=16, pady=12)
        inner.pack(fill="both", expand=True)

        align = "right" if self._lang == "ar" else "left"
        side = "right" if self._lang == "ar" else "left"

        header = tk.Frame(inner, bg=BANNER_WARNING_BG)
        header.pack(fill="x")
        tk.Label(
            header,
            text="⚠️",
            font=("Segoe UI Emoji", 18),
            bg=BANNER_WARNING_BG,
            fg=BANNER_WARNING_FG,
        ).pack(side=side)
        tk.Label(
            header,
            text=t("banner_missing_clockin_title", self._lang),
            font=("Segoe UI", 13, "bold"),
            bg=BANNER_WARNING_BG,
            fg=BANNER_WARNING_FG,
        ).pack(side=side, padx=(8, 0))

        tk.Label(
            inner,
            text=t("banner_missing_clockin_message", self._lang),
            font=("Segoe UI", 10),
            bg=BANNER_WARNING_BG,
            fg=BANNER_WARNING_FG,
            wraplength=BANNER_WIDTH - 40,
            justify=align,
        ).pack(fill="x", pady=(6, 2))

        if self._project_name:
            tk.Label(
                inner,
                text=t("banner_expected_project", self._lang, project=self._project_name),
                font=("Segoe UI", 9),
                bg=BANNER_WARNING_BG,
                fg="#888888",
                justify=align,
            ).pack(fill="x")

        self._status_label = tk.Label(
            inner,
            text="",
            font=("Segoe UI", 9, "italic"),
            bg=BANNER_WARNING_BG,
            fg=BANNER_WARNING_FG,
            justify=align,
        )
        self._status_label.pack(fill="x", pady=(4, 0))

        btn_frame = tk.Frame(inner, bg=BANNER_WARNING_BG)
        btn_frame.pack(fill="x", pady=(10, 0))
        self._retry_btn = ttk.Button(
            btn_frame,
            text=t("banner_btn_retry", self._lang),
            command=self._handle_retry,
        )
        self._retry_btn.pack(side=side, padx=(0, 8))
        ttk.Button(
            btn_frame,
            text=t("banner_btn_optout", self._lang),
            command=self._handle_opt_out,
        ).pack(side=side)

        help_lbl = tk.Label(
            inner,
            text=t("banner_help_link", self._lang),
            font=("Segoe UI", 9, "underline"),
            bg=BANNER_WARNING_BG,
            fg="#1565C0",
            cursor="hand2",
        )
        help_lbl.pack(fill="x", pady=(6, 0))
        help_lbl.bind("<Button-1>", self._show_help)

        self._window = win
        self._position_window()
        win.deiconify()
        win.bind("<Tab>", lambda _event: win.focus_set())
        self._retry_btn.focus_set()

    def _position_window(self) -> None:
        if self._window is None:
            return
        self._window.update_idletasks()
        screen_width = self._window.winfo_screenwidth()
        width = BANNER_WIDTH
        height = self._window.winfo_reqheight()
        x = max(0, (screen_width - width) // 2)
        self._window.geometry(f"{width}x{height}+{x}+40")

    def show_retry_pending(self) -> None:
        if self._status_label is not None:
            self._status_label.config(text=t("banner_retry_checking", self._lang))
        if self._retry_btn is not None:
            self._retry_btn.config(state="disabled")

    def show_retry_failed(self, reason: str = "no_clockin") -> None:
        msg = (
            t("banner_retry_no_clockin", self._lang)
            if reason == "no_clockin"
            else t("banner_retry_network_error", self._lang)
        )
        if self._status_label is not None:
            self._status_label.config(text=msg, fg="#C62828")
        if self._retry_btn is not None:
            self._retry_btn.config(state="normal")

    def close(self) -> None:
        win = self._window
        if win is None:
            return
        # Hide first: even if Tk refuses to destroy the window (a stale
        # callback can make destroy() raise "can't delete Tcl command"), the
        # banner must never stay on screen after the user clicks Hide.
        try:
            win.withdraw()
        except Exception:
            pass
        if self._live_timer_id:
            try:
                win.after_cancel(self._live_timer_id)
            except Exception:
                pass
            self._live_timer_id = None
        try:
            win.destroy()
        except Exception as exc:
            logger.debug("Could not destroy banner window: %s", exc)
        self._window = None
        self._start_utc = None
        self._retry_btn = None
        self._status_label = None

    # ── Remote Active mode ───────────────────────────────────────────────────

    def switch_to_remote_active(
        self, project_name: str | None, started_at_utc: str | None, lang: str
    ) -> None:
        if self._window is None:
            return
        for child in list(self._window.winfo_children()):
            child.destroy()

        self._lang = lang
        self._window.configure(bg=BANNER_SUCCESS_BG)
        frame = tk.Frame(self._window, bg=BANNER_SUCCESS_BORDER, bd=2)
        frame.pack(fill="both", expand=True)
        inner = tk.Frame(frame, bg=BANNER_SUCCESS_BG, padx=16, pady=12)
        inner.pack(fill="both", expand=True)
        align = "right" if lang == "ar" else "left"
        side = "right" if lang == "ar" else "left"

        header = tk.Frame(inner, bg=BANNER_SUCCESS_BG)
        header.pack(fill="x")
        tk.Label(
            header,
            text="✅",
            font=("Segoe UI Emoji", 18),
            bg=BANNER_SUCCESS_BG,
        ).pack(side=side)
        tk.Label(
            header,
            text=t("banner_remote_active_title", lang),
            font=("Segoe UI", 13, "bold"),
            bg=BANNER_SUCCESS_BG,
            fg=BANNER_SUCCESS_FG,
        ).pack(side=side, padx=(8, 0))

        project_label = project_name or t("menu_project_none", lang)
        tk.Label(
            inner,
            text=t("banner_remote_active_project", lang, project=project_label),
            font=("Segoe UI", 10, "bold"),
            bg=BANNER_SUCCESS_BG,
            fg=BANNER_SUCCESS_FG,
            justify=align,
        ).pack(fill="x", pady=(6, 2))

        started_text = ""
        if started_at_utc:
            try:
                parsed = datetime.fromisoformat(started_at_utc.replace("Z", "+00:00"))
                started_text = t(
                    "banner_remote_started_at",
                    lang,
                    time=parsed.astimezone().strftime("%H:%M"),
                )
            except (TypeError, ValueError):
                pass

        self._status_label = tk.Label(
            inner,
            text=started_text,
            font=("Segoe UI", 9),
            bg=BANNER_SUCCESS_BG,
            fg=BANNER_SUCCESS_FG,
            justify=align,
        )
        self._status_label.pack(fill="x")

        self._start_utc = datetime.now(timezone.utc)
        self._tick_duration(inner, lang)
        ttk.Button(
            inner,
            text=t("banner_btn_hide", lang),
            command=self._handle_hide,
        ).pack(pady=(10, 0))
        self._position_window()

    def _tick_duration(self, parent: tk.Frame, lang: str) -> None:
        duration_label = tk.Label(
            parent,
            font=("Segoe UI", 9),
            bg=BANNER_SUCCESS_BG,
            fg="#555555",
        )
        duration_label.pack(fill="x")

        def _update() -> None:
            if self._window is None:
                return
            if self._start_utc is not None:
                elapsed = int((datetime.now(timezone.utc) - self._start_utc).total_seconds())
                hours, remainder = divmod(elapsed, 3600)
                minutes, seconds = divmod(remainder, 60)
                try:
                    duration_label.config(
                        text=t(
                            "banner_duration",
                            lang,
                            duration=f"{hours:02d}:{minutes:02d}:{seconds:02d}",
                        )
                    )
                except tk.TclError:
                    return
            # Schedule on the Toplevel, not on the child label: an ``after``
            # registered on a child makes Toplevel.destroy() fail with
            # "can't delete Tcl command" and leaves the banner stuck open.
            try:
                self._live_timer_id = self._window.after(1000, _update)
            except tk.TclError:
                return

        _update()

    def set_on_hide(self, callback: Callable[[], None]) -> None:
        """Wire the hide callback when a warning banner switches modes."""
        self._on_hide = callback

    # ── Button handlers ──────────────────────────────────────────────────────

    def _handle_retry(self) -> None:
        self.show_retry_pending()
        if self._on_retry is not None:
            threading.Thread(target=self._on_retry, daemon=True).start()

    def _handle_opt_out(self) -> None:
        if self._on_opt_out is not None:
            threading.Thread(target=self._on_opt_out, daemon=True).start()

    def _handle_hide(self) -> None:
        self.close()
        if self._on_hide is not None:
            self._on_hide()

    def _show_help(self, _event: object = None) -> None:
        import tkinter.messagebox as mb

        mb.showinfo(
            t("banner_help_title", self._lang),
            t("banner_help_body", self._lang),
        )
