"""Open browser tabs through Windows UI Automation (read-only, lazy).

Why this exists
---------------
A meeting that runs in a browser tab is not always the *foreground* tab: the
employee switches to another tab in the same window (or shares the screen from
it) while the call goes on. The window title then names the other tab, and the
top-level window scan in :mod:`meeting_detect` cannot see the meeting any more.

This module asks Windows UI Automation for the ``TabItem`` elements
(``ControlType == 50019``) of the visible browser windows and returns their
names. The caller matches them with the same rules as any other title, so a
meeting tab that still exists keeps the meeting alive for as long as it is
open, and a tab that was closed or navigated away ends it after the normal
grace — no arbitrary timeout, no lingering microphone ghost (audit F3).

Nothing here reads page content, URLs or keystrokes: only the accessible name
of each tab, which is the same text the window title would show.

Safety
------
* The scan is run on a short-lived daemon thread and the caller waits at most
  ``DEFAULT_SCAN_TIMEOUT_SECONDS``. A hung browser cannot block the tracker's
  command bus: the call simply reports "unavailable" (``None``) and the caller
  falls back to its bounded microphone hold.
* Every COM interface pointer is released in a ``finally`` block.
* Any failure (no COM, no UIA, non-Windows, a closed window) returns ``None``
  or an empty list — this module never raises to its caller.
"""

from __future__ import annotations

import ctypes
import logging
import os
import threading
from ctypes import wintypes
from typing import Any, Iterable

logger = logging.getLogger(__name__)

#: Browser executables whose windows expose tabs to UI Automation. Mirrors
#: ``meeting_detect.BROWSER_EXECUTABLES`` (kept here so this module has no
#: import cycle with the detector).
BROWSER_TAB_EXECUTABLES = frozenset(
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

#: How long the caller waits for one scan before treating UIA as unavailable.
DEFAULT_SCAN_TIMEOUT_SECONDS = 0.5
#: Upper bound on tabs read from one window (a sanity guard on the count).
MAX_TABS_PER_WINDOW = 200

# CLSID_CUIAutomation / IID_IUIAutomation (UIAutomationClient.h).
_CLSID_CUIAUTOMATION = "{FF48DBA4-60EF-4201-AA87-54103EEF594E}"
_IID_IUI_AUTOMATION = "{30CBE57D-D9D0-452A-AB13-7AC5AC4825EE}"

_CLSCTX_INPROC_SERVER = 0x1
_COINIT_MULTITHREADED = 0x0
_RPC_E_CHANGED_MODE = -2147417850  # 0x80010106: thread already in an STA

#: IUIAutomation vtable slots (after IUnknown's QueryInterface/AddRef/Release).
_VT_ELEMENT_FROM_HANDLE = 6
_VT_CREATE_PROPERTY_CONDITION = 23
#: IUIAutomationElement vtable slots.
_VT_FIND_ALL = 6
_VT_GET_CURRENT_NAME = 23
#: IUIAutomationElementArray vtable slots.
_VT_ARRAY_LENGTH = 3
_VT_ARRAY_GET_ELEMENT = 4
#: IUnknown.
_VT_RELEASE = 2

_TREE_SCOPE_DESCENDANTS = 0x4
_UIA_CONTROL_TYPE_PROPERTY_ID = 30003
_UIA_TAB_ITEM_CONTROL_TYPE_ID = 50019
_VT_I4 = 3
_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000

_initialised_threads: set[int] = set()
_init_lock = threading.Lock()
_scan_lock = threading.Lock()
_scan_thread: threading.Thread | None = None


class _GUID(ctypes.Structure):
    _fields_ = (
        ("Data1", wintypes.DWORD),
        ("Data2", wintypes.WORD),
        ("Data3", wintypes.WORD),
        ("Data4", ctypes.c_ubyte * 8),
    )


def _guid(text: str) -> _GUID:
    """``"{BCDE0395-...}"`` → :class:`_GUID`."""
    value = _GUID()
    ctypes.oledll.ole32.CLSIDFromString(ctypes.c_wchar_p(text), ctypes.byref(value))
    return value


#: VARIANT union is 16 bytes on x64 and 8 bytes on x86.
_UNION_BYTES = ctypes.sizeof(ctypes.c_void_p) * 2


class _VariantValue(ctypes.Union):
    _fields_ = [
        ("lVal", ctypes.c_long),
        ("ullVal", ctypes.c_ulonglong),
        ("_bytes", ctypes.c_byte * _UNION_BYTES),
    ]


class _VARIANT(ctypes.Structure):
    """The subset of ``VARIANT`` UIA needs here: ``VT_I4`` property values."""

    _fields_ = [
        ("vt", wintypes.WORD),
        ("wReserved1", wintypes.WORD),
        ("wReserved2", wintypes.WORD),
        ("wReserved3", wintypes.WORD),
        ("value", _VariantValue),
    ]


def _vtable_call(pointer: int, index: int, restype, argtypes: tuple):
    """Bind one COM vtable slot with ``this`` already applied (as mic_usage)."""
    vtable = ctypes.cast(
        ctypes.cast(pointer, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p)))[0],
        ctypes.POINTER(ctypes.c_void_p),
    )
    prototype = ctypes.WINFUNCTYPE(restype, ctypes.c_void_p, *argtypes)
    function = prototype(vtable[index])
    this = ctypes.c_void_p(pointer)

    def call(*args):
        return function(this, *args)

    return call


