"""Shared primitives for the Metadata Clearer engine.

* ``CleanOptions`` / ``CleanResult`` data classes
* ``SkipFile`` exception used by handlers to report "nothing we can/should do"
* Atomic, corruption-proof file replacement helpers
* Windows NTFS Alternate Data Stream (ADS) stripper
* File timestamp capture / restore / neutral reset
* File attribute (read-only/hidden) capture / restore
"""

from __future__ import annotations

import ctypes
import os
import shutil
import sys
import tempfile
import time
from dataclasses import dataclass, field
from typing import Callable

IS_WINDOWS = sys.platform == "win32"

# 2000-01-01 00:00:00 UTC
NEUTRAL_EPOCH = 946684800.0
_EPOCH_AS_FILETIME = 116444736000000000  # 1970-01-01 in 100ns ticks since 1601


@dataclass
class CleanOptions:
    strip_ads: bool = True
    reset_timestamps: bool = False
    deep_clean_ai: bool = True
    create_backup: bool = False
    max_workers: int | None = None


@dataclass
class CleanResult:
    path: str
    status: str  # "cleaned" | "skipped" | "error"
    file_type: str
    removed_items: list[str] = field(default_factory=list)
    error: str | None = None
    elapsed_ms: float = 0.0
    message: str | None = None  # human readable note (e.g. skip reason)


class SkipFile(Exception):
    """Raised by a handler when a file cannot / should not be rewritten.

    The engine reports such files as ``skipped`` (ADS/timestamps are still
    handled) and the original file is never touched.
    """


class ValidationError(Exception):
    """Raised when a freshly written temp file fails validation."""


# --------------------------------------------------------------------------
# Atomic replacement
# --------------------------------------------------------------------------

def _make_temp_path(path: str) -> str:
    directory = os.path.dirname(os.path.abspath(path)) or "."
    base = os.path.basename(path)
    # keep prefix short so we don't blow the MAX_PATH budget on deep paths
    fd, tmp = tempfile.mkstemp(prefix="." + base[:40] + ".", suffix=".mdclean.tmp", dir=directory)
    os.close(fd)
    return tmp


def _unique_backup_path(path: str) -> str:
    candidate = path + ".bak"
    n = 1
    while os.path.exists(candidate):
        candidate = f"{path}.bak{n}"
        n += 1
    return candidate


def _replace_with_retry(src: str, dst: str, attempts: int = 6) -> None:
    delay = 0.05
    for i in range(attempts):
        try:
            os.replace(src, dst)
            return
        except PermissionError:
            # Antivirus / indexer / preview handlers often hold a brief lock.
            if i == attempts - 1:
                raise
            time.sleep(delay)
            delay *= 2


def atomic_replace_with(
    path: str,
    write_func: Callable[[str], None],
    validate: Callable[[str], None] | None = None,
    options: CleanOptions | None = None,
    copy_original_first: bool = False,
) -> None:
    """Safely rewrite ``path``.

    ``write_func(tmp_path)`` must produce the complete new file at ``tmp_path``
    (when ``copy_original_first`` is true the temp file starts as an exact copy
    of the original and ``write_func`` may patch it in place).
    ``validate(tmp_path)`` must raise if the output is not acceptable.
    The original is only replaced after the temp file is non-empty and valid;
    the temp file is always removed.
    """
    tmp = _make_temp_path(path)
    try:
        if copy_original_first:
            shutil.copyfile(path, tmp)
        write_func(tmp)
        size = os.path.getsize(tmp)
        if size == 0 and os.path.getsize(path) != 0:
            raise ValidationError("output file is empty")
        if validate is not None:
            validate(tmp)
        if options is not None and options.create_backup:
            shutil.copy2(path, _unique_backup_path(path))
        _replace_with_retry(tmp, path)
    finally:
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except OSError:
            pass


def atomic_write_bytes(
    path: str,
    data: bytes,
    validate: Callable[[str], None] | None = None,
    options: CleanOptions | None = None,
) -> None:
    """Atomically replace ``path`` with ``data`` after validation."""
    if not data:
        raise ValidationError("refusing to write empty output")

    def _write(tmp: str) -> None:
        with open(tmp, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())

    atomic_replace_with(path, _write, validate, options)


