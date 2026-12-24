"""Private permissions for the state directory on Windows (docs/decisions/0036).

The Windows counterpart of `chmod 0700`. Windows only: `fsops.ensure_private_dir` imports this
module there and nowhere else. Stdlib only (`ctypes`), and no administrator rights are needed for
a folder the user owns.

A private folder has a protected DACL (nothing is inherited from its parent) with exactly three
entries, each full control that files and folders created inside inherit: the user of this
process, SYSTEM and Administrators. They are identified by SID, because account names are
localized.

The security descriptor is read and written on one open handle at a time, as plain bytes. That
is deliberate: the higher-level `SetNamedSecurityInfo` also rewrites what the children inherit,
but keeps their explicit entries and skips children with a protected DACL, so it cannot be relied
on to close old backups. `make_private` visits the children itself instead.
"""

from __future__ import annotations

import ctypes
import os
import stat
import struct
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from ctypes import wintypes
from functools import lru_cache
from typing import NamedTuple

from .errors import StateDirError
from .fsops import os_path

# -- the Windows API ---------------------------------------------------------------------------

READ_CONTROL = 0x00020000
WRITE_DAC = 0x00040000
FILE_READ_ATTRIBUTES = 0x0080
FILE_ALL_ACCESS = 0x001F01FF
FILE_SHARE_ALL = 0x7  # read, write, delete: never get in the way of another process
OPEN_EXISTING = 3
FILE_FLAG_BACKUP_SEMANTICS = 0x02000000  # needed to open a folder
FILE_FLAG_OPEN_REPARSE_POINT = 0x00200000  # open a link itself, not its target
INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value
FILE_PERSISTENT_ACLS = 0x00000008
TOKEN_QUERY = 0x0008
TOKEN_USER = 1  # TOKEN_INFORMATION_CLASS.TokenUser
DACL_SECURITY_INFORMATION = 0x00000004
PROTECTED_DACL_SECURITY_INFORMATION = 0x80000000
ERROR_INSUFFICIENT_BUFFER = 122

SE_DACL_PRESENT = 0x0004
SE_DACL_PROTECTED = 0x1000
SE_SELF_RELATIVE = 0x8000
ACCESS_ALLOWED_ACE = 0x00
DENY_ACES = (0x01, 0x06, 0x0A, 0x0C)  # plain, object, callback, callback object
INHERIT_TO_FILES_AND_FOLDERS = 0x03  # OBJECT_INHERIT_ACE | CONTAINER_INHERIT_ACE

#: Set in the reparse tag of every link-like entry (symlink, junction, volume mount point), and
#: not in the tag of a file that is only stored differently (cloud placeholder, deduplicated).
NAME_SURROGATE = 0x20000000

_kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
_advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)


def _declare(dll, name: str, restype, *argtypes):
    function = getattr(dll, name)
    function.restype = restype
    function.argtypes = argtypes
    return function


_DWORD_P = ctypes.POINTER(wintypes.DWORD)

_CreateFile = _declare(
    _kernel32,
    "CreateFileW",
    wintypes.HANDLE,
    wintypes.LPCWSTR,
    wintypes.DWORD,
    wintypes.DWORD,
    wintypes.LPVOID,
    wintypes.DWORD,
    wintypes.DWORD,
    wintypes.HANDLE,
)
_CloseHandle = _declare(_kernel32, "CloseHandle", wintypes.BOOL, wintypes.HANDLE)
_GetCurrentProcess = _declare(_kernel32, "GetCurrentProcess", wintypes.HANDLE)
_GetVolumeInformationByHandle = _declare(
    _kernel32,
    "GetVolumeInformationByHandleW",
    wintypes.BOOL,
    wintypes.HANDLE,
    wintypes.LPWSTR,
    wintypes.DWORD,
    _DWORD_P,
    _DWORD_P,
    _DWORD_P,
    wintypes.LPWSTR,
    wintypes.DWORD,
)
_OpenProcessToken = _declare(
    _advapi32,
    "OpenProcessToken",
    wintypes.BOOL,
    wintypes.HANDLE,
    wintypes.DWORD,
    ctypes.POINTER(wintypes.HANDLE),
)
_GetTokenInformation = _declare(
    _advapi32,
    "GetTokenInformation",
    wintypes.BOOL,
    wintypes.HANDLE,
    ctypes.c_int,
    wintypes.LPVOID,
    wintypes.DWORD,
    _DWORD_P,
)
_GetLengthSid = _declare(_advapi32, "GetLengthSid", wintypes.DWORD, wintypes.LPVOID)
_GetKernelObjectSecurity = _declare(
    _advapi32,
    "GetKernelObjectSecurity",
    wintypes.BOOL,
    wintypes.HANDLE,
    wintypes.DWORD,
    wintypes.LPVOID,
    wintypes.DWORD,
    _DWORD_P,
)
_SetKernelObjectSecurity = _declare(
    _advapi32,
    "SetKernelObjectSecurity",
    wintypes.BOOL,
    wintypes.HANDLE,
    wintypes.DWORD,
    wintypes.LPVOID,
)