def _release(pointer: int | None) -> None:
    """``IUnknown::Release`` — never raises."""
    if not pointer:
        return
    try:
        _vtable_call(int(pointer), _VT_RELEASE, wintypes.ULONG, ())()
    except Exception:
        pass


def _ensure_com() -> bool:
    """Initialise COM for the calling thread once. Never raises."""
    thread_id = threading.get_ident()
    with _init_lock:
        if thread_id in _initialised_threads:
            return True
    try:
        result = int(ctypes.windll.ole32.CoInitializeEx(None, _COINIT_MULTITHREADED))
    except Exception:
        return False
    if result in (0, 1):  # S_OK / S_FALSE
        with _init_lock:
            _initialised_threads.add(thread_id)
        return True
    # RPC_E_CHANGED_MODE: the thread already joined an STA (Tk); COM is usable.
    return result == _RPC_E_CHANGED_MODE


def _release_com() -> None:
    """Balance a ``CoInitializeEx`` made on this thread by :func:`_ensure_com`."""
    thread_id = threading.get_ident()
    with _init_lock:
        if thread_id not in _initialised_threads:
            return
        _initialised_threads.discard(thread_id)
    try:
        ctypes.windll.ole32.CoUninitialize()
    except Exception:
        pass


def _allowed_executables(executables: Iterable[str] | None) -> frozenset[str]:
    if executables is None:
        return BROWSER_TAB_EXECUTABLES
    wanted = {str(name or "").strip().lower() for name in executables}
    return frozenset(name for name in wanted if name in BROWSER_TAB_EXECUTABLES)


def visible_browser_windows(
    executables: Iterable[str] | None = None,
) -> list[tuple[int, str]]:
    """Return ``[(hwnd, exe_name_lower), ...]`` for visible browser windows.

    Skips this process's own windows and any executable outside
    :data:`BROWSER_TAB_EXECUTABLES` (or ``executables`` when given). Never
    raises.
    """
    if os.name != "nt":
        return []
    allowed = _allowed_executables(executables)
    if not allowed:
        return []
    try:
        user32 = ctypes.windll.user32
        kernel32 = ctypes.windll.kernel32
    except Exception:
        return []

    own_pid = os.getpid()
    pid_cache: dict[int, str] = {}
    results: list[tuple[int, str]] = []
    WNDENUMPROC = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)

    def _exe_for_pid(pid: int) -> str:
        if pid in pid_cache:
            return pid_cache[pid]
        exe_name = ""
        handle = None
        try:
            handle = kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
            if handle:
                buf = ctypes.create_unicode_buffer(512)
                size = ctypes.c_ulong(512)
                if kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
                    exe_name = os.path.basename(buf.value).lower()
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
            if not pid.value or int(pid.value) == own_pid:
                return True
            exe_name = _exe_for_pid(int(pid.value))
            if exe_name in allowed:
                results.append((int(hwnd), exe_name))
        except Exception:
            pass
        return True

    try:
        user32.EnumWindows(WNDENUMPROC(_cb), 0)
    except Exception:
        return []
    return results


def _create_automation() -> int | None:
    """A live ``IUIAutomation``, or ``None`` when COM cannot provide one."""
    automation = ctypes.c_void_p()
    try:
        hr = ctypes.windll.ole32.CoCreateInstance(
            ctypes.byref(_guid(_CLSID_CUIAUTOMATION)),
            None,
            _CLSCTX_INPROC_SERVER,
            ctypes.byref(_guid(_IID_IUI_AUTOMATION)),
            ctypes.byref(automation),
        )
    except Exception:
        return None
    if hr != 0 or not automation.value:
        return None
    return int(automation.value)


def _tab_item_condition(automation: int) -> int | None:
    """``ControlType == TabItem`` condition, or ``None``."""
    create = _vtable_call(
        automation,
        _VT_CREATE_PROPERTY_CONDITION,
        ctypes.c_long,
        (ctypes.c_int, _VARIANT, ctypes.POINTER(ctypes.c_void_p)),
    )
    variant = _VARIANT()
    variant.vt = _VT_I4
    variant.value.lVal = _UIA_TAB_ITEM_CONTROL_TYPE_ID
    condition = ctypes.c_void_p()
    try:
        if create(_UIA_CONTROL_TYPE_PROPERTY_ID, variant, ctypes.byref(condition)) != 0:
            return None
    except Exception:
        return None
    if not condition.value:
        return None
    return int(condition.value)


