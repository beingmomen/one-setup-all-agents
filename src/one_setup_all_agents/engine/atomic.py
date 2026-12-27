"""Crash-safe file writes. Rules are in docs/decisions/0006-atomic-writes.md.

The rules this module implements:

- write to a temporary file in the same directory as the real target, flush and fsync,
  then os.replace; the temporary file is removed on any failure
- normally write through a symlink to the real file (a dangling symlink is an error).
  A pinned physical destination must still name a regular file or be absent
- preserve the existing file's permission bits; a new file gets the umask default,
  or 0600 when it is marked sensitive
- optionally refuse to write when the file changed since it was planned (expect_sha256)
- on Windows, retry os.replace briefly on PermissionError (antivirus, indexers)
- on POSIX, fsync the directory after the replace

Line endings and a UTF-8 BOM are part of the bytes: the caller builds `data` from the
existing file's bytes, so they are preserved there.
Not handled (documented limits): hard links are broken by the replace; ownership,
extended attributes and ACLs are not preserved.
"""

from __future__ import annotations

import hashlib
import os
import stat
import sys
import time
import uuid
from pathlib import Path

REPLACE_RETRIES = 5
REPLACE_BACKOFF = 0.05  # seconds, multiplied by the attempt number


class AtomicWriteError(OSError):
    """The write was refused or failed; the target is left as it was."""


class ChangedError(AtomicWriteError):
    """The target is not what the caller planned to replace."""


class _Unset:
    def __repr__(self):
        return "UNSET"


UNSET = _Unset()


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def resolve_target(path: Path) -> Path:
    """The real file a write to `path` replaces. Follows symlinks; a dangling link is an error."""
    path = Path(path)
    if path.is_symlink():
        real = Path(os.path.realpath(path))
        if not real.exists():
            raise AtomicWriteError(
                f"{path} is a symlink to a missing target; not writing through it"
            )
        if real.is_dir():
            raise AtomicWriteError(f"{path} is a symlink to a directory")
        return real
    return path


def _pinned_mode(target: Path) -> int | None:
    """Check the physical parent and inspect the leaf without following it (0041)."""
    try:
        parent = Path(os.path.realpath(target.parent, strict=True))
    except FileNotFoundError as exc:
        raise ChangedError(f"the parent of {target.name} disappeared since it was planned") from exc
    if parent != target.parent:
        raise ChangedError(f"the route to {target.name} changed since it was planned")
    try:
        mode = target.lstat().st_mode
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(mode):
        raise ChangedError(f"{target.name} is no longer a regular file")
    return stat.S_IMODE(mode)


def read_pinned(target: Path) -> bytes:
    """Read a pinned target already observed as a regular file."""
    try:
        return target.read_bytes()
    except FileNotFoundError as exc:
        raise ChangedError(f"{target.name} disappeared while checking its contents") from exc


def _checked_mode(target: Path, pinned: bool, expect_sha256: str | None | _Unset) -> int | None:
    if pinned:
        mode = _pinned_mode(target)
    else:
        mode = stat.S_IMODE(target.stat().st_mode) if target.exists() else None
    if expect_sha256 is not UNSET:
        current = None
        if mode is not None:
            current = _sha256(read_pinned(target) if pinned else target.read_bytes())
        if current != expect_sha256:
            raise ChangedError(f"{target.name} changed since it was planned; nothing written")
        # Reading and hashing can take time. Check the entry again after reading the bytes.
        if pinned and mode is not None and _pinned_mode(target) is None:
            raise ChangedError(f"{target.name} disappeared while checking its contents")
    return mode


def _replace(tmp: Path, target: Path, *, pinned: bool, expect_sha256: str | None | _Unset) -> None:
    attempts = REPLACE_RETRIES if sys.platform.startswith("win") else 1
    for attempt in range(1, attempts + 1):
        if pinned:
            # A link or new content can appear during fsync or a retry delay. The small
            # race between this check and os.replace remains (0006).
            _checked_mode(target, pinned, expect_sha256)
        try:
            os.replace(tmp, target)
            return
        except PermissionError:
            if attempt == attempts:
                raise
            time.sleep(REPLACE_BACKOFF * attempt)


def fsync_dir(directory: Path) -> None:
    """Make a rename in `directory` durable (POSIX; there is nothing to do on Windows)."""
    if sys.platform.startswith("win"):
        return
    try:
        fd = os.open(directory, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def atomic_write(
    path: Path,
    data: bytes,
    *,
    sensitive: bool = False,
    mode: int | None = None,
    expect_sha256: str | None | _Unset = UNSET,
    pinned: bool = False,
) -> None:
    """Write `data` to `path` atomically, following the rules in the module docstring.

    `expect_sha256`: when given, the target must currently hash to this value (None means
    "must not exist"); otherwise AtomicWriteError is raised and nothing is written.
    `pinned`: the caller already resolved the physical destination and created its parent.
    Refuse new links instead of resolving the destination again.
    """
    target = Path(path) if pinned else resolve_target(Path(path))
    if not pinned:
        target.parent.mkdir(parents=True, exist_ok=True)
    existing_mode = _checked_mode(target, pinned, expect_sha256)
    new_mode = (
        existing_mode
        if existing_mode is not None
        else (mode if mode is not None else (0o600 if sensitive else 0o666))
    )
    tmp = target.with_name(f".{target.name}.{os.getpid()}-{uuid.uuid4().hex[:8]}.tmp")
    try:
        fd = os.open(
            tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0), new_mode
        )
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        if not sys.platform.startswith("win"):
            if existing_mode is not None:
                os.chmod(tmp, existing_mode)
            elif mode is not None:
                os.chmod(tmp, mode)
        _replace(tmp, target, pinned=pinned, expect_sha256=expect_sha256)
    except BaseException:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise
    fsync_dir(target.parent)
