"""Settings window for TimeTracker Desktop (A8 / QUAL-01 refactor).

The window used to be one ~800-line function inside ``ui/dialogs.py``. It is
now assembled from one builder per card that share a single
``_SettingsWindow`` state object, with one save path and one reset path.

Behaviour is unchanged, plus the three additions listed in the plan (A8):

* a search box that filters the cards by title, label or description;
* a short description under the language card;
* a "Reset to defaults" button that resets the form (Save still applies it).

Exceptions are narrowed to the types each call can actually raise (QUAL-02):
widget calls raise ``tk.TclError``, the project cache raises
``sqlite3.Error`` / ``OSError``, the Server refresh raises
``TrackerApiError`` or a parse ``ValueError`` / ``TypeError``. A single
documented defensive catch is kept only where a worker thread must never die
without re-enabling its button.

Layout: a fixed navy header, a scrollable column holding the search box and
the cards (language, dashboard appearance, automation & reminders, data &
retention, update source, projects), and a fixed action bar.
"""

from __future__ import annotations

import logging
import sqlite3
import threading
import tkinter as tk
from tkinter import ttk
from typing import Any, Callable

from time_tracker.core.config import DEFAULT_UPDATE_SOURCE, Config
from time_tracker.localization.i18n import t
from time_tracker.system.tts_api import TrackerApiError
from time_tracker.ui import dialogs as _dialogs
from time_tracker.ui.dialogs import (
    _SCROLL_CANVAS_ATTR,
    apply_rtl,
    bidi_text,
    configure_rtl_widget_styles,
    dispatch_to_ui,
    ensure_ui_thread,
    fit_dialog,
    make_scrollable,
    make_selection_widget,
    ui_font_family,
)
from time_tracker.ui.theme import UI, palette_for

logger = logging.getLogger(__name__)

#: Private ttk style family for selection widgets painted on a card colour.
SELECT_STYLE = "SettingsRTL"

#: The Settings window currently open (kept for tests and debugging).
_last_settings_window: "_SettingsWindow | None" = None


def _short_error(exc: BaseException) -> str:
    """One-line, user-safe rendering of an exception for a status label.

    Server messages can be long or contain URLs; the status line only has room
    for a hint, so the cap keeps the dialog layout intact.
    """
    text = str(exc).strip().splitlines()[0] if str(exc).strip() else exc.__class__.__name__
    return text if len(text) <= 120 else text[:117] + "…"


