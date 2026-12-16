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

from time_tracker.core.away_clockout import AUTO_CLOCKOUT_GRACE_SECONDS
from time_tracker.localization.i18n import t
from time_tracker.localization.clock import fmt_clock
from time_tracker.ui.dialogs import bidi_text, strip_bidi

logger = logging.getLogger(__name__)

BANNER_WARNING_BG = "#FFF8E1"
BANNER_WARNING_FG = "#5D4037"
BANNER_WARNING_BORDER = "#F9A825"
BANNER_SUCCESS_BG = "#E8F5E9"
BANNER_SUCCESS_FG = "#1B5E20"
BANNER_SUCCESS_BORDER = "#43A047"
BANNER_WIDTH = 520
#: How long ✕ / Escape silences the prompt before it comes back.
SNOOZE_MINUTES = 30


class MissingClockinBanner:
    """Persistent banner with a warning mode and a Remote Active mode."""

    def __init__(
        self,
        parent: tk.Tk | tk.Toplevel,
        lang: str,
        *,
        project_name: str | None = None,
        auto_closed: bool = False,
        #: How long the employee was away when the guard closed the session.
        #: Defaults to the guard's own grace period, so the wording on the
        #: banner cannot drift from the behaviour.
        away_minutes: int = AUTO_CLOCKOUT_GRACE_SECONDS // 60,
        close_reason: str | None = None,
        previous_project_id: str | None = None,
        load_clock_in_options: Callable[
            [Callable[[list[tuple[int, str]], str | None], None]], None
        ] | None = None,
        on_clock_in: Callable[
            [int, Callable[[str], None], Callable[[], None]], None
        ] | None = None,
        on_retry: Callable[[], None] | None = None,
        on_opt_out: Callable[[], None] | None = None,
        on_dismiss: Callable[[], None] | None = None,
        on_hide: Callable[[], None] | None = None,
    ) -> None:
        self._lang = lang
        self._project_name = project_name
        #: True when the session was closed *for* the employee (idle, locked
        #: screen, laptop closed, app quit) rather than never started. Same two
        #: buttons: the way back is identical, only the explanation changes.
        self._auto_closed = auto_closed
        self._away_minutes = max(1, int(away_minutes))
        #: Why the Desktop closed it: ``"away"`` (the away guard) or
        #: ``"quit"`` (the employee closed the app). Telling someone who quit
        #: that "there was no activity" for the grace period would be a small lie.
        self._close_reason = str(close_reason or "away").strip().casefold()
        self._previous_project_id = (
            str(previous_project_id).strip()
            if previous_project_id is not None and str(previous_project_id).strip()
            else None
        )
        self._load_clock_in_options = load_clock_in_options
        self._on_clock_in = on_clock_in
        self._on_retry = on_retry
        self._on_opt_out = on_opt_out
        self._on_dismiss = on_dismiss
        self._on_hide = on_hide
        self._retry_btn: ttk.Button | None = None
        self._clockin_btn: ttk.Button | None = None
        self._project_combo: ttk.Combobox | None = None
        self._select_project_label: tk.Label | None = None
        self._picker_anchor: tk.Frame | None = None
        self._project_options: list[tuple[int, str]] = []
        self._clockin_busy: bool = False
        self._status_label: tk.Label | None = None
        self._window: tk.Toplevel | None = None
        self._live_timer_id: str | None = None
        self._start_utc: datetime | None = None
        #: Live day total: the banner shows how much of the day is worked, not
        #: how long this one attendance has been open. A clock-out and clock-in
        #: at lunch must not restart the day at 00:00:00.
        self._day_total_provider: Callable[[], int] | None = None
        self._day_base_seconds: int = 0
        self._day_base_at: datetime | None = None
        #: Pointer offset captured on press, so a borderless window can be moved.
        self._drag_offset: tuple[int, int] | None = None
        self._build(parent)

    def _title_key(self) -> str:
        """Which heading explains this prompt."""
        if not self._auto_closed:
            return "banner_missing_clockin_title"
        if self._close_reason == "quit":
            return "banner_quit_closed_title"
        return "banner_auto_closed_title"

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
        # Close (✕) on the opposite corner of the reading direction. Packed
        # first so it stays glued to its edge when the title grows.
        close_lbl = tk.Label(
            header,
            text="✕",
            font=("Segoe UI", 12, "bold"),
            bg=BANNER_WARNING_BG,
            fg="#9E9E9E",
            cursor="hand2",
            padx=4,
        )
        close_lbl.pack(side="left" if self._lang == "ar" else "right")
        close_lbl.bind("<Button-1>", self._handle_dismiss)
        close_lbl.bind("<Enter>", lambda _e: close_lbl.config(fg="#424242"))
        close_lbl.bind("<Leave>", lambda _e: close_lbl.config(fg="#9E9E9E"))
        tk.Label(
            header,
            text="⚠️",
            font=("Segoe UI Emoji", 18),
            bg=BANNER_WARNING_BG,
            fg=BANNER_WARNING_FG,
        ).pack(side=side)
        tk.Label(
            header,
            text=t(
                self._title_key(),
                self._lang,
            ),
            font=("Segoe UI", 13, "bold"),
            bg=BANNER_WARNING_BG,
            fg=BANNER_WARNING_FG,
        ).pack(side=side, padx=(8, 0))

        if self._auto_closed:
            message = t(
                "banner_quit_closed_message"
                if self._close_reason == "quit"
                else "banner_auto_closed_message",
                self._lang,
                minutes=self._away_minutes,
            )
        else:
            message = t("banner_missing_clockin_message", self._lang)
        tk.Label(
            inner,
            text=bidi_text(message, self._lang),
            font=("Segoe UI", 10),
            bg=BANNER_WARNING_BG,
            fg=BANNER_WARNING_FG,
            wraplength=BANNER_WIDTH - 40,
            justify=align,
        ).pack(fill="x", pady=(6, 2))

        if self._project_name:
            project_key = (
                "banner_previous_project"
                if self._auto_closed and self._close_reason != "quit"
                else "banner_expected_project"
            )
            tk.Label(
                inner,
                text=bidi_text(t(project_key, self._lang, project=self._project_name), self._lang),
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
            wraplength=BANNER_WIDTH - 40,
            justify=align,
        )
        self._status_label.pack(fill="x", pady=(4, 0))

        is_auto_clockin_mode = bool(
            self._auto_closed
            and self._close_reason != "quit"
            and self._on_clock_in is not None
        )
        if is_auto_clockin_mode:
            self._build_auto_clockin_controls(win, inner, align=align)
        else:
            btn_frame = tk.Frame(inner, bg=BANNER_WARNING_BG)
            btn_frame.pack(fill="x", pady=(10, 0))
            self._retry_btn = ttk.Button(
                btn_frame,
                text=t("banner_btn_retry", self._lang),
                command=self._handle_retry,
            )
            # Both buttons share the row: packed to their natural size they overflow
            # the 520 px banner and the longer label is clipped at its first letter.
            self._retry_btn.pack(side=side, padx=(0, 8), expand=True, fill="x")
            ttk.Button(
                btn_frame,
                text=t("banner_btn_optout", self._lang),
                command=self._handle_opt_out,
            ).pack(side=side, expand=True, fill="x")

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

        tk.Label(
            inner,
            text=t("banner_dismiss_hint", self._lang),
            font=("Segoe UI", 8),
            bg=BANNER_WARNING_BG,
            fg="#8D6E63",
            wraplength=BANNER_WIDTH - 40,
            justify=align,
        ).pack(fill="x", pady=(4, 0))

        self._window = win
        self._position_window()
        win.deiconify()
        win.bind("<Tab>", lambda _event: win.focus_set())
        # Escape is the keyboard twin of the ✕ button: on a break, the banner
        # must never be a window the employee cannot get rid of.
        win.bind("<Escape>", self._handle_dismiss)
        # Borderless windows cannot be moved by the window manager, and a banner
        # parked on top of the exact button the employee needs is worse than no
        # banner at all. Dragging is bound on the Toplevel so it works from any
        # label in the card.
        win.bind("<Button-1>", self._drag_start, add="+")
        win.bind("<B1-Motion>", self._drag_move, add="+")
        if self._clockin_btn is not None:
            self._clockin_btn.focus_set()
        elif self._retry_btn is not None:
            self._retry_btn.focus_set()

    def _build_auto_clockin_controls(
        self,
        win: tk.Toplevel,
        inner: tk.Frame,
        *,
        align: str,
    ) -> None:
        """Build the project picker + Clock-in button for auto clock-out."""
        anchor = "e" if self._lang == "ar" else "w"
        self._select_project_label = tk.Label(
            inner,
            text=t("banner_select_project", self._lang),
            font=("Segoe UI", 9, "bold"),
            bg=BANNER_WARNING_BG,
            fg=BANNER_WARNING_FG,
            anchor=anchor,
            justify=align,
        )
        self._select_project_label.pack(fill="x", pady=(8, 2))

        selected_var = tk.StringVar()
        win._project_var = selected_var  # Keep Tcl variable alive on window
        self._project_combo = ttk.Combobox(
            inner,
            textvariable=selected_var,
            values=[],
            state="disabled",
        )
        self._project_combo.pack(fill="x", pady=(0, 8))

        btn_frame = tk.Frame(inner, bg=BANNER_WARNING_BG)
        btn_frame.pack(fill="x", pady=(2, 0))
        # Anchor for re-showing the picker row above the action button:
        # pack_forget() + pack() otherwise appends the widgets at the end of the
        # parent (below Reload), changing the card layout on every reload.
        self._picker_anchor = btn_frame

        # One action only: clock in on the project selected in the dropdown.
        # The dropdown is pre-selected to the previous project when it is
        # eligible, so "continue on the same project" and "clock in" were the
        # same call twice — a second button with the same effect read as a bug.
        self._clockin_btn = ttk.Button(
            btn_frame,
            text=t("banner_btn_clockin", self._lang),
            command=self._handle_clockin_selected,
            state="disabled",
        )
        self._clockin_btn.pack(fill="x")

        reload_lbl = tk.Label(
            inner,
            text=t("banner_reload_projects", self._lang),
            font=("Segoe UI", 9, "underline"),
            bg=BANNER_WARNING_BG,
            fg="#1565C0",
            cursor="hand2",
        )
        reload_lbl.pack(fill="x", pady=(6, 0))
        reload_lbl.bind("<Button-1>", lambda _e: self._request_project_options())

        self._request_project_options()

    def _request_project_options(self) -> None:
        if self._load_clock_in_options is None:
            return
        self.set_status(t("banner_loading_projects", self._lang))
        if self._clockin_btn is not None:
            self._clockin_btn.config(state="disabled")
        if self._project_combo is not None:
            self._project_combo.config(state="disabled")
        self._load_clock_in_options(self._on_project_options_loaded)

    def _set_picker_visible(self, visible: bool) -> None:
        """Show or hide the project-choice row (label + dropdown).

        Nothing to choose means no chooser: with exactly one remote option a
        dropdown offering that one project is noise, and with zero options the
        picker would be an empty box. The Reload link stays out either way so
        a failed load can be retried.
        """
        label = self._select_project_label
        combo = self._project_combo
        anchor = self._picker_anchor
        if label is not None:
            try:
                if visible:
                    if anchor is not None:
                        label.pack(fill="x", pady=(8, 2), before=anchor)
                    else:
                        label.pack(fill="x", pady=(8, 2))
                else:
                    label.pack_forget()
            except tk.TclError:
                return
        if combo is not None:
            try:
                if visible:
                    if anchor is not None:
                        combo.pack(fill="x", pady=(0, 8), before=anchor)
                    else:
                        combo.pack(fill="x", pady=(0, 8))
                else:
                    combo.pack_forget()
            except tk.TclError:
                return

    def _set_clockin_visible(self, visible: bool) -> None:
        """Show or hide the Clock In button (hidden when there is nothing to
        clock into at all)."""
        if self._clockin_btn is None:
            return
        try:
            if visible:
                self._clockin_btn.pack(fill="x")
            else:
                self._clockin_btn.pack_forget()
        except tk.TclError:
            return

    def _on_project_options_loaded(
        self,
        options: list[tuple[int, str]],
        error_message: str | None = None,
    ) -> None:
        if self._window is None:
            return
        self._project_options = list(options or [])
        if error_message:
            self.set_status(error_message, error=True)
            self._position_window()
            return

        if not self._project_options:
            if self._project_combo is not None:
                self._project_combo.config(values=[], state="disabled")
            # No remote project to clock back into: the choice row and the
            # Clock In button disappear entirely — only the explanation and
            # the Reload link remain on the card.
            self._set_picker_visible(False)
            self._set_clockin_visible(False)
            self.set_status(t("banner_no_eligible_projects", self._lang), error=True)
            self._position_window()
            return

        # One option is not a choice — the dropdown hides and Clock In acts on
        # that single project directly; two or more show the picker as usual.
        # With exactly one option the button label names the project so the
        # employee knows what they are clocking into.
        self._set_picker_visible(len(self._project_options) > 1)
        self._set_clockin_visible(True)
        if len(self._project_options) == 1 and self._clockin_btn is not None:
            _pid, solo_name = self._project_options[0]
            self._clockin_btn.config(
                text=f"{t('banner_btn_clockin', self._lang)} – {solo_name}"
            )

        # Bidi-wrapped display names; the clock-in resolves the choice by
        # index, so the invisible marks never leak into the callback payload.
        labels = [bidi_text(name, self._lang) for _pid, name in self._project_options]
        selected_idx = 0
        if self._previous_project_id is not None:
            for idx, (pid, _name) in enumerate(self._project_options):
                if str(pid) == self._previous_project_id:
                    selected_idx = idx
                    break

        if self._project_combo is not None:
            self._project_combo.config(values=labels, state="readonly")
            self._project_combo.current(selected_idx)
        if self._clockin_btn is not None:
            self._clockin_btn.config(state="normal")
        self.set_status("")
        self._position_window()

    def _handle_clockin_selected(self) -> None:
        if not self._project_options:
            return
        # With a single option the picker is hidden; resolve directly by index 0.
        if len(self._project_options) == 1:
            self._submit_clock_in(self._project_options[0][0])
            return
        if self._project_combo is None:
            return
        idx = self._project_combo.current()
        if idx < 0 or idx >= len(self._project_options):
            idx = 0
        pid = self._project_options[idx][0]
        self._submit_clock_in(pid)

    def _submit_clock_in(self, project_id: int) -> None:
        if self._clockin_busy or self._on_clock_in is None:
            return
        self._clockin_busy = True
        self.set_status(t("banner_clockin_in_progress", self._lang))
        if self._clockin_btn is not None:
            self._clockin_btn.config(state="disabled")
        if self._project_combo is not None:
            self._project_combo.config(state="disabled")

        def report_error(message: str) -> None:
            if self._window is None:
                return
            self._clockin_busy = False
            self.set_status(message or t("banner_clockin_failed", self._lang), error=True)
            self._restore_clockin_controls()

        def on_done() -> None:
            if self._window is None:
                return
            self._clockin_busy = False
            self._restore_clockin_controls()

        self._on_clock_in(project_id, report_error, on_done)

    def _restore_clockin_controls(self) -> None:
        has_options = bool(self._project_options)
        # Re-apply the same visibility rules the load set: a reload or a
        # failed submit must not bring back a dropdown there is no choice for.
        self._set_picker_visible(len(self._project_options) > 1)
        self._set_clockin_visible(has_options)
        if has_options and len(self._project_options) == 1 and self._clockin_btn is not None:
            _pid, solo_name = self._project_options[0]
            self._clockin_btn.config(
                text=f"{t('banner_btn_clockin', self._lang)} – {solo_name}"
            )
        elif has_options and self._clockin_btn is not None:
            self._clockin_btn.config(text=t("banner_btn_clockin", self._lang))
        if self._project_combo is not None:
            self._project_combo.config(state="readonly" if has_options else "disabled")
        if self._clockin_btn is not None:
            self._clockin_btn.config(state="normal" if has_options else "disabled")

    def _position_window(self) -> None:
        if self._window is None:
            return
        self._window.update_idletasks()
        screen_width = self._window.winfo_screenwidth()
        width = BANNER_WIDTH
        height = self._window.winfo_reqheight()
        x = max(0, (screen_width - width) // 2)
        self._window.geometry(f"{width}x{height}+{x}+40")

    # ── Dragging (the window is borderless) ──────────────────────────────────

    def _drag_start(self, event: object) -> None:
        """Remember where inside the window the pointer grabbed it."""
        win = self._window
        if win is None:
            return
        widget = getattr(event, "widget", None)
        # A press on a real button or combobox belongs to that widget, not to a drag.
        if widget is not None:
            try:
                if widget.winfo_class() in ("TButton", "Button", "TCombobox"):
                    self._drag_offset = None
                    return
            except tk.TclError:
                return
        try:
            self._drag_offset = (
                int(event.x_root) - win.winfo_x(),  # type: ignore[attr-defined]
                int(event.y_root) - win.winfo_y(),  # type: ignore[attr-defined]
            )
        except (tk.TclError, AttributeError):
            self._drag_offset = None

    def _drag_move(self, event: object) -> None:
        win = self._window
        if win is None or self._drag_offset is None:
            return
        try:
            x = int(event.x_root) - self._drag_offset[0]  # type: ignore[attr-defined]
            y = int(event.y_root) - self._drag_offset[1]  # type: ignore[attr-defined]
            # Never let a drag park the banner completely off the desktop.
            max_x = max(0, win.winfo_screenwidth() - win.winfo_width())
            max_y = max(0, win.winfo_screenheight() - win.winfo_height())
            x = min(max(0, x), max_x)
            y = min(max(0, y), max_y)
            win.geometry(f"+{x}+{y}")
        except tk.TclError:
            self._drag_offset = None

    def set_status(self, text: str, *, error: bool = False) -> None:
        if self._status_label is not None:
            self._status_label.config(
                text=bidi_text(text, self._lang) if text else "",
                fg="#C62828" if error else BANNER_WARNING_FG,
            )

    def show_retry_pending(self) -> None:
        if self._status_label is not None:
            self._status_label.config(text=bidi_text(t("banner_retry_checking", self._lang), self._lang))
        if self._retry_btn is not None:
            self._retry_btn.config(state="disabled")

    def show_retry_failed(self, reason: str = "no_clockin") -> None:
        msg = (
            t("banner_retry_no_clockin", self._lang)
            if reason == "no_clockin"
            else t("banner_retry_network_error", self._lang)
        )
        if self._status_label is not None:
            self._status_label.config(text=bidi_text(msg, self._lang), fg="#C62828")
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
            logger.debug("Ignored exception on a best-effort path", exc_info=True)
        if self._live_timer_id:
            try:
                win.after_cancel(self._live_timer_id)
            except Exception:
                logger.debug("Ignored exception on a best-effort path", exc_info=True)
            self._live_timer_id = None
        try:
            win.destroy()
        except Exception as exc:
            logger.debug("Could not destroy banner window: %s", exc)
        self._window = None
        self._start_utc = None
        self._drag_offset = None
        self._retry_btn = None
        self._clockin_btn = None
        self._project_combo = None
        self._select_project_label = None
        self._picker_anchor = None
        self._status_label = None

    # ── Remote Active mode ───────────────────────────────────────────────────

    def switch_to_remote_active(
        self,
        project_name: str | None,
        started_at_utc: str | None,
        lang: str,
        *,
        day_total_provider: Callable[[], int] | None = None,
        overtime: bool = False,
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
            text=t(
                "banner_remote_overtime_title" if overtime else "banner_remote_active_title",
                lang,
            ),
            font=("Segoe UI", 13, "bold"),
            bg=BANNER_SUCCESS_BG,
            fg=BANNER_SUCCESS_FG,
        ).pack(side=side, padx=(8, 0))

        if overtime:
            tk.Label(
                inner,
                text=bidi_text(t("banner_remote_overtime_message", lang), lang),
                font=("Segoe UI", 10),
                bg=BANNER_SUCCESS_BG,
                fg=BANNER_SUCCESS_FG,
                wraplength=BANNER_WIDTH - 40,
                justify=align,
            ).pack(fill="x", pady=(6, 2))

        started_at: datetime | None = None
        if started_at_utc:
            try:
                started_at = datetime.fromisoformat(started_at_utc.replace("Z", "+00:00"))
            except (TypeError, ValueError):
                started_at = None
            if started_at is not None and started_at.tzinfo is None:
                started_at = started_at.replace(tzinfo=timezone.utc)

        # The project line only appears when the name is known. "Project: None"
        # over a real session reads as a bug in the app, not as "no project".
        project_label = str(project_name or "").strip()
        if project_label:
            tk.Label(
                inner,
                text=bidi_text(
                    t(
                        "banner_remote_overtime_project" if overtime else "banner_remote_active_project",
                        lang,
                        project=project_label,
                    ),
                    lang,
                ),
                font=("Segoe UI", 10, "bold"),
                bg=BANNER_SUCCESS_BG,
                fg=BANNER_SUCCESS_FG,
                justify=align,
            ).pack(fill="x", pady=(6, 2))

        started_text = ""
        if started_at is not None:
            started_text = bidi_text(
                t(
                    "banner_remote_started_at",
                    lang,
                    time=fmt_clock(started_at.astimezone(), lang),
                ),
                lang,
            )

        self._status_label = tk.Label(
            inner,
            text=started_text,
            font=("Segoe UI", 9),
            bg=BANNER_SUCCESS_BG,
            fg=BANNER_SUCCESS_FG,
            justify=align,
        )
        self._status_label.pack(fill="x")

        # The clock runs on the day, not on this attendance. A session that
        # starts at 13:09 after a lunch clock-out must show the hours already
        # worked today — "Duration: 00:00:20" reads as if the morning was lost.
        # The provider is re-read on every tick, so the Server's total (fetched
        # on its own cycle) raises the number as soon as it arrives, and
        # ``base + elapsed`` keeps the seconds moving between those fetches.
        self._start_utc = started_at or datetime.now(timezone.utc)
        self._day_total_provider = day_total_provider
        self._day_base_seconds = 0
        self._day_base_at = datetime.now(timezone.utc)
        if day_total_provider is not None:
            try:
                self._day_base_seconds = max(0, int(day_total_provider() or 0))
            except Exception:
                self._day_base_seconds = 0
        self._tick_duration(inner, lang)
        ttk.Button(
            inner,
            text=t("banner_btn_hide", lang),
            command=self._handle_hide,
        ).pack(pady=(10, 0))
        self._position_window()

    def switch_to_remote_overtime_closed(
        self,
        project_name: str | None,
        lang: str,
    ) -> None:
        """Show the overtime result after the session was clocked out.

        No Retry / Opt-out buttons: on a day with no shift there is no ordinary
        clock-in to ask for, so the only action is Hide. This banner stays on
        top until the employee returns and dismisses it, which is how the
        result is seen on return to the machine.
        """
        if self._window is None:
            return
        for child in list(self._window.winfo_children()):
            child.destroy()
        self._live_timer_id = None
        self._start_utc = None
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
        tk.Label(header, text="✅", font=("Segoe UI Emoji", 18), bg=BANNER_SUCCESS_BG).pack(side=side)
        tk.Label(
            header,
            text=t("banner_remote_overtime_closed_title", lang),
            font=("Segoe UI", 13, "bold"),
            bg=BANNER_SUCCESS_BG,
            fg=BANNER_SUCCESS_FG,
        ).pack(side=side, padx=(8, 0))
        project_label = str(project_name or "").strip()
        if project_label:
            tk.Label(
                inner,
                text=bidi_text(t("banner_remote_overtime_project", lang, project=project_label), lang),
                font=("Segoe UI", 10, "bold"),
                bg=BANNER_SUCCESS_BG,
                fg=BANNER_SUCCESS_FG,
                justify=align,
            ).pack(fill="x", pady=(6, 2))
        tk.Label(
            inner,
            text=bidi_text(t("banner_remote_overtime_closed_message", lang, project=project_label), lang),
            font=("Segoe UI", 10),
            bg=BANNER_SUCCESS_BG,
            fg=BANNER_SUCCESS_FG,
            wraplength=BANNER_WIDTH - 40,
            justify=align,
        ).pack(fill="x", pady=(6, 2))
        self._status_label = None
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
            now = datetime.now(timezone.utc)
            session_elapsed = (
                int((now - self._start_utc).total_seconds()) if self._start_utc is not None else 0
            )
            shown = max(0, session_elapsed)
            key = "banner_duration"
            if self._day_total_provider is not None and self._day_base_at is not None:
                # The day's worked time so far. ``max`` of the live figure and
                # the interpolation keeps it truthful: the provider only
                # refreshes on the tracker's cycle, and the interpolation only
                # knows about this banner's lifetime. A day total that is still
                # unknown (the Server has not answered yet) leaves the session
                # counter in place rather than printing "Today: 00:00:00".
                try:
                    live = max(0, int(self._day_total_provider() or 0))
                except Exception:
                    live = 0
                grown = self._day_base_seconds + int((now - self._day_base_at).total_seconds())
                day_total = max(live, grown)
                if day_total > 0:
                    shown = day_total
                    key = "banner_today"
            hours, remainder = divmod(max(0, shown), 3600)
            minutes, seconds = divmod(remainder, 60)
            try:
                duration_label.config(
                    text=bidi_text(t(key, lang, duration=f"{hours:02d}:{minutes:02d}:{seconds:02d}"), lang)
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

    def _handle_dismiss(self, _event: object = None) -> None:
        """Hide the banner without declining to record (✕ / Escape)."""
        self.close()
        if self._on_dismiss is not None:
            threading.Thread(target=self._on_dismiss, daemon=True).start()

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