def _last_error() -> OSError:
    return ctypes.WinError(ctypes.get_last_error())


@contextmanager
def _open(path: str, access: int, *, follow: bool) -> Iterator[int]:
    """A handle on an existing file or folder. `follow=False` opens a link itself."""
    flags = FILE_FLAG_BACKUP_SEMANTICS | (0 if follow else FILE_FLAG_OPEN_REPARSE_POINT)
    handle = _CreateFile(os_path(path), access, FILE_SHARE_ALL, None, OPEN_EXISTING, flags, None)
    if handle == INVALID_HANDLE_VALUE:
        raise _last_error()
    try:
        yield handle
    finally:
        _CloseHandle(handle)


# -- who may have access -----------------------------------------------------------------------


def _nt_sid(*parts: int) -> bytes:
    """The bytes of the SID `S-1-5-<parts>`."""
    return struct.pack(f"<BB6s{len(parts)}I", 1, len(parts), b"\0\0\0\0\0\5", *parts)


SYSTEM_SID = _nt_sid(18)
ADMINISTRATORS_SID = _nt_sid(32, 544)


def _process_user_sid() -> bytes:
    token = wintypes.HANDLE()
    if not _OpenProcessToken(_GetCurrentProcess(), TOKEN_QUERY, ctypes.byref(token)):
        raise _last_error()
    try:
        size = wintypes.DWORD()
        _GetTokenInformation(token, TOKEN_USER, None, 0, ctypes.byref(size))
        buffer = ctypes.create_string_buffer(size.value)
        if not _GetTokenInformation(token, TOKEN_USER, buffer, size, ctypes.byref(size)):
            raise _last_error()
        # TOKEN_USER starts with a pointer to the SID, which lies in the same buffer
        sid = ctypes.c_void_p.from_buffer(buffer).value
        return ctypes.string_at(sid, _GetLengthSid(sid))
    finally:
        _CloseHandle(token)


@lru_cache(maxsize=1)
def _trusted() -> tuple[bytes, ...]:
    """The SIDs that keep access. Two, not three, when the process itself runs as SYSTEM."""
    return tuple(dict.fromkeys((_process_user_sid(), SYSTEM_SID, ADMINISTRATORS_SID)))


# -- security descriptors, as bytes ------------------------------------------------------------


class Ace(NamedTuple):
    type: int
    flags: int
    mask: int
    sid: bytes  # meaningless for the ACE types with extra fields; `_grants_others` skips those


class Dacl(NamedTuple):
    protected: bool
    aces: list[Ace] | None  # None: there is no DACL, so everyone has full control


def _private_aces(*, folder: bool) -> list[Ace]:
    flags = INHERIT_TO_FILES_AND_FOLDERS if folder else 0
    return [Ace(ACCESS_ALLOWED_ACE, flags, FILE_ALL_ACCESS, sid) for sid in _trusted()]


def _parse(descriptor: bytes) -> Dacl:
    """The DACL of a self-relative security descriptor."""
    _rev, _pad, control, _owner, _group, _sacl, start = struct.unpack_from("<BBHIIII", descriptor)
    protected = bool(control & SE_DACL_PROTECTED)
    if not control & SE_DACL_PRESENT or not start:
        return Dacl(protected, None)
    _rev, _pad, _size, count, _pad2 = struct.unpack_from("<BBHHH", descriptor, start)
    aces, offset = [], start + 8
    for _ in range(count):
        kind, flags, size, mask = struct.unpack_from("<BBHI", descriptor, offset)
        aces.append(Ace(kind, flags, mask, descriptor[offset + 8 : offset + size]))
        offset += size
    return Dacl(protected, aces)


def _build(aces: list[Ace]) -> bytes:
    """A self-relative security descriptor with a protected DACL and nothing else."""
    body = b"".join(
        struct.pack("<BBHI", a.type, a.flags, 8 + len(a.sid), a.mask) + a.sid for a in aces
    )
    acl = struct.pack("<BBHHH", 2, 0, 8 + len(body), len(aces), 0) + body
    control = SE_SELF_RELATIVE | SE_DACL_PRESENT | SE_DACL_PROTECTED
    return struct.pack("<BBHIIII", 1, 0, control, 0, 0, 0, 20) + acl


def _read_dacl(handle: int) -> Dacl:
    needed = wintypes.DWORD(1024)
    while True:
        buffer = ctypes.create_string_buffer(needed.value)
        if _GetKernelObjectSecurity(
            handle, DACL_SECURITY_INFORMATION, buffer, len(buffer), ctypes.byref(needed)
        ):
            return _parse(buffer.raw)
        if ctypes.get_last_error() != ERROR_INSUFFICIENT_BUFFER:
            raise _last_error()


def _write_dacl(handle: int, aces: list[Ace]) -> None:
    """Replace the DACL of this one object. Its children are not touched."""
    info = DACL_SECURITY_INFORMATION | PROTECTED_DACL_SECURITY_INFORMATION
    if not _SetKernelObjectSecurity(handle, info, _build(aces)):
        raise _last_error()