def _element_name(element: int) -> str:
    """``get_CurrentName`` of one element (the BSTR is freed here)."""
    get_name = _vtable_call(
        element, _VT_GET_CURRENT_NAME, ctypes.c_long, (ctypes.POINTER(ctypes.c_void_p),)
    )
    bstr = ctypes.c_void_p()
    try:
        if get_name(ctypes.byref(bstr)) != 0 or not bstr.value:
            return ""
    except Exception:
        return ""
    try:
        return ctypes.wstring_at(bstr.value) or ""
    finally:
        try:
            ctypes.windll.oleaut32.SysFreeString(bstr)
        except Exception:
            pass


def _names_from_array(array: int) -> list[str]:
    """Read the ``Name`` of every element in an ``IUIAutomationElementArray``."""
    get_length = _vtable_call(
        array, _VT_ARRAY_LENGTH, ctypes.c_long, (ctypes.POINTER(ctypes.c_int),)
    )
    get_element = _vtable_call(
        array,
        _VT_ARRAY_GET_ELEMENT,
        ctypes.c_long,
        (ctypes.c_int, ctypes.POINTER(ctypes.c_void_p)),
    )
    count = ctypes.c_int(0)
    if get_length(ctypes.byref(count)) != 0:
        return []
    names: list[str] = []
    for index in range(min(count.value, MAX_TABS_PER_WINDOW)):
        item = ctypes.c_void_p()
        if get_element(index, ctypes.byref(item)) != 0 or not item.value:
            continue
        try:
            name = _element_name(int(item.value))
        finally:
            _release(item.value)
        if name:
            names.append(name)
    return names


def _tabs_of_window(automation: int, hwnd: int, condition: int) -> list[str]:
    """Tab names of one browser window; ``[]`` when it cannot be read."""
    element = ctypes.c_void_p()
    try:
        from_handle = _vtable_call(
            automation,
            _VT_ELEMENT_FROM_HANDLE,
            ctypes.c_long,
            (ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)),
        )
        if from_handle(ctypes.c_void_p(hwnd), ctypes.byref(element)) != 0 or not element.value:
            return []
        # IUIAutomationElement::FindAll(TreeScope, IUIAutomationCondition*,
        # IUIAutomationElementArray**) — three arguments; the cache-request
        # variant is FindAllBuildCache.
        find_all = _vtable_call(
            element.value,
            _VT_FIND_ALL,
            ctypes.c_long,
            (ctypes.c_int, ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)),
        )
        found = ctypes.c_void_p()
        if (
            find_all(
                _TREE_SCOPE_DESCENDANTS,
                ctypes.c_void_p(condition),
                ctypes.byref(found),
            )
            != 0
            or not found.value
        ):
            return []
        try:
            return _names_from_array(int(found.value))
        finally:
            _release(found.value)
    except Exception:
        return []
    finally:
        _release(element.value)


def _scan(executables: Iterable[str] | None = None) -> dict[str, list[str]] | None:
    """Read the tab names of every visible browser window (blocking).

    Returns ``{exe_lower: [tab_name, ...]}`` on success, or ``None`` when UIA
    could not be used at all (non-Windows, COM/UIA unavailable). An empty dict
    means the scan worked and there are no browser windows.
    """
    if os.name != "nt":
        return None
    if not _ensure_com():
        return None
    try:
        windows = visible_browser_windows(executables)
        if not windows:
            return {}
        automation = _create_automation()
        if automation is None:
            return None
        try:
            condition = _tab_item_condition(automation)
            if condition is None:
                return None
            try:
                tabs: dict[str, list[str]] = {}
                for hwnd, exe_name in windows:
                    names = _tabs_of_window(automation, hwnd, condition)
                    if names:
                        tabs.setdefault(exe_name, []).extend(names)
                return tabs
            finally:
                _release(condition)
        finally:
            _release(automation)
    except Exception:
        logger.debug("Browser tab scan failed", exc_info=True)
        return None


def get_browser_tab_titles(
    executables: Iterable[str] | None = None,
    *,
    timeout_seconds: float | None = DEFAULT_SCAN_TIMEOUT_SECONDS,
) -> dict[str, list[str]] | None:
    """Return ``{exe_lower: [tab_name, ...]}`` for the visible browser windows.

    ``None`` means the reader could not answer (non-Windows, UIA unavailable,
    or it did not finish within ``timeout_seconds``). Never raises.

    With the default timeout the scan runs on a daemon thread so a hung
    browser cannot block the caller (the tracker's command bus); while a scan
    is still stuck, further calls return ``None`` instead of stacking threads.
    """
    global _scan_thread
    if os.name != "nt":
        return None
    if timeout_seconds is None:
        return _scan(executables)
    with _scan_lock:
        if _scan_thread is not None and _scan_thread.is_alive():
            return None
        result: dict[str, Any] = {}
        done = threading.Event()

        def _work() -> None:
            try:
                result["tabs"] = _scan(executables)
            except Exception:
                result["tabs"] = None
            finally:
                _release_com()
                done.set()

        thread = threading.Thread(target=_work, name="BrowserTabScan", daemon=True)
        _scan_thread = thread
        thread.start()
    if not done.wait(timeout_seconds):
        logger.debug("Browser tab scan did not answer within %.2fs", timeout_seconds)
        return None
    tabs = result.get("tabs")
    return tabs if isinstance(tabs, dict) else None
