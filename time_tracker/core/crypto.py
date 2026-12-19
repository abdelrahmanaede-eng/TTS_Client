"""At-rest protection for TimeTracker's local data.

The employee's local database, backups and reports contain sensitive work data
(application names, browser tab labels, meeting notes, projects). This module
adds the two Windows-native layers that protect that data on disk:

* **DPAPI file encryption** (``CryptProtectData``) -- the file content itself is
  replaced by an authenticated, user-bound ciphertext.  Used for ``data.db``
  when the application is not running and for every backup copy, so a stolen
  disk, a copied backup or another Windows account cannot read the data.
  The same Windows user can still decrypt it, which is what makes the live
  application work (SQLite needs a readable file while the app is running).
* **EFS** (``EncryptFileW``) -- best-effort NTFS encryption of the data folder,
  so even while the database is open the bytes on disk are encrypted.  EFS is
  not available on every Windows edition (Home lacks it) and can be disabled
  by policy; failures are ignored silently and the DPAPI layer still applies.
* **ACL hardening** -- best-effort removal of inherited permissions so only the
  current user, SYSTEM and Administrators can access the data folder/files.

Everything here is Windows-only and best-effort: on another platform (or when
a Windows API refuses), the helpers report ``False`` and never break the app.
"""

from __future__ import annotations

import ctypes
import logging
import os
import subprocess
from ctypes import wintypes
from pathlib import Path

logger = logging.getLogger(__name__)

#: File header for a DPAPI-encrypted TimeTracker file.  A plain SQLite file
#: starts with ``SQLite format 3\0``, so the two can never be confused.
MAGIC = b"TTENC1\x00"

#: Optional DPAPI entropy.  It is a domain separator, not a secret: it stops a
#: blob protected by another feature of the same Windows user from being
#: replayed as TimeTracker data.
_ENTROPY = b"Bussma.TimeTracker.LocalData.v1"

#: ``CryptProtectData`` flag: never show a UI prompt from a background thread.
_CRYPTPROTECT_UI_FORBIDDEN = 0x01

_TOKEN_QUERY = 0x0008
_TOKEN_USER = 1
_CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


class DataProtectionError(RuntimeError):
    """Raised when a DPAPI operation fails (corrupt blob, wrong user, ...)."""


class _DataBlob(ctypes.Structure):
    _fields_ = [
        ("cbData", wintypes.DWORD),
        ("pbData", ctypes.POINTER(ctypes.c_byte)),
    ]


def _dpapi_libs():
    if os.name != "nt":
        raise DataProtectionError("Windows DPAPI is required for data encryption.")
    crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    crypt32.CryptProtectData.argtypes = [
        ctypes.POINTER(_DataBlob),
        wintypes.LPCWSTR,
        ctypes.POINTER(_DataBlob),
        ctypes.c_void_p,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(_DataBlob),
    ]
    crypt32.CryptProtectData.restype = wintypes.BOOL
    crypt32.CryptUnprotectData.argtypes = [
        ctypes.POINTER(_DataBlob),
        ctypes.c_void_p,
        ctypes.POINTER(_DataBlob),
        ctypes.c_void_p,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(_DataBlob),
    ]
    crypt32.CryptUnprotectData.restype = wintypes.BOOL
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    kernel32.LocalFree.restype = ctypes.c_void_p
    return crypt32, kernel32


def _blob(data: bytes) -> tuple[_DataBlob, ctypes.Array]:
    buffer = ctypes.create_string_buffer(data, len(data))
    return _DataBlob(len(data), ctypes.cast(buffer, ctypes.POINTER(ctypes.c_byte))), buffer


def dpapi_protect(data: bytes, *, entropy: bytes = _ENTROPY) -> bytes:
    """Encrypt ``data`` for the current Windows user with DPAPI."""
    crypt32, kernel32 = _dpapi_libs()
    blob_in, _buffer = _blob(data)
    blob_out = _DataBlob()
    entropy_blob = None
    entropy_buffer = None
    if entropy:
        entropy_blob, entropy_buffer = _blob(entropy)
    ok = crypt32.CryptProtectData(
        ctypes.byref(blob_in),
        "BUSSMA TimeTracker local data",
        ctypes.byref(entropy_blob) if entropy_blob is not None else None,
        None,
        None,
        _CRYPTPROTECT_UI_FORBIDDEN,
        ctypes.byref(blob_out),
    )
    _ = entropy_buffer
    if not ok:
        raise DataProtectionError(ctypes.WinError(ctypes.get_last_error()).strerror)
    try:
        return ctypes.string_at(blob_out.pbData, blob_out.cbData)
    finally:
        kernel32.LocalFree(blob_out.pbData)


