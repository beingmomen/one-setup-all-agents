r"""Create a Windows directory junction with `FSCTL_SET_REPARSE_POINT` (docs/decisions/0035).

A junction is an empty folder that carries a "mount point" reparse buffer. Writing that buffer
directly, instead of calling `_winapi.CreateJunction`, has one purpose: the target does not have
to exist, so a restore can put back a link whose target is gone. No administrator rights are
needed.

`fsops.create_junction` is the only caller, and it imports this module on Windows only. Nothing
at import time needs Windows.
"""

from __future__ import annotations

import contextlib
import ctypes
import functools
import ntpath
import os
import struct
from ctypes import wintypes

_GENERIC_WRITE = 0x40000000
_FILE_SHARE_ALL = 0x7  # read, write, delete: an indexer that has the new folder open is no error
_OPEN_EXISTING = 3
_FILE_FLAG_BACKUP_SEMANTICS = 0x02000000  # needed to open a folder
_FILE_FLAG_OPEN_REPARSE_POINT = 0x00200000
_FSCTL_SET_REPARSE_POINT = 0x000900A4
_IO_REPARSE_TAG_MOUNT_POINT = 0xA0000003
_MAXIMUM_REPARSE_DATA_BUFFER_SIZE = 16 * 1024
_INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value


@functools.cache
def _kernel32():
    dll = ctypes.WinDLL("kernel32", use_last_error=True)
    dll.CreateFileW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.LPVOID,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.HANDLE,
    ]
    dll.CreateFileW.restype = wintypes.HANDLE
    dll.DeviceIoControl.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        wintypes.LPVOID,
        wintypes.DWORD,
        wintypes.LPVOID,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
        wintypes.LPVOID,
    ]
    dll.DeviceIoControl.restype = wintypes.BOOL
    dll.CloseHandle.argtypes = [wintypes.HANDLE]
    dll.CloseHandle.restype = wintypes.BOOL
    return dll


def _last_error(path: str) -> OSError:
    error = ctypes.WinError(ctypes.get_last_error())
    error.filename = path
    return error


def reparse_buffer(target: str) -> bytes:
    r"""The REPARSE_DATA_BUFFER of a junction to `target`, laid out as Windows does.

    The substitute name is the NT path (`\??\C:\dir`), the print name the plain one (`C:\dir`).
    A junction can only point at an absolute path on a drive: anything else is an `OSError`.
    """
    plain = ntpath.normpath(target)
    drive, rest = ntpath.splitdrive(plain)
    if len(drive) != 2 or not rest.startswith("\\"):
        raise OSError(f"a junction needs an absolute target on a drive, not {target}")
    substitute = f"\\??\\{plain}".encode("utf-16-le", "surrogatepass")
    printed = plain.encode("utf-16-le", "surrogatepass")
    names = substitute + b"\0\0" + printed + b"\0\0"
    # tag, data length, reserved; then offset and length of each name; then the names
    if 8 + 8 + len(names) > _MAXIMUM_REPARSE_DATA_BUFFER_SIZE:
        raise OSError(f"the junction target is too long ({len(plain)} characters)")
    offsets = struct.pack("<4H", 0, len(substitute), len(substitute) + 2, len(printed))
    header = struct.pack("<IHH", _IO_REPARSE_TAG_MOUNT_POINT, len(offsets) + len(names), 0)
    return header + offsets + names


def _set_reparse_point(folder: str, data: bytes) -> None:
    kernel32 = _kernel32()
    handle = kernel32.CreateFileW(
        folder,
        _GENERIC_WRITE,
        _FILE_SHARE_ALL,
        None,
        _OPEN_EXISTING,
        _FILE_FLAG_BACKUP_SEMANTICS | _FILE_FLAG_OPEN_REPARSE_POINT,
        None,
    )
    if handle is None or handle == _INVALID_HANDLE_VALUE:
        raise _last_error(folder)
    try:
        returned = wintypes.DWORD()
        if not kernel32.DeviceIoControl(
            handle,
            _FSCTL_SET_REPARSE_POINT,
            data,
            len(data),
            None,
            0,
            ctypes.byref(returned),
            None,
        ):
            raise _last_error(folder)
    finally:
        kernel32.CloseHandle(handle)


def create(link: str, target: str) -> None:
    r"""Create the junction `link` -> `target`; `target` may be missing.

    `link` is an extended path (`\\?\C:\...`), so its length does not matter. If something is
    already there, `FileExistsError` is raised and it is not touched. If the reparse point cannot
    be set (for example on a file system without them) the new folder is removed again.
    """
    data = reparse_buffer(target)
    os.mkdir(link)
    try:
        _set_reparse_point(link, data)
    except BaseException:
        with contextlib.suppress(OSError):
            os.rmdir(link)
        raise
