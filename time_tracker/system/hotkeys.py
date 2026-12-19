"""Global keyboard shortcuts for TimeTracker Desktop (Win32 ``RegisterHotKey``).

The tray is the only surface the app normally shows, so pausing the tracker or
opening the dashboard always meant right-click -> navigate.  This module
registers a few system-wide shortcuts that work while the app sits in the
background:

======================  ==========================
``Ctrl+Alt+P``          Pause / resume tracking
``Ctrl+Alt+D``          Open the dashboard
``Ctrl+Alt+S``          Open "My Day" (today + events)
======================  ==========================

Design notes
------------
* ``RegisterHotKey`` is bound to the *calling thread's* message queue when no
  window handle is given, so registration and the ``GetMessage`` loop run on
  one dedicated daemon thread.
* A shortcut already claimed by another program fails to register with
  ``ERROR_HOTKEY_ALREADY_REGISTERED``; the remaining shortcuts still work and
  the failure is logged once.
* The Win32 calls sit behind a tiny backend object so the thread logic can be
  tested without touching the real keyboard or a message queue.
"""

from __future__ import annotations

import ctypes
import logging
import sys
import threading
from dataclasses import dataclass
from typing import Any, Callable

logger = logging.getLogger(__name__)

#: Win32 modifier flags.
MOD_ALT = 0x0001
MOD_CONTROL = 0x0002
MOD_SHIFT = 0x0004
MOD_WIN = 0x0008
MOD_NOREPEAT = 0x4000

WM_HOTKEY = 0x0312
WM_QUIT = 0x0012


@dataclass(frozen=True)
class HotkeySpec:
    """One registered shortcut: id, action name, modifiers + virtual key."""

    id: int
    action: str
    modifiers: int
    vk: int
    label: str


#: Default shortcuts. IDs are stable so re-registration never collides.
DEFAULT_HOTKEYS: tuple[HotkeySpec, ...] = (
    HotkeySpec(1, "pause", MOD_CONTROL | MOD_ALT | MOD_NOREPEAT, ord("P"), "Ctrl+Alt+P"),
    HotkeySpec(2, "dashboard", MOD_CONTROL | MOD_ALT | MOD_NOREPEAT, ord("D"), "Ctrl+Alt+D"),
    HotkeySpec(3, "status", MOD_CONTROL | MOD_ALT | MOD_NOREPEAT, ord("S"), "Ctrl+Alt+S"),
)


if sys.platform == "win32":  # pragma: no cover - exercised on Windows only
    from ctypes import wintypes

    class _MSG(ctypes.Structure):
        _fields_ = [
            ("hwnd", wintypes.HWND),
            ("message", wintypes.UINT),
            ("wParam", wintypes.WPARAM),
            ("lParam", wintypes.LPARAM),
            ("time", wintypes.DWORD),
            ("pt", wintypes.POINT),
        ]
else:  # pragma: no cover - the app is Windows-only
    _MSG = None  # type: ignore[assignment,misc]


class _Win32HotkeyBackend:
    """Thin wrapper over the three Win32 calls the manager needs."""

    def register(self, hotkey_id: int, modifiers: int, vk: int) -> bool:
        if sys.platform != "win32":
            return False
        return bool(ctypes.windll.user32.RegisterHotKey(None, int(hotkey_id), int(modifiers), int(vk)))

    def unregister(self, hotkey_id: int) -> None:
        if sys.platform != "win32":
            return
        try:
            ctypes.windll.user32.UnregisterHotKey(None, int(hotkey_id))
        except Exception:
            logger.debug("UnregisterHotKey(%s) failed", hotkey_id, exc_info=True)

    def current_thread_id(self) -> int:
        if sys.platform != "win32":
            return 0
        return int(ctypes.windll.kernel32.GetCurrentThreadId())

    def new_message(self) -> Any:
        return _MSG() if _MSG is not None else None

    def wait_message(self, msg: Any) -> int:
        if sys.platform != "win32":
            return -1
        return int(ctypes.windll.user32.GetMessageW(ctypes.byref(msg), None, 0, 0))

    def post_quit(self, thread_id: int) -> None:
        if sys.platform != "win32":
            return
        try:
            ctypes.windll.user32.PostThreadMessageW(int(thread_id), WM_QUIT, 0, 0)
        except Exception:
            logger.debug("PostThreadMessageW(WM_QUIT) failed", exc_info=True)


