"""Live microphone usage on Windows, per executable.

Why this exists
---------------
``active_microphone_apps`` used to read only the Windows consent store
(``HKCU\\...\\CapabilityAccessManager\\ConsentStore\\microphone``). That store is
written *lazily*: on the owner's machine Chrome's entry still said
``2026-10-03`` after a Google Meet call in December, so "the microphone is open"
— the strongest local proof that a call is running — was invisible to the
detector and every meeting had to wait the full 60 s.

This module asks Windows directly. The default capture endpoint is opened
through WASAPI and its *audio sessions* are enumerated: a session in the
``Active`` state means that process is streaming audio from the microphone right
now. The process id of each session is resolved to an executable name with the
same call the window enumerator uses.

Everything here is read-only and local: no audio is captured, no sample is read.
A failure (no device, COM refused, an unexpected interface) returns an empty set
so the caller can fall back to the registry.
"""

from __future__ import annotations

import ctypes
import os
import threading
from ctypes import wintypes
from typing import Iterable

#: CLSID_MMDeviceEnumerator / IIDs from mmdeviceapi.h + audiopolicy.h.
_CLSID_MMDeviceEnumerator = "{BCDE0395-E52F-467C-8E3D-C4579291692E}"
_IID_IMMDeviceEnumerator = "{A95664D2-9614-4F35-A746-DE8DB63617E6}"
_IID_IAudioSessionManager2 = "{77AA99A0-1BD6-484F-8BC7-2C654C9A9B6F}"
_IID_IAudioSessionControl2 = "{BFB7FF88-7239-4FC9-8FA2-07C950BE9C6D}"

_CLSCTX_ALL = 0x17
_COINIT_MULTITHREADED = 0x0

#: EDataFlow / ERole values.
_EDATAFLOW_CAPTURE = 1
_ROLES = (0, 1, 2)  # eConsole, eMultimedia, eCommunications

#: AudioSessionState: 0 Inactive, 1 Active, 2 Expired.
_SESSION_ACTIVE = 1

_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000

_initialised_threads: set[int] = set()
_init_lock = threading.Lock()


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


def _vtable_call(pointer: int, index: int, restype, argtypes: tuple):
    """Bind one COM vtable slot of ``pointer``, with ``this`` already applied.

    The returned callable takes only the interface's own arguments: the hidden
    ``this`` pointer is bound here, so a caller can never pass it twice (or
    forget it, which is what a bare ``WINFUNCTYPE`` makes easy).
    """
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


def _release(pointer: int) -> None:
    if pointer:
        try:
            _vtable_call(pointer, 2, wintypes.ULONG, ())()
        except Exception:
            pass


def _exe_for_pid(pid: int) -> str:
    """Executable name behind ``pid`` (``""`` when it cannot be read)."""
    if pid <= 0:
        return ""
    kernel32 = ctypes.windll.kernel32
    handle = kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        return ""
    try:
        buffer = ctypes.create_unicode_buffer(512)
        size = ctypes.c_ulong(512)
        if kernel32.QueryFullProcessImageNameW(handle, 0, buffer, ctypes.byref(size)):
            return os.path.basename(buffer.value).lower()
        return ""
    finally:
        try:
            kernel32.CloseHandle(handle)
        except Exception:
            pass


def _ensure_com() -> bool:
    """Initialise COM for the calling thread once. Never raises."""
    thread_id = threading.get_ident()
    with _init_lock:
        if thread_id in _initialised_threads:
            return True
    try:
        result = ctypes.oledll.ole32.CoInitializeEx(None, _COINIT_MULTITHREADED)
    except OSError as exc:
        # RPC_E_CHANGED_MODE (0x80010106) means the thread already joined a
        # single-threaded apartment (Tk does that): COM is usable either way.
        if getattr(exc, "winerror", None) != -2147417850:  # 0x80010106
            return False
        result = 0
    if int(result) in (0, 1):  # S_OK, S_FALSE
        with _init_lock:
            _initialised_threads.add(thread_id)
        return True
    return False