def dpapi_unprotect(blob: bytes, *, entropy: bytes = _ENTROPY) -> bytes:
    """Decrypt a blob produced by :func:`dpapi_protect` for this user."""
    crypt32, kernel32 = _dpapi_libs()
    blob_in, _buffer = _blob(blob)
    blob_out = _DataBlob()
    entropy_blob = None
    entropy_buffer = None
    if entropy:
        entropy_blob, entropy_buffer = _blob(entropy)
    ok = crypt32.CryptUnprotectData(
        ctypes.byref(blob_in),
        None,
        ctypes.byref(entropy_blob) if entropy_blob is not None else None,
        None,
        None,
        _CRYPTPROTECT_UI_FORBIDDEN,
        ctypes.byref(blob_out),
    )
    _ = entropy_buffer
    if not ok:
        raise DataProtectionError(ctypes.WinError(ctypes.get_last_error()).strerror)
    try:
        return ctypes.string_at(blob_out.pbData, blob_out.cbData)
    finally:
        kernel32.LocalFree(blob_out.pbData)


def encrypt_bytes(data: bytes) -> bytes:
    """Return ``MAGIC + DPAPI(data)``."""
    return MAGIC + dpapi_protect(data)


def decrypt_bytes(blob: bytes) -> bytes:
    """Inverse of :func:`encrypt_bytes`; raises on a bad header or wrong user."""
    if not blob.startswith(MAGIC):
        raise DataProtectionError("Not an encrypted TimeTracker payload.")
    return dpapi_unprotect(blob[len(MAGIC):])


def is_encrypted_file(path: Path | str) -> bool:
    """True when ``path`` starts with the TimeTracker encryption header."""
    try:
        with open(path, "rb") as handle:
            return handle.read(len(MAGIC)) == MAGIC
    except OSError:
        return False


def encrypt_file_in_place(path: Path | str) -> bool:
    """Encrypt a file with DPAPI, replacing it atomically.  Idempotent.

    Returns ``True`` when the file is encrypted afterwards.  Returns ``False``
    (leaving the original untouched) when the platform cannot encrypt, the file
    is empty, or another process holds it open.
    """
    target = Path(path)
    if os.name != "nt":
        return False
    try:
        if not target.is_file() or target.stat().st_size == 0:
            return False
        if is_encrypted_file(target):
            return True
        plaintext = target.read_bytes()
        ciphertext = encrypt_bytes(plaintext)
        temp = target.with_name(target.name + ".ttenc.tmp")
        try:
            temp.write_bytes(ciphertext)
            os.replace(temp, target)
        except OSError:
            try:
                temp.unlink(missing_ok=True)
            except OSError:
                pass
            return False
        return True
    except (OSError, DataProtectionError) as exc:
        logger.debug("Could not encrypt %s: %s", target, exc)
        return False


def decrypt_file_in_place(path: Path | str) -> bool:
    """Decrypt a DPAPI-protected file in place.  No-op for plaintext files.

    Raises :class:`DataProtectionError` when the file is encrypted but cannot
    be decrypted by this Windows user (corrupt or copied from another account).
    """
    target = Path(path)
    if os.name != "nt":
        return False
    try:
        if not target.is_file() or not is_encrypted_file(target):
            return False
        plaintext = decrypt_bytes(target.read_bytes())
    except OSError as exc:
        logger.debug("Could not read encrypted file %s: %s", target, exc)
        return False
    temp = target.with_name(target.name + ".ttdec.tmp")
    try:
        temp.write_bytes(plaintext)
        os.replace(temp, target)
    except OSError:
        try:
            temp.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    return True


def protect_with_efs(path: Path | str) -> bool:
    """Best-effort NTFS EFS encryption of one file or folder."""
    if os.name != "nt":
        return False
    try:
        advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
        return bool(advapi32.EncryptFileW(ctypes.c_wchar_p(str(path))))
    except Exception as exc:  # pragma: no cover - depends on the Windows edition
        logger.debug("EFS encryption unavailable for %s: %s", path, exc)
        return False


def protect_tree_with_efs(root: Path | str) -> int:
    """Best-effort EFS on ``root`` and every existing file below it.

    Directories are marked first so files created later inherit the encrypted
    attribute.  Returns the number of paths EFS accepted.
    """
    base = Path(root)
    if os.name != "nt" or not base.exists():
        return 0
    protected = 0
    try:
        if protect_with_efs(base):
            protected += 1
        for dirpath, dirnames, filenames in os.walk(base):
            for name in list(dirnames) + list(filenames):
                if protect_with_efs(Path(dirpath) / name):
                    protected += 1
    except OSError as exc:  # pragma: no cover - best effort
        logger.debug("EFS tree protection stopped for %s: %s", base, exc)
    return protected