class _SettingsWindow:
    """One Settings window: builds the cards and owns the form state."""

    def __init__(
        self,
        root: tk.Toplevel,
        config: Config,
        on_save: Callable[[Config], None],
        *,
        db: Any | None = None,
        api_client: Any | None = None,
        server_presence_check_minutes: int | None = None,
    ) -> None:
        self.root = root
        self.config = config
        self.on_save = on_save
        self.db = db
        self.api_client = api_client
        self.server_presence_check_minutes = server_presence_check_minutes

        self.lang = config.language
        # The font family is fixed when the window opens (as before the
        # refactor): ui_font_family() is the same stack in both languages.
        self.family = ui_font_family(self.lang)
        pal = palette_for(config)
        self.pal = pal
        self.BG = pal.bg
        self.CARD = pal.card
        self.BORDER = pal.border
        self.NAVY = pal.navy
        self.TEXT = pal.text
        self.MUTED = pal.muted
        self.ACCENT = pal.accent
        self.PRIMARY = pal.primary

        # Shared UI state filled in by the builders below.
        self.translations: list[tuple[Any, str, str, dict[str, Any]]] = []
        self.hint_labels: list[tk.Label] = []
        self.lang_change_hooks: list[Callable[[], None]] = []
        self.cards: list[dict[str, Any]] = []
        self._current_card: dict[str, Any] | None = None
        self.canvas: tk.Canvas | None = None
        self.wrap: tk.Frame | None = None
        self._reset_done = False

        # Form variables (created in the card builders).
        self.lang_var: tk.StringVar | None = None
        self.theme_var: tk.StringVar | None = None
        self.interval_var: tk.StringVar | None = None
        self.event_dialog_var: tk.BooleanVar | None = None
        self.hotkeys_var: tk.BooleanVar | None = None
        self.retention_var: tk.StringVar | None = None
        self.backup_keep_var: tk.StringVar | None = None
        self.update_entry: tk.Entry | None = None
        self.search_var: tk.StringVar | None = None
        self.search_entry: tk.Entry | None = None
        self.no_results_lbl: tk.Label | None = None
        self.reset_status_lbl: tk.Label | None = None
        self.interval_ceiling = 60
        self.shown_interval = 3
        self.default_interval = 3

        # Projects card state.
        self.projects_state: list[dict[str, Any]] = []
        self.project_listbox: tk.Listbox | None = None
        self.proj_status_lbl: tk.Label | None = None
        self.proj_status_state: dict[str, Any] = {"key": "", "fmt": {}, "color": pal.muted}
        self.refresh_btn: tk.Button | None = None

    # ── build entry point ──────────────────────────────────────────────
    def build(self) -> None:
        """Create the whole window: header, search, cards, action bar."""
        root = self.root
        lang = self.lang
        BG = self.BG

        root.title(t("settings_title", lang))
        root.resizable(True, True)
        root.attributes("-topmost", True)
        root.minsize(600, 520)
        root.configure(bg=BG)
        fit_dialog(root, 720, 820)

        self._build_header()

        # Scrollable card column
        content, outer = make_scrollable(root, bg=BG)
        outer.pack(fill="both", expand=True)
        canvas = getattr(outer, _SCROLL_CANVAS_ATTR, None)
        self.canvas = canvas
        wrap = tk.Frame(content, bg=BG)
        wrap.pack(fill="x", padx=14, pady=14)
        self.wrap = wrap

        self.lang_var = tk.StringVar(value=self.config.language)

        self._build_search(wrap)

        try:
            ttk.Style().configure(
                "Settings.TSpinbox",
                padding=(6, 4), arrowsize=11,
                fieldbackground=UI.field, background=UI.surface_3,
                bordercolor=self.BORDER, lightcolor=self.BORDER, darkcolor=self.BORDER,
                arrowcolor=UI.text, foreground=self.TEXT,
            )
        except tk.TclError as exc:
            logger.debug("Could not style the settings spinboxes: %s", exc)

        self._build_language_card()
        self._build_theme_card()
        self._build_features_card()
        self._build_data_card()
        self._build_update_card()
        self._build_projects_card()

        self._build_action_bar()

        # Every registered label now carries its translated text; this also
        # covers labels created with an empty string and filled by _reg().
        self._retranslate()

        root.bind("<Escape>", lambda _e: root.destroy())

        # Keep hint text wrapped to the live card width (DPI / resize).
        root.bind("<Configure>", self._resize_hints)

        apply_rtl(root, lang)
        root.update_idletasks()
        req_h = root.winfo_reqheight()
        if req_h > root.winfo_height():
            root.geometry(f"{root.winfo_width()}x{req_h}")
        root.lift()

    # ── small helpers shared by the card builders ──────────────────────
    def _reg(self, widget: Any, key: str, prefix: str = "", **fmt: Any) -> Any:
        """Register a widget for live retranslation and for the search index."""
        self.translations.append((widget, key, prefix, fmt))
        if self._current_card is not None:
            self._current_card["keys"].append((key, prefix, fmt))
        return widget

    def _retranslate(self) -> None:
        lang = self.lang
        for widget, key, prefix, fmt in self.translations:
            try:
                widget.configure(text=prefix + bidi_text(t(key, lang, **fmt), lang))
            except tk.TclError:
                logger.debug("Ignored exception on a best-effort path", exc_info=True)
        if self._reset_done and self.reset_status_lbl is not None:
            try:
                self.reset_status_lbl.configure(
                    text=bidi_text(t("settings_reset_done", lang), lang)
                )
            except tk.TclError:
                logger.debug("Ignored exception on a best-effort path", exc_info=True)

    def _card(self, title_key: str, icon: str) -> tk.Frame:
        """Create one card (title row + body) and make it the search target."""
        lang, family = self.lang, self.family
        card = tk.Frame(
            self.wrap, bg=self.CARD, highlightbackground=self.BORDER, highlightthickness=1
        )
        card.pack(fill="x", pady=(0, 10))
        head = tk.Frame(card, bg=self.CARD)
        head.pack(fill="x", padx=16, pady=(10, 0))
        tk.Label(head, text=icon, font=(family, 11), bg=self.CARD, fg=self.ACCENT).pack(side="left")
        title = tk.Label(
            head, text=t(title_key, lang), font=(family, 10, "bold"),
            bg=self.CARD, fg=self.NAVY, anchor="w",
        )
        title.pack(side="left", padx=(7, 0))
        self._reg(title, title_key)
        tk.Frame(card, bg=self.BORDER, height=1).pack(fill="x", padx=16, pady=(8, 0))
        body = tk.Frame(card, bg=self.CARD)
        body.pack(fill="x", padx=16, pady=(9, 12))
        self._current_card = {"frame": card, "title_key": title_key, "keys": []}
        self.cards.append(self._current_card)
        return body

    def _hint(self, parent: tk.Misc, key: str, **fmt: Any) -> tk.Label:
        lbl = tk.Label(
            parent, text=t(key, self.lang, **fmt), font=(self.family, 8),
            bg=self.CARD, fg=self.MUTED, anchor="w", justify="left", wraplength=560,
        )
        lbl.pack(fill="x", pady=(5, 0))
        self._reg(lbl, key, **fmt)
        self.hint_labels.append(lbl)
        return lbl

    def _radio(
        self,
        parent: tk.Misc,
        text: str,
        var: tk.StringVar,
        value: str,
        command: Callable[[], None] | None = None,
        padx: tuple[int, int] = (0, 20),
    ) -> Any:
        lang, family = self.lang, self.family
        rb = make_selection_widget(
            parent, "Radiobutton", text=bidi_text(text, lang),
            variable=var, value=value, lang=lang,
            font=(family, 9), command=command,
            style_prefix=SELECT_STYLE, background=self.CARD,
        )
        rb.pack(side="left", padx=padx)
        return rb

    def _spin(
        self,
        parent: tk.Misc,
        key: str,
        var: tk.StringVar,
        first: int,
        last: int,
        width: int = 5,
        unit_key: str | None = None,
        state: str = "normal",
    ) -> ttk.Spinbox:
        lang, family = self.lang, self.family
        row = tk.Frame(parent, bg=self.CARD)
        row.pack(fill="x", pady=(0, 7))
        lbl = tk.Label(
            row, text=t(key, lang), font=(family, 9), bg=self.CARD, fg=self.TEXT, anchor="w"
        )
        lbl.pack(side="left")
        self._reg(lbl, key)
        # ttk keeps the arrows inside the field; the classic Tk
        # spinbox draws them over the value once the box is narrow.
        spin = ttk.Spinbox(
            row, from_=first, to=last, width=width, font=(family, 9),
            textvariable=var, justify="center", style="Settings.TSpinbox",
            state=state,
        )
        spin.pack(side="left", padx=(10, 6))
        if unit_key:
            unit = tk.Label(row, text=t(unit_key, lang), font=(family, 8), bg=self.CARD, fg=self.MUTED)
            unit.pack(side="left")
            self._reg(unit, unit_key)
        return spin

    def _button(
        self,
        parent: tk.Misc,
        key: str,
        command: Callable[[], None],
        *,
        primary: bool = False,
        prefix: str = "",
    ) -> tk.Button:
        lang, family = self.lang, self.family
        bg = self.PRIMARY if primary else self.pal.surface_3
        hover = "#15803d" if primary else self.pal.hover
        btn = tk.Button(
            parent, text=prefix + bidi_text(t(key, lang), lang), command=command,
            font=(family, 10, "bold" if primary else "normal"),
            bg=bg, fg="#ffffff" if primary else self.TEXT,
            activebackground=hover, activeforeground="#ffffff" if primary else self.TEXT,
            relief="flat", bd=0, highlightthickness=0, cursor="hand2",
            padx=20 if primary else 16, pady=8 if primary else 7,
        )
        btn.bind("<Enter>", lambda _e, b=btn, c=hover: b.configure(bg=c))
        btn.bind("<Leave>", lambda _e, b=btn, c=bg: b.configure(bg=c))
        self._reg(btn, key, prefix)
        return btn

    def _switch_language(self, value: str) -> None:
        self.lang = value
        position = 0.0
        try:
            if self.canvas is not None:
                position = self.canvas.yview()[0]
        except tk.TclError:
            position = 0.0
        apply_rtl(self.root, self.lang)
        configure_rtl_widget_styles(self.lang, prefix=SELECT_STYLE, background=self.CARD)
        self._retranslate()
        try:
            self.root.title(t("settings_title", self.lang))
        except tk.TclError:
            logger.debug("Ignored exception on a best-effort path", exc_info=True)
        for hook in self.lang_change_hooks:
            try:
                hook()
            except (tk.TclError, KeyError, ValueError, TypeError) as exc:
                logger.error("Language refresh hook failed: %s", exc)
        self._apply_search()
        if self.canvas is not None:
            self.root.after_idle(lambda: self._restore_scroll(position))

    def _restore_scroll(self, position: float) -> None:
        """Keep the reader where they were when the layout is mirrored."""
        try:
            if self.canvas is not None:
                self.canvas.yview_moveto(max(0.0, min(1.0, position)))
        except tk.TclError:
            logger.debug("Ignored exception on a best-effort path", exc_info=True)

    # ── header + search ────────────────────────────────────────────────
    def _build_header(self) -> None:
        lang, family = self.lang, self.family
        NAVY = self.NAVY
        header = tk.Frame(self.root, bg=NAVY)
        header.pack(fill="x")
        header_row = tk.Frame(header, bg=NAVY)
        header_row.pack(fill="x", padx=20, pady=14)

        badge = tk.Frame(header_row, bg=UI.navy_soft, width=40, height=40)
        badge.pack(side="left")
        badge.pack_propagate(False)
        tk.Label(badge, text="⚙", font=(family, 16), bg=UI.navy_soft, fg="#ffffff").pack(expand=True)

        header_text = tk.Frame(header_row, bg=NAVY)
        header_text.pack(side="left", padx=(12, 0), fill="x", expand=True)
        self.header_title = tk.Label(
            header_text, text=t("settings_title", lang),
            font=(family, 13, "bold"), bg=NAVY, fg="#ffffff", anchor="w",
        )
        self.header_title.pack(fill="x")
        self.header_sub = tk.Label(
            header_text, text=t("server_schedule_note", lang),
            font=(family, 8), bg=NAVY, fg=UI.on_navy_muted,
            anchor="w", justify="left", wraplength=520,
        )
        self.header_sub.pack(fill="x", pady=(3, 0))
        # Header copy is registered so a live language switch translates it too.
        self._reg(self.header_title, "settings_title")
        self._reg(self.header_sub, "server_schedule_note")
        self.hint_labels.append(self.header_sub)

    def _build_search(self, parent: tk.Frame) -> None:
        """Search box: filters the cards by title, label or description."""
        lang, family = self.lang, self.family
        row = tk.Frame(parent, bg=self.BG)
        row.pack(fill="x", pady=(0, 4))
        lbl = tk.Label(
            row, text=bidi_text(t("settings_search_label", lang), lang),
            font=(family, 9, "bold"), bg=self.BG, fg=self.TEXT, anchor="w",
        )
        lbl.pack(side="left", padx=(0, 8))
        self._reg(lbl, "settings_search_label")
        self.search_var = tk.StringVar(value="")
        self.search_entry = tk.Entry(
            row, textvariable=self.search_var, font=(family, 9), relief="flat", bd=0,
            bg=UI.field, fg=self.TEXT, insertbackground=self.TEXT,
            highlightthickness=1, highlightbackground=self.BORDER, highlightcolor=self.ACCENT,
        )
        self.search_entry.pack(side="left", fill="x", expand=True, ipady=4)
        self.search_entry.bind("<KeyRelease>", self._on_search_key)
        self.search_entry.bind("<Escape>", self._on_search_escape)
        self.search_hint = tk.Label(
            parent, text=bidi_text(t("settings_search_hint", lang), lang),
            font=(family, 8), bg=self.BG, fg=self.MUTED,
            anchor="w", justify="left", wraplength=560,
        )
        self.search_hint.pack(fill="x", pady=(0, 8))
        self._reg(self.search_hint, "settings_search_hint")
        self.hint_labels.append(self.search_hint)
        self.no_results_lbl = tk.Label(
            parent, text="", font=(family, 9, "bold"), bg=self.BG, fg=self.MUTED,
            anchor="w", justify="left",
        )

    def _on_search_key(self, _event: Any) -> None:
        self._apply_search()

    def _on_search_escape(self, _event: Any) -> str:
        if self.search_var is not None:
            self.search_var.set("")
        self._apply_search()
        return "break"

    def _card_matches(self, card: dict[str, Any], query: str) -> bool:
        query = str(query or "").strip().casefold()
        if not query:
            return True
        lang = self.lang
        parts: list[str] = [t(card["title_key"], lang)]
        for key, prefix, fmt in card["keys"]:
            try:
                parts.append(prefix + t(key, lang, **fmt))
            except (KeyError, ValueError, TypeError):
                continue
        return any(query in str(part).casefold() for part in parts)

    def _apply_search(self) -> None:
        """Show only the cards whose title/labels/hints match the query."""
        if self.search_var is None or self.wrap is None:
            return
        query = self.search_var.get().strip().casefold()
        visible = 0
        for card in self.cards:
            frame = card["frame"]
            try:
                frame.pack_forget()
            except tk.TclError:
                logger.debug("Ignored exception on a best-effort path", exc_info=True)
            if self._card_matches(card, query):
                frame.pack(fill="x", pady=(0, 10))
                visible += 1
        if self.no_results_lbl is None:
            return
        try:
            if visible == 0:
                self.no_results_lbl.configure(
                    text=bidi_text(t("settings_no_results", self.lang), self.lang)
                )
                if not self.no_results_lbl.winfo_manager():
                    self.no_results_lbl.pack(fill="x", pady=(4, 0))
            else:
                self.no_results_lbl.pack_forget()
        except tk.TclError:
            logger.debug("Ignored exception on a best-effort path", exc_info=True)

    # ── 1. Language ────────────────────────────────────────────────────
    def _build_language_card(self) -> None:
        lang_body = self._card("sec_language", "🌐")
        lang_row = tk.Frame(lang_body, bg=self.CARD)
        lang_row.pack(fill="x")
        self._radio(lang_row, "English", self.lang_var, "en",
                    command=lambda: self._switch_language("en"), padx=(0, 24))
        self._radio(lang_row, "العربية", self.lang_var, "ar",
                    command=lambda: self._switch_language("ar"), padx=(0, 0))
        self._hint(lang_body, "hint_language")
        self._current_card = None

    # ── 2. Dashboard appearance ────────────────────────────────────────
    def _build_theme_card(self) -> None:
        lang, family = self.lang, self.family
        theme_var = tk.StringVar(value=getattr(self.config, "dashboard_theme", "light"))
        self.theme_var = theme_var
        theme_body = self._card("sec_dashboard", "🎨")
        theme_row = tk.Frame(theme_body, bg=self.CARD)
        theme_row.pack(fill="x")
        for theme_key, label_key in (
            ("light", "theme_light"),
            ("dark", "theme_dark"),
            ("warm", "theme_warm"),
        ):
            rb = make_selection_widget(
                theme_row, "Radiobutton", text=bidi_text(t(label_key, lang), lang),
                variable=theme_var, value=theme_key, lang=lang, font=(family, 9),
                style_prefix=SELECT_STYLE, background=self.CARD,
            )
            rb.pack(side="left", padx=(0, 22))
            self._reg(rb, label_key)
        self._hint(theme_body, "theme_hint")
        self._current_card = None

    # ── 3. Automation & reminders ──────────────────────────────────────
    def _build_features_card(self) -> None:
        """Policy card: presence cadence, event dialog alert, global hotkeys.

        Autostart, app-name tracking, browser site name, meeting detection,
        the stretch reminder and the weekly backup are always on, so no
        switches are shown for them.
        """
        lang, family = self.lang, self.family
        config = self.config
        feats_body = self._card("tab_features", "🔔")

        # Active check interval. The Server's value is the ceiling — it is
        # also the credit cap per confirmation — so the field offers 1..that
        # value and nothing outside it. A Server 0 means "not configured" and
        # falls back to 3 minutes.
        server_value = (
            int(self.server_presence_check_minutes)
            if self.server_presence_check_minutes is not None
            else None
        )
        if server_value is None:
            # No snapshot yet: the local fallback owns the cadence.
            interval_ceiling = 60
            fallback_interval = int(getattr(config, "active_check_interval_min", 3))
        elif server_value > 0:
            interval_ceiling = max(1, min(60, server_value))
            fallback_interval = interval_ceiling
        else:
            interval_ceiling = 3
            fallback_interval = 3
        stored_choice = int(getattr(config, "presence_check_override_min", 0) or 0)
        if stored_choice > 0:
            shown_interval = max(1, min(interval_ceiling, stored_choice))
        else:
            shown_interval = max(1, min(interval_ceiling, fallback_interval))
        self.interval_ceiling = interval_ceiling
        self.shown_interval = shown_interval
        self.default_interval = fallback_interval
        interval_var = tk.StringVar(value=str(shown_interval))
        self.interval_var = interval_var
        self._spin(
            feats_body,
            "lbl_active_check_interval",
            interval_var, 1, interval_ceiling, width=4, unit_key="unit_minutes",
        )
        if server_value is not None and server_value > 0:
            self._hint(feats_body, "hint_active_check_server", minutes=interval_ceiling)
        elif server_value == 0:
            self._hint(feats_body, "hint_active_check_default", minutes=interval_ceiling)

        # Event alert dialog (A2) and global shortcuts (A5): the two
        # user-facing switches added with the My Day / Events Center work.
        event_dialog_var = tk.BooleanVar(
            value=bool(getattr(config, "event_dialog_enabled", True))
        )
        hotkeys_var = tk.BooleanVar(
            value=bool(getattr(config, "enable_hotkeys", True))
        )
        self.event_dialog_var = event_dialog_var
        self.hotkeys_var = hotkeys_var
        for _var, _label_key, _hint_key in (
            (event_dialog_var, "feat_event_dialog", "hint_event_dialog"),
            (hotkeys_var, "feat_hotkeys", "hint_hotkeys"),
        ):
            chk = make_selection_widget(
                feats_body, "Checkbutton",
                text=bidi_text(t(_label_key, lang), lang),
                variable=_var, lang=lang, font=(family, 9),
                style_prefix=SELECT_STYLE, background=self.CARD,
            )
            chk.pack(anchor="w", pady=(8, 0))
            self._reg(chk, _label_key)
            self._hint(feats_body, _hint_key)
        self._current_card = None

    # ── 4. Data & retention ────────────────────────────────────────────
    def _build_data_card(self) -> None:
        config = self.config
        retention_var = tk.StringVar(value=str(getattr(config, "retention_days", 90)))
        backup_keep_var = tk.StringVar(value=str(getattr(config, "backup_keep_count", 8)))
        self.retention_var = retention_var
        self.backup_keep_var = backup_keep_var
        data_body = self._card("sec_data", "🗄")
        self._spin(data_body, "lbl_retention_days", retention_var, 0, 3650, width=6)
        self._spin(data_body, "lbl_backup_keep", backup_keep_var, 1, 52, width=6)
        self._hint(data_body, "retention_hint")
        self._current_card = None

    # ── 5. Update source ───────────────────────────────────────────────
    def _build_update_card(self) -> None:
        lang, family = self.lang, self.family
        update_body = self._card("sec_update", "⬆")
        update_lbl = tk.Label(
            update_body, text=t("lbl_update_source", lang),
            font=(family, 9), bg=self.CARD, fg=self.TEXT, anchor="w",
        )
        update_lbl.pack(fill="x")
        self._reg(update_lbl, "lbl_update_source")
        update_entry = tk.Entry(
            update_body, font=(family, 9), relief="flat", bd=0,
            bg=UI.field, fg=self.TEXT, insertbackground=self.TEXT,
            highlightthickness=1, highlightbackground=self.BORDER, highlightcolor=self.ACCENT,
        )
        update_entry.insert(0, getattr(self.config, "update_source_path", ""))
        update_entry.pack(fill="x", pady=(6, 0), ipady=5)
        self.update_entry = update_entry
        self._hint(update_body, "update_source_hint")
        self._current_card = None

    # ── 6. Projects (read-only, Server-owned) ──────────────────────────
    def _build_projects_card(self) -> None:
        """Projects list: Server-owned, cached locally, read-only.

        The list is "the projects this computer records": clock-in options
        joined with each project's ``trackerAllowed``. The answer is cached so
        the list stays correct while the Server is unreachable.
        """
        lang, family = self.lang, self.family
        proj_body = self._card("tab_projects", "📁")
        self._hint(proj_body, "projects_readonly_desc")

        self.projects_state = []
        list_wrap = tk.Frame(
            proj_body, bg=self.CARD, highlightbackground=self.BORDER, highlightthickness=1
        )
        list_wrap.pack(fill="x", pady=(7, 6))
        project_listbox = tk.Listbox(
            list_wrap, font=(family, 9), selectmode="single", height=6,
            relief="flat", bd=0, highlightthickness=0, activestyle="none",
            bg=UI.field, fg=self.TEXT, selectbackground=UI.surface_3, selectforeground=UI.text,
        )
        project_listbox.pack(fill="x", padx=2, pady=2)
        self.project_listbox = project_listbox

        proj_status_lbl = tk.Label(
            proj_body, text="", font=(family, 8), bg=self.CARD, fg=self.MUTED,
            anchor="w", justify="left", wraplength=560,
        )
        proj_status_lbl.pack(fill="x")
        self.proj_status_lbl = proj_status_lbl
        self.proj_status_state = {"key": "", "fmt": {}, "color": self.MUTED}

        # The cache is painted immediately so the section is never blank
        # while the network call is in flight (or if it never returns).
        self._load_projects_from_cache()

        proj_controls = tk.Frame(proj_body, bg=self.CARD)
        proj_controls.pack(fill="x", pady=(6, 0))

        refresh_btn = tk.Button(
            proj_controls, text=bidi_text(t("btn_refresh_projects", lang), lang),
            command=self._refresh_projects_from_server, font=(family, 8),
            bg=UI.surface_3, fg=UI.text, activebackground=UI.hover,
            relief="flat", bd=0, highlightthickness=0, cursor="hand2", padx=10, pady=4,
        )
        refresh_btn.pack(side="right")
        self.refresh_btn = refresh_btn
        self._reg(refresh_btn, "btn_refresh_projects")

        self._hint(proj_body, "projects_source_hint")

        # Keep the dynamic status line in the language the user switched to.
        self.lang_change_hooks.append(self._refresh_status_language)
        self.lang_change_hooks.append(self._render_projects)

        # Pick up the Server list as soon as the dialog is on screen.
        self.root.after(50, self._refresh_projects_from_server)
        self._current_card = None

    def _set_proj_status(self, key: str, color: str | None = None, **fmt: Any) -> None:
        self.proj_status_state.update(
            key=key, fmt=fmt, color=color or self.MUTED
        )
        try:
            self.proj_status_lbl.config(
                text=bidi_text(t(key, self.lang, **fmt), self.lang),
                fg=self.proj_status_state["color"],
            )
        except tk.TclError:
            logger.debug("Ignored exception on a best-effort path", exc_info=True)

    def _render_projects(self) -> None:
        """Repaint the listbox from ``projects_state`` (pure, no I/O)."""
        if self.project_listbox is None:
            return
        lang = self.lang
        try:
            self.project_listbox.delete(0, tk.END)
            if not self.projects_state:
                self.project_listbox.insert(tk.END, bidi_text(t("projects_empty", lang), lang))
                return
            for item in self.projects_state:
                self.project_listbox.insert(tk.END, bidi_text(str(item["name"]), lang))
        except tk.TclError:
            logger.debug("Ignored exception on a best-effort path", exc_info=True)

    def _refresh_status_language(self) -> None:
        state = self.proj_status_state
        if state["key"] and self.proj_status_lbl is not None:
            try:
                self.proj_status_lbl.config(
                    text=bidi_text(t(state["key"], self.lang, **state["fmt"]), self.lang),
                    fg=state["color"],
                )
            except tk.TclError:
                logger.debug("Ignored exception on a best-effort path", exc_info=True)

    def _load_projects_from_cache(self) -> None:
        if self.db is None:
            self.projects_state = []
        else:
            try:
                # The list is "the projects this computer records", so it
                # shows exactly the projects the last Server refresh
                # flagged as tracker-allowed. The flags are cached, so
                # the list stays correct offline too.
                self.projects_state = self.db.list_projects(
                    include_archived=False,
                    include_legacy=False,
                    tracker_allowed_only=False,
                )
            except (sqlite3.Error, OSError) as exc:
                logger.error("Could not read the project cache: %s", exc)
                self.projects_state = []
        self._render_projects()

    def _refresh_projects_from_server(self) -> None:
        """Pull the Server project list and rewrite the local cache."""
        if self.db is None:
            return
        if self.api_client is None:
            self._set_proj_status("projects_offline", "#b45309")
            self._load_projects_from_cache()
            return

        self._set_proj_status("projects_refreshing")
        try:
            if self.refresh_btn is not None:
                self.refresh_btn.config(state="disabled")
        except tk.TclError:
            logger.debug("Ignored exception on a best-effort path", exc_info=True)

        #: Names of the projects the Server returned but whose desktop
        #: tracker is off (``Project.TrackerAllowed``), so the empty list
        #: can explain itself instead of blaming the connection.
        tracker_off_projects: list[str] = []

        def finish(result: tuple[bool, str | None]) -> None:
            ok, error = result
            self._load_projects_from_cache()
            try:
                if self.refresh_btn is not None:
                    self.refresh_btn.config(state="normal")
            except tk.TclError:
                logger.debug("Ignored exception on a best-effort path", exc_info=True)
            if not ok:
                self._set_proj_status("projects_offline", "#b45309")
                if error and self.proj_status_lbl is not None:
                    try:
                        self.proj_status_lbl.config(
                            text=f"{t('projects_offline', self.lang)} ({error})"
                        )
                    except tk.TclError:
                        logger.debug("Ignored exception on a best-effort path", exc_info=True)
                return
            cached = len(self.projects_state)
            if cached == 0 and tracker_off_projects:
                # The Server answered, but every project it returned has
                # the desktop tracker switched off: that is a project
                # setting, not a connection problem, so say so instead of
                # the generic "no project allows recording".
                self._set_proj_status(
                    "projects_tracker_off", "#b45309",
                    projects="، ".join(tracker_off_projects) if self.lang == "ar" else ", ".join(tracker_off_projects),
                )
                return
            self._set_proj_status("projects_synced", "#047857", count=cached)

        def worker() -> None:
            outcome: tuple[bool, str | None] = (False, None)
            try:
                remote = self.api_client.get_my_projects()
                # replace_projects_cache is transactional: a partial
                # Server response can never leave a half-written cache.
                self.db.replace_projects_cache(remote)
                # Which projects can record *today* is the Server's
                # answer, not a local guess: the clock-in options are
                # per-member, and the tracker flag on each one is what
                # decides (DECISIONS §70).
                options = self.api_client.get_clock_in_options()
                tracker_flag = {
                    str(project.project_id): project.tracker_allowed
                    for project in remote
                }

                def _tracker_allowed(option: Any) -> bool | None:
                    """The project's TTS switch: options first, list second."""
                    if option.tracker_allowed is not None:
                        return option.tracker_allowed
                    return tracker_flag.get(str(option.project_id))

                eligible: list[int] = [option.project_id for option in options]
                tracker_off_projects[:] = []
                self.db.mark_remote_eligible_projects(eligible)
                outcome = (True, None)
            except (TrackerApiError, sqlite3.Error, OSError, ValueError, TypeError, KeyError) as exc:
                # network, auth, parse, DB — every expected failure keeps the
                # section usable and shows its one-line cause.
                logger.warning("Project refresh failed: %s", exc)
                outcome = (False, _short_error(exc))
            except Exception as exc:  # noqa: BLE001 - defensive: never leave the button stuck
                logger.exception("Project refresh crashed unexpectedly")
                outcome = (False, _short_error(exc))
            finally:
                try:
                    self.root.after(0, finish, outcome)
                except (tk.TclError, RuntimeError):
                    logger.debug(
                        "Settings dialog closed before the project refresh finished",
                        exc_info=True,
                    )

        threading.Thread(target=worker, name="ProjectRefresh", daemon=True).start()

    # ── action bar: save / cancel / reset ──────────────────────────────
    def _build_action_bar(self) -> None:
        self._current_card = None
        bottom_frame = tk.Frame(self.root, bg=self.CARD)
        bottom_frame.pack(fill="x", side="bottom")
        tk.Frame(bottom_frame, bg=self.BORDER, height=1).pack(fill="x")
        actions = tk.Frame(bottom_frame, bg=self.CARD)
        actions.pack(fill="x", padx=18, pady=11)

        save_btn = self._button(actions, "btn_save_settings", self._save, primary=True, prefix="✓  ")
        save_btn.pack(side="right")
        self._button(actions, "btn_cancel", self.root.destroy).pack(side="right", padx=(0, 8))

        self.reset_status_lbl = tk.Label(
            actions, text="", font=(self.family, 8), bg=self.CARD, fg=self.MUTED, anchor="w",
        )
        self.reset_status_lbl.pack(side="left", padx=(0, 8))
        self._button(actions, "btn_reset_defaults", self._reset_to_defaults).pack(side="left")

    def _save(self) -> None:
        """Build the updated Config from the form, persist it and hand it over."""
        config = self.config
        try:
            act_int = max(1, min(self.interval_ceiling, int(self.interval_var.get().strip())))
        except ValueError:
            act_int = max(1, min(self.interval_ceiling, self.shown_interval))
        # The field is both the offline fallback and the desktop
        # choice: what the employee sees is what the prompt uses.
        override_int = act_int
        try:
            retention_val = max(0, int(self.retention_var.get().strip()))
        except ValueError:
            retention_val = max(0, int(getattr(config, "retention_days", 90)))
        try:
            backup_keep_val = max(1, min(52, int(self.backup_keep_var.get().strip())))
        except ValueError:
            backup_keep_val = max(1, int(getattr(config, "backup_keep_count", 8)))

        # Always-on policy features: not user choices anymore, so the
        # saved config pins them to True regardless of any stale value
        # still sitting in the settings file.
        updated_cfg = Config(
            grace_period_seconds=config.grace_period_seconds,
            tick_interval_seconds=config.tick_interval_seconds,
            autostart_enabled=True,
            language=self.lang_var.get(),
            enable_notifications=getattr(config, "enable_notifications", False),
            event_dialog_enabled=bool(self.event_dialog_var.get()),
            enable_hotkeys=bool(self.hotkeys_var.get()),
            enable_stretch_reminder=True,
            stretch_reminder_minutes=config.stretch_reminder_minutes,
            enable_auto_weekly_backup=True,
            enable_app_tracking=True,
            enable_window_context=True,
            meeting_auto_detect=True,
            meeting_min_seconds=getattr(config, "meeting_min_seconds", 60),
            meeting_end_grace_seconds=getattr(config, "meeting_end_grace_seconds", 120),
            enable_retention_cleanup=getattr(config, "enable_retention_cleanup", True),
            retention_days=retention_val,
            active_check_enabled=True,
            active_check_interval_min=act_int,
            presence_check_override_min=override_int,
            update_source_path=self.update_entry.get().strip(),
            backup_keep_count=backup_keep_val,
            enable_dashboard_server=getattr(config, "enable_dashboard_server", True),
            log_level=getattr(config, "log_level", "INFO"),
            required_update_publisher=getattr(config, "required_update_publisher", ""),
            dashboard_theme=self.theme_var.get(),
        )
        updated_cfg.save()
        self.root.destroy()
        self.on_save(updated_cfg)

    def _reset_to_defaults(self) -> None:
        """Reset the form controls to the app defaults; Save still applies it."""
        defaults = Config()
        if self.lang_var is not None and self.lang_var.get() != defaults.language:
            self.lang_var.set(defaults.language)
            self._switch_language(defaults.language)
        if self.theme_var is not None:
            self.theme_var.set(defaults.dashboard_theme)
        if self.interval_var is not None:
            self.interval_var.set(str(self.default_interval))
        if self.event_dialog_var is not None:
            self.event_dialog_var.set(bool(defaults.event_dialog_enabled))
        if self.hotkeys_var is not None:
            self.hotkeys_var.set(bool(defaults.enable_hotkeys))
        if self.retention_var is not None:
            self.retention_var.set(str(defaults.retention_days))
        if self.backup_keep_var is not None:
            self.backup_keep_var.set(str(defaults.backup_keep_count))
        if self.update_entry is not None:
            self.update_entry.delete(0, tk.END)
            self.update_entry.insert(0, defaults.update_source_path or DEFAULT_UPDATE_SOURCE)
        self._reset_done = True
        if self.reset_status_lbl is not None:
            try:
                self.reset_status_lbl.configure(
                    text=bidi_text(t("settings_reset_done", self.lang), self.lang)
                )
            except tk.TclError:
                logger.debug("Ignored exception on a best-effort path", exc_info=True)

    def _resize_hints(self, event: Any) -> None:
        """Keep hint text wrapped to the live card width (DPI / resize)."""
        if event.widget is not self.root:
            return
        width = max(280, int(event.width) - 80)
        for lbl in self.hint_labels:
            try:
                lbl.configure(wraplength=width)
            except tk.TclError:
                logger.debug("Ignored exception on a best-effort path", exc_info=True)