def _supports_acls(handle: int) -> bool:
    """False only when the file system says that it stores no ACLs (FAT32, exFAT)."""
    flags = wintypes.DWORD()
    if not _GetVolumeInformationByHandle(
        handle, None, 0, None, None, ctypes.byref(flags), None, 0
    ):
        return True  # unknown: try to set the ACL, and let the result decide
    return bool(flags.value & FILE_PERSISTENT_ACLS)


def _is_private_folder(dacl: Dacl) -> bool:
    """Exactly the DACL that `make_private` sets, in any order."""
    return (
        dacl.protected
        and dacl.aces is not None
        and sorted(dacl.aces) == sorted(_private_aces(folder=True))
    )


def _grants_others(dacl: Dacl) -> bool:
    """True when an entry may give access to anyone but the trusted three.

    An inherit-only entry counts (it reaches the files created later), and so does an entry of a
    type this module does not know.
    """
    if dacl.aces is None:
        return True
    return any(
        ace.type != ACCESS_ALLOWED_ACE or (ace.mask != 0 and ace.sid not in _trusted())
        for ace in dacl.aces
        if ace.type not in DENY_ACES
    )


# -- folders and what is in them ---------------------------------------------------------------


def _close_child(path: str, *, folder: bool) -> None:
    """Give one file or folder the private DACL if others have access to it now."""
    with _open(path, READ_CONTROL, follow=False) as handle:
        if not _grants_others(_read_dacl(handle)):
            return
    with _open(path, READ_CONTROL | WRITE_DAC, follow=False) as handle:
        _write_dacl(handle, _private_aces(folder=folder))
        if _grants_others(_read_dacl(handle)):
            raise PermissionError("the new permissions did not take effect")


def _close_children(
    folder: str, own: Callable[[str], bool] | None, failed: list[tuple[str, OSError]]
) -> None:
    """`_close_child` for everything below `folder`, except links and what they point at.

    A failure is noted in `failed` and the walk goes on, so as much as possible gets closed.
    """
    try:
        with os.scandir(os_path(folder)) as scan:
            entries = list(scan)
    except FileNotFoundError:
        return
    except OSError as exc:
        failed.append((folder, exc))
        return
    for entry in entries:
        if own is not None and not own(entry.name):
            continue
        try:
            info = entry.stat(follow_symlinks=False)
            if info.st_reparse_tag & NAME_SURROGATE:
                continue
            is_folder = bool(info.st_file_attributes & stat.FILE_ATTRIBUTE_DIRECTORY)
            _close_child(entry.path, folder=is_folder)
        except FileNotFoundError:
            continue  # removed by another process since the scan
        except OSError as exc:
            failed.append((entry.path, exc))
            continue
        if is_folder:
            _close_children(entry.path, None, failed)


def _describe(exc: OSError) -> str:
    code = getattr(exc, "winerror", None)
    return f"Windows error {code}" if code else str(exc)


def _refusal(path: str, exc: OSError) -> StateDirError:
    return StateDirError(
        f"cannot make the state folder private: the permissions of {path} could not be "
        f"corrected ({_describe(exc)}), and other accounts may have access to it. No backup was "
        "written. Correct the permissions, or name a folder that belongs to you with "
        "`--state-dir` or ALL_AGENTS_STATE_DIR, then run again"
    )


def make_private(path: str, own: Callable[[str], bool] | None = None) -> str | None:
    """Make the existing folder `path` private, with everything already in it.

    A folder that already has the right DACL costs one read and changes nothing. Otherwise the
    children are closed first and the folder itself last, so its DACL also records that the work
    is complete: an interrupted or partly failed run is repeated by the next one. `own` limits
    the direct children to the names it accepts.

    Returns None, or a warning for the user when the folder is usable but not protected as
    intended. Raises `StateDirError` when others may still have access.
    """
    try:
        with _open(path, READ_CONTROL | FILE_READ_ATTRIBUTES, follow=True) as handle:
            current = _read_dacl(handle)
            if _is_private_folder(current):
                return None
            if not _supports_acls(handle):
                return (
                    f"warning: the file system of {path} does not support permissions, so the "
                    "backups in this folder are not protected from other accounts"
                )
    except OSError as exc:
        raise _refusal(path, exc) from exc

    failed: list[tuple[str, OSError]] = []
    _close_children(path, own, failed)
    if failed:
        raise _refusal(*failed[0]) from failed[0][1]

    try:
        with _open(path, READ_CONTROL | WRITE_DAC, follow=True) as handle:
            _write_dacl(handle, _private_aces(folder=True))
            current = _read_dacl(handle)
            if not _is_private_folder(current):
                raise PermissionError("the new permissions did not take effect")
    except OSError as exc:
        if _grants_others(current):
            raise _refusal(path, exc) from exc
        return (
            f"warning: the permissions of {path} could not be set ({_describe(exc)}). Other "
            "accounts have no access to it now, but a change to its parent folder can give them "
            "access"
        )
    return None