def read_bytes(path: str) -> bytes:
    with open(path, "rb") as fh:
        return fh.read()


# --------------------------------------------------------------------------
# Win32 plumbing
# --------------------------------------------------------------------------

def _win_long_path(path: str) -> str:
    p = os.path.abspath(path)
    if p.startswith("\\\\?\\"):
        return p
    if p.startswith("\\\\"):
        return "\\\\?\\UNC\\" + p[2:]
    return "\\\\?\\" + p


if IS_WINDOWS:
    from ctypes import wintypes

    _k32 = ctypes.WinDLL("kernel32", use_last_error=True)

    class _FILETIME(ctypes.Structure):
        _fields_ = [("dwLowDateTime", wintypes.DWORD), ("dwHighDateTime", wintypes.DWORD)]

    class _WIN32_FIND_STREAM_DATA(ctypes.Structure):
        _fields_ = [("StreamSize", ctypes.c_longlong), ("cStreamName", ctypes.c_wchar * (260 + 36))]

    _INVALID_HANDLE = ctypes.c_void_p(-1).value
    _GENERIC_READ = 0x80000000
    _FILE_READ_ATTRIBUTES = 0x0080
    _FILE_WRITE_ATTRIBUTES = 0x0100
    _FILE_SHARE_ALL = 0x1 | 0x2 | 0x4
    _OPEN_EXISTING = 3
    _FILE_FLAG_BACKUP_SEMANTICS = 0x02000000
    _FILE_ATTRIBUTE_READONLY = 0x1
    _INVALID_FILE_ATTRIBUTES = 0xFFFFFFFF

    _k32.FindFirstStreamW.argtypes = [wintypes.LPCWSTR, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
    _k32.FindFirstStreamW.restype = ctypes.c_void_p
    _k32.FindNextStreamW.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    _k32.FindNextStreamW.restype = wintypes.BOOL
    _k32.FindClose.argtypes = [ctypes.c_void_p]
    _k32.FindClose.restype = wintypes.BOOL
    _k32.DeleteFileW.argtypes = [wintypes.LPCWSTR]
    _k32.DeleteFileW.restype = wintypes.BOOL
    _k32.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
                                 wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p]
    _k32.CreateFileW.restype = ctypes.c_void_p
    _k32.CloseHandle.argtypes = [ctypes.c_void_p]
    _k32.CloseHandle.restype = wintypes.BOOL
    _k32.GetFileTime.argtypes = [ctypes.c_void_p, ctypes.POINTER(_FILETIME), ctypes.POINTER(_FILETIME),
                                 ctypes.POINTER(_FILETIME)]
    _k32.GetFileTime.restype = wintypes.BOOL
    _k32.SetFileTime.argtypes = [ctypes.c_void_p, ctypes.POINTER(_FILETIME), ctypes.POINTER(_FILETIME),
                                 ctypes.POINTER(_FILETIME)]
    _k32.SetFileTime.restype = wintypes.BOOL
    _k32.GetFileAttributesW.argtypes = [wintypes.LPCWSTR]
    _k32.GetFileAttributesW.restype = wintypes.DWORD
    _k32.SetFileAttributesW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD]
    _k32.SetFileAttributesW.restype = wintypes.BOOL

    def _open_handle(path: str, access: int) -> int:
        h = _k32.CreateFileW(_win_long_path(path), access, _FILE_SHARE_ALL, None, _OPEN_EXISTING,
                             _FILE_FLAG_BACKUP_SEMANTICS, None)
        if h is None or h == _INVALID_HANDLE:
            raise ctypes.WinError(ctypes.get_last_error())
        return h


# --------------------------------------------------------------------------
# NTFS Alternate Data Streams
# --------------------------------------------------------------------------

def list_alternate_streams(path: str) -> list[str]:
    """Return names (e.g. ``Zone.Identifier``) of non-default $DATA streams."""
    if not IS_WINDOWS:
        return []
    data = _WIN32_FIND_STREAM_DATA()
    h = _k32.FindFirstStreamW(_win_long_path(path), 0, ctypes.byref(data), 0)
    if h is None or h == _INVALID_HANDLE:
        return []  # ERROR_HANDLE_EOF (no streams) or non-NTFS volume
    names: list[str] = []
    try:
        while True:
            raw = data.cStreamName  # ":name:$DATA" or "::$DATA"
            if raw and raw != "::$DATA":
                name = raw[1:]
                if name.endswith(":$DATA"):
                    name = name[: -len(":$DATA")]
                if name:
                    names.append(name)
            if not _k32.FindNextStreamW(h, ctypes.byref(data)):
                break
    finally:
        _k32.FindClose(h)
    return names