class GlobalHotkeyManager:
    """Registers the shortcuts on a dedicated thread and dispatches actions."""

    def __init__(
        self,
        actions: dict[str, Callable[[], None]],
        specs: tuple[HotkeySpec, ...] | list[HotkeySpec] = DEFAULT_HOTKEYS,
        *,
        backend: Any | None = None,
    ) -> None:
        self._actions = dict(actions)
        self._specs = tuple(specs)
        self._backend = backend if backend is not None else _Win32HotkeyBackend()
        self._thread: threading.Thread | None = None
        self._stop_event = threading.Event()
        self._ready = threading.Event()
        self._thread_id: int = 0
        self._lock = threading.Lock()
        self._registered: tuple[HotkeySpec, ...] = ()
        self._running = False

    @property
    def running(self) -> bool:
        return bool(self._running)

    @property
    def registered_labels(self) -> tuple[str, ...]:
        with self._lock:
            return tuple(spec.label for spec in self._registered)

    def start(self) -> bool:
        """Start listening; returns True when at least one shortcut registered."""
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return self._running
            self._stop_event.clear()
            self._ready.clear()
            self._registered = ()
            self._running = False
            self._thread_id = 0
            self._thread = threading.Thread(
                target=self._run, name="TimeTrackerHotkeys", daemon=True
            )
            self._thread.start()
        self._ready.wait(timeout=2.0)
        return self._running

    def stop(self, timeout: float = 2.0) -> None:
        """Ask the listener thread to exit and unregister its shortcuts."""
        self._stop_event.set()
        thread_id = self._thread_id
        if thread_id:
            try:
                self._backend.post_quit(thread_id)
            except Exception:
                logger.debug("Could not post WM_QUIT to the hotkey thread", exc_info=True)
        thread = self._thread
        if (
            thread is not None
            and thread.is_alive()
            and thread is not threading.current_thread()
        ):
            thread.join(timeout=timeout)
        self._thread = None
        self._running = False

    # ── worker thread ──────────────────────────────────────────────
    def _run(self) -> None:
        backend = self._backend
        try:
            self._thread_id = int(backend.current_thread_id() or 0)
        except Exception:
            logger.warning("Global hotkeys: could not read the thread id", exc_info=True)
            self._ready.set()
            return

        registered: list[HotkeySpec] = []
        try:
            for spec in self._specs:
                try:
                    ok = bool(backend.register(spec.id, spec.modifiers, spec.vk))
                except Exception:
                    ok = False
                if ok:
                    registered.append(spec)
                else:
                    logger.warning(
                        "Global hotkey %s (%s) could not be registered; "
                        "another application may be using it.",
                        spec.label,
                        spec.action,
                    )
        finally:
            with self._lock:
                self._registered = tuple(registered)
                self._running = bool(registered)
            self._ready.set()

        if not registered or self._stop_event.is_set():
            self._unregister_all(registered)
            return

        logger.info(
            "Global hotkeys active: %s",
            ", ".join(f"{s.label}={s.action}" for s in registered),
        )
        try:
            while not self._stop_event.is_set():
                try:
                    msg = backend.new_message()
                    result = int(backend.wait_message(msg))
                except Exception:
                    logger.warning("Global hotkey loop stopped unexpectedly", exc_info=True)
                    break
                if result <= 0:  # 0 = WM_QUIT, -1 = error
                    break
                if int(getattr(msg, "message", 0) or 0) != WM_HOTKEY:
                    continue
                hotkey_id = int(getattr(msg, "wParam", 0) or 0)
                spec = next((s for s in registered if s.id == hotkey_id), None)
                if spec is None:
                    continue
                action = self._actions.get(spec.action)
                if action is None:
                    continue
                try:
                    action()
                except Exception:
                    logger.exception("Global hotkey %s action failed", spec.label)
        finally:
            self._unregister_all(registered)
            with self._lock:
                self._registered = ()
                self._running = False

    def _unregister_all(self, specs: list[HotkeySpec]) -> None:
        for spec in specs:
            try:
                self._backend.unregister(spec.id)
            except Exception:
                logger.debug("Could not unregister hotkey %s", spec.label, exc_info=True)