def _current_user_sid() -> str:
    """Return the string SID (``S-1-5-...``) of the process token user."""
    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.GetCurrentProcess.restype = wintypes.HANDLE
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    kernel32.LocalFree.restype = ctypes.c_void_p
    advapi32.OpenProcessToken.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.HANDLE),
    ]
    advapi32.OpenProcessToken.restype = wintypes.BOOL
    advapi32.GetTokenInformation.argtypes = [
        wintypes.HANDLE,
        ctypes.c_int,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
    ]
    advapi32.GetTokenInformation.restype = wintypes.BOOL
    advapi32.ConvertSidToStringSidW.argtypes = [
        ctypes.c_void_p,
        ctypes.POINTER(ctypes.c_wchar_p),
    ]
    advapi32.ConvertSidToStringSidW.restype = wintypes.BOOL
    token = wintypes.HANDLE()
    if not advapi32.OpenProcessToken(
        kernel32.GetCurrentProcess(), _TOKEN_QUERY, ctypes.byref(token)
    ):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        size = wintypes.DWORD(0)
        advapi32.GetTokenInformation(token, _TOKEN_USER, None, 0, ctypes.byref(size))
        if not size.value:
            raise ctypes.WinError(ctypes.get_last_error())
        buffer = ctypes.create_string_buffer(size.value)
        if not advapi32.GetTokenInformation(
            token, _TOKEN_USER, buffer, size.value, ctypes.byref(size)
        ):
            raise ctypes.WinError(ctypes.get_last_error())
        sid_pointer = ctypes.cast(buffer, ctypes.POINTER(ctypes.c_void_p))[0]
        string_sid = ctypes.c_wchar_p()
        if not advapi32.ConvertSidToStringSidW(
            ctypes.c_void_p(sid_pointer), ctypes.byref(string_sid)
        ):
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            return string_sid.value or ""
        finally:
            kernel32.LocalFree(string_sid)
    finally:
        kernel32.CloseHandle(token)


def _icacls_path() -> str:
    system_root = os.environ.get("SystemRoot") or r"C:\Windows"
    return os.path.join(system_root, "System32", "icacls.exe")


def _grant_full_control(item: Path, principals: tuple[str, ...]) -> bool:
    """Replace ``item``'s DACL with Full Control for ``principals`` only.

    Inheritance flags ``(OI)(CI)`` are valid on directories only.  Passing them
    for a *file* makes icacls drop the grant while still reporting success, so
    after ``/inheritance:r`` the file is left with an empty DACL — nobody, not
    even its owner, can open it again ("unable to open database file" on the
    next launch).  Each item therefore gets the suffix that matches its type.
    """
    suffix = "(OI)(CI)F" if item.is_dir() else "F"
    command = [
        _icacls_path(),
        str(item),
        "/inheritance:r",
        "/grant:r",
        *(f"*{principal}:{suffix}" for principal in principals),
        "/C",
        "/Q",
    ]
    result = subprocess.run(
        command,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
        creationflags=_CREATE_NO_WINDOW,
    )
    # icacls exits 0 even when it reports "Failed processing 1 files" (that is
    # how it answered "Access is denied" on a file whose DACL was already
    # emptied), so the exit code alone is not proof the grant was applied.
    output = f"{result.stdout or ''}\n{result.stderr or ''}"
    if result.returncode != 0:
        return False
    if "Failed processing" in output and "Failed processing 0 files" not in output:
        return False
    return True


def restrict_to_current_user(path: Path | str, *, recursive: bool = False) -> bool:
    """Best-effort DACL: current user + SYSTEM + Administrators only.

    Removes inherited entries so another local account cannot read the data
    folder.  ``icacls.exe`` is called by its absolute path, never through PATH.

    Recursion is done here, one icacls call per item, instead of icacls's
    ``/T`` switch: ``/T`` applies one grant (with directory-only inheritance
    flags) to files too and leaves every file with an empty DACL, which locked
    the installed app out of its own database.
    """
    if os.name != "nt":
        return False
    target = Path(path)
    if not target.exists():
        return False
    try:
        sid = _current_user_sid()
        if not sid:
            return False
        principals = (sid, "S-1-5-18", "S-1-5-32-544")
        items: list[Path] = [target]
        if recursive and target.is_dir():
            for dirpath, dirnames, filenames in os.walk(target):
                base = Path(dirpath)
                items.extend(base / name for name in dirnames)
                items.extend(base / name for name in filenames)
        all_ok = True
        for item in items:
            try:
                if not _grant_full_control(item, principals):
                    all_ok = False
                    logger.debug("icacls refused to restrict %s", item)
            except (OSError, subprocess.SubprocessError) as exc:
                all_ok = False
                logger.debug("Could not restrict ACL on %s: %s", item, exc)
        return all_ok
    except Exception as exc:  # pragma: no cover - best effort
        logger.debug("Could not restrict ACL on %s: %s", target, exc)
        return False
