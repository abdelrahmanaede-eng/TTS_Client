from __future__ import annotations

import importlib
import logging
import threading
from types import ModuleType

logger = logging.getLogger(__name__)

_HOOK_MODULE = "time_tracker.system.server_local"

_cache_lock = threading.Lock()
_cached_hook: ModuleType | None = None
_cache_failed = False
_send_lock = threading.Lock()


def _load_hook() -> ModuleType | None:
    global _cached_hook, _cache_failed
    with _cache_lock:
        if _cached_hook is not None or _cache_failed:
            return _cached_hook
        try:
            hook = importlib.import_module(_HOOK_MODULE)
        except Exception as exc:
            _cache_failed = True
            logger.debug("No local Server hook found: %s", exc)
            return None
        _cached_hook = hook
        return hook


def notify_server_upload(employee_name: str | None) -> None:
    hook = _load_hook()
    if hook is None:
        return
    sender = getattr(hook, "send_TTS", None)
    if not callable(sender):
        logger.warning("The local Server hook has no send_TTS() function.")
        return
    if not _send_lock.acquire(blocking=False):
        logger.debug("A Server capture is already running; skipping this upload.")
        return

    name = employee_name or ""

    def worker() -> None:
        try:
            sender(name)
        except Exception as exc:
            logger.warning("The local Server hook failed: %s", exc)
        finally:
            _send_lock.release()

    threading.Thread(target=worker, name="ServerCapture", daemon=True).start()