def strip_alternate_streams(path: str) -> list[str]:
    """Delete every alternate data stream of ``path``. Returns removed names."""
    removed: list[str] = []
    for name in list_alternate_streams(path):
        if _k32.DeleteFileW(_win_long_path(path) + ":" + name + ":$DATA"):
            removed.append(name)
    return removed


# --------------------------------------------------------------------------
# Timestamps
# --------------------------------------------------------------------------

@dataclass
class FileTimes:
    created: int | None  # FILETIME ticks (Windows) / ns (POSIX: None)
    accessed: int
    modified: int


def _ft_to_int(ft: "_FILETIME") -> int:
    return (ft.dwHighDateTime << 32) | ft.dwLowDateTime


def _int_to_ft(v: int) -> "_FILETIME":
    return _FILETIME(v & 0xFFFFFFFF, (v >> 32) & 0xFFFFFFFF)


def get_file_times(path: str) -> FileTimes | None:
    try:
        if IS_WINDOWS:
            h = _open_handle(path, _FILE_READ_ATTRIBUTES)
            try:
                c, a, m = _FILETIME(), _FILETIME(), _FILETIME()
                if not _k32.GetFileTime(h, ctypes.byref(c), ctypes.byref(a), ctypes.byref(m)):
                    raise ctypes.WinError(ctypes.get_last_error())
                return FileTimes(_ft_to_int(c), _ft_to_int(a), _ft_to_int(m))
            finally:
                _k32.CloseHandle(h)
        st = os.stat(path)
        return FileTimes(None, st.st_atime_ns, st.st_mtime_ns)
    except OSError:
        return None


def set_file_times(path: str, times: FileTimes) -> bool:
    try:
        if IS_WINDOWS:
            h = _open_handle(path, _FILE_WRITE_ATTRIBUTES)
            try:
                c = _int_to_ft(times.created) if times.created is not None else None
                a, m = _int_to_ft(times.accessed), _int_to_ft(times.modified)
                ok = _k32.SetFileTime(h, ctypes.byref(c) if c is not None else None,
                                      ctypes.byref(a), ctypes.byref(m))
                if not ok:
                    raise ctypes.WinError(ctypes.get_last_error())
            finally:
                _k32.CloseHandle(h)
        else:
            os.utime(path, ns=(times.accessed, times.modified))
        return True
    except OSError:
        return False


def neutral_file_times() -> FileTimes:
    if IS_WINDOWS:
        ticks = _EPOCH_AS_FILETIME + int(NEUTRAL_EPOCH) * 10_000_000
        return FileTimes(ticks, ticks, ticks)
    ns = int(NEUTRAL_EPOCH) * 1_000_000_000
    return FileTimes(None, ns, ns)


def reset_file_times(path: str) -> bool:
    return set_file_times(path, neutral_file_times())


# --------------------------------------------------------------------------
# Attributes (read-only etc.)
# --------------------------------------------------------------------------

def get_attributes(path: str) -> int | None:
    if not IS_WINDOWS:
        return None
    v = _k32.GetFileAttributesW(_win_long_path(path))
    return None if v == _INVALID_FILE_ATTRIBUTES else int(v)


def make_writable(path: str, attrs: int | None) -> None:
    if IS_WINDOWS and attrs is not None and attrs & _FILE_ATTRIBUTE_READONLY:
        _k32.SetFileAttributesW(_win_long_path(path), attrs & ~_FILE_ATTRIBUTE_READONLY)


def restore_attributes(path: str, attrs: int | None) -> None:
    if IS_WINDOWS and attrs is not None:
        # only restore user-settable bits (RO, hidden, system, archive, not-indexed)
        keep = attrs & (0x1 | 0x2 | 0x4 | 0x20 | 0x2000)
        _k32.SetFileAttributesW(_win_long_path(path), keep or 0x80)