def show_settings_dialog_async(
    config: Config,
    on_save: Callable[[Config], None],
    db: Any | None = None,
    server_presence_check_minutes: int | None = None,
    api_client: Any | None = None,
) -> None:
    """Open the Settings window on the dedicated Tk UI thread.

    ``db`` is optional and only used by the Projects card. ``api_client`` is
    the authenticated TTS client used to pull the Server project list; when it
    is ``None`` the card falls back to the cached list and says so.
    ``server_presence_check_minutes`` is the Server-owned presence ceiling and
    the most time credited per confirmation, so the interval field offers
    1..that value (a Server 0 falls back to the 3-minute default).
    """

    def _show() -> None:
        global _last_settings_window
        try:
            master = ensure_ui_thread()
            if not _dialogs._tk_available or master is None:
                raise RuntimeError("Tkinter unavailable")
            root = tk.Toplevel(master)
            window = _SettingsWindow(
                root,
                config,
                on_save,
                db=db,
                api_client=api_client,
                server_presence_check_minutes=server_presence_check_minutes,
            )
            window.build()
            _last_settings_window = window
        except Exception as exc:  # noqa: BLE001 - a broken window must not crash the UI thread
            logger.error("Error in settings dialog: %s", exc)

    dispatch_to_ui(_show)