def _sessions_for_role(role: int) -> Iterable[int]:
    """Process ids with an *active* capture session on one default endpoint."""
    enumerator = _device_enumerator()
    if enumerator is None:
        return []

    device = ctypes.c_void_p()
    manager = ctypes.c_void_p()
    session_enum = ctypes.c_void_p()
    pids: list[int] = []
    try:
        get_default = _vtable_call(
            enumerator,
            4,
            ctypes.c_long,
            (ctypes.c_int, ctypes.c_int, ctypes.POINTER(ctypes.c_void_p)),
        )
        if get_default(_EDATAFLOW_CAPTURE, role, ctypes.byref(device)) != 0:
            return []
        if not device.value:
            return []

        activate = _vtable_call(
            device.value,
            3,
            ctypes.c_long,
            (
                ctypes.POINTER(_GUID),
                wintypes.DWORD,
                ctypes.c_void_p,
                ctypes.POINTER(ctypes.c_void_p),
            ),
        )
        if (
            activate(
                ctypes.byref(_guid(_IID_IAudioSessionManager2)),
                _CLSCTX_ALL,
                None,
                ctypes.byref(manager),
            )
            != 0
            or not manager.value
        ):
            return []

        get_enumerator = _vtable_call(
            manager.value,
            5,
            ctypes.c_long,
            (ctypes.POINTER(ctypes.c_void_p),),
        )
        if get_enumerator(ctypes.byref(session_enum)) != 0 or not session_enum.value:
            return []

        get_count = _vtable_call(
            session_enum.value, 3, ctypes.c_long, (ctypes.POINTER(ctypes.c_int),)
        )
        count = ctypes.c_int(0)
        if get_count(ctypes.byref(count)) != 0:
            return []

        get_session = _vtable_call(
            session_enum.value,
            4,
            ctypes.c_long,
            (ctypes.c_int, ctypes.POINTER(ctypes.c_void_p)),
        )
        for index in range(count.value):
            control = ctypes.c_void_p()
            if get_session(index, ctypes.byref(control)) != 0 or not control.value:
                continue
            try:
                get_state = _vtable_call(
                    control.value,
                    3,
                    ctypes.c_long,
                    (ctypes.POINTER(ctypes.c_int),),
                )
                state = ctypes.c_int(0)
                if get_state(ctypes.byref(state)) != 0 or state.value != _SESSION_ACTIVE:
                    continue
                control2 = ctypes.c_void_p()
                query_interface = _vtable_call(
                    control.value,
                    0,
                    ctypes.c_long,
                    (
                        ctypes.POINTER(_GUID),
                        ctypes.POINTER(ctypes.c_void_p),
                    ),
                )
                if (
                    query_interface(
                        ctypes.byref(_guid(_IID_IAudioSessionControl2)),
                        ctypes.byref(control2),
                    )
                    != 0
                    or not control2.value
                ):
                    continue
                try:
                    get_pid = _vtable_call(
                        control2.value,
                        14,
                        ctypes.c_long,
                        (ctypes.POINTER(wintypes.DWORD),),
                    )
                    pid = wintypes.DWORD(0)
                    if get_pid(ctypes.byref(pid)) == 0 and pid.value:
                        pids.append(int(pid.value))
                finally:
                    _release(control2.value)
            finally:
                _release(control.value)
    finally:
        _release(session_enum.value)
        _release(manager.value)
        _release(device.value)
        _release(enumerator)
    return pids


def _device_enumerator() -> int | None:
    """A live ``IMMDeviceEnumerator``, or ``None`` when COM cannot provide one."""
    enumerator = ctypes.c_void_p()
    try:
        hr = ctypes.windll.ole32.CoCreateInstance(
            ctypes.byref(_guid(_CLSID_MMDeviceEnumerator)),
            None,
            _CLSCTX_ALL,
            ctypes.byref(_guid(_IID_IMMDeviceEnumerator)),
            ctypes.byref(enumerator),
        )
    except Exception:
        return None
    if hr != 0 or not enumerator.value:
        return None
    return int(enumerator.value)


def active_capture_executables() -> set[str] | None:
    """Lowercase executables capturing audio right now.

    ``None`` — not ``set()`` — means *the probe could not run* (no COM, no
    MMDevice API). The caller must then fall back to the consent store instead of
    concluding that nobody is on the microphone.
    """
    if os.name != "nt":
        return None
    if not _ensure_com():
        return None
    found: set[str] = set()
    seen: set[int] = set()
    try:
        for role in _ROLES:
            for pid in _sessions_for_role(role):
                if pid in seen:
                    continue
                seen.add(pid)
                exe = _exe_for_pid(pid)
                if exe.endswith(".exe"):
                    found.add(exe)
    except Exception:
        return found
    return found
