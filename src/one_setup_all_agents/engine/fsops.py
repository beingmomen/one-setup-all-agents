"""The non-atomic file-system operations of the engine, all in one place.

Every write of file CONTENT goes through `engine/atomic.py` (docs/decisions/0006). Three things
have no atomic-write equivalent and live here and nowhere else:

- directory creation and removal (including the private state directories of 0002 and 0036)
- links: a Windows directory junction (no administrator rights), a symlink elsewhere, and their
  removal (docs/decisions/0007, 0010, 0035)
- copied trees: the copy-plus-marker fallback of 0007, with a tree hash and a marker file

Nothing in here decides policy (ownership, what may be replaced): `links.py` and `apply.py` do.
"""

from __future__ import annotations

import errno
import hashlib
import json
import os
import shutil
import stat
import sys
import tempfile
import time
import unicodedata
import uuid
from collections.abc import Callable
from pathlib import Path

from .._core.fsutil import is_junction
from .atomic import ChangedError, atomic_write, fsync_dir
from .errors import BackupError

IS_WINDOWS = sys.platform.startswith("win")

#: The marker file inside a folder that all-agents copied (docs/decisions/0007, 0010).
MARKER_NAME = ".all-agents-copy.json"
MARKER_FORMAT = "one-setup-all-agents/copy-marker"
MARKER_VERSION = 1

#: Cost guard for copied trees (docs/decisions/0010): a tree is hashed in full and, as a
#: before-state, copied in full. A skill folder is small; anything above these is refused up
#: front instead of making apply slow or filling the disk.
MAX_TREE_BYTES = 64 * 1024 * 1024
MAX_TREE_FILES = 5000

_TMP_PREFIX = ".all-agents-tmp-"

#: From this length a Windows path is used in its extended form (the limit for a folder is 248).
_LONG_PATH = 240


# -- paths -------------------------------------------------------------------------------------


def _extended(path: str | Path) -> str:
    r"""The `\\?\` form of a Windows path, which has no 260-character limit."""
    text = os.path.abspath(path)
    if text.startswith("\\\\?\\"):
        return text
    if text.startswith("\\\\"):
        return "\\\\?\\UNC\\" + text[2:]
    return "\\\\?\\" + text


def os_path(path: str | Path) -> str:
    """`path` as text for an OS call. On Windows a long path is given in its extended form."""
    text = str(path)
    if IS_WINDOWS and len(os.path.abspath(text)) >= _LONG_PATH:
        return _extended(text)
    return text


# -- directories -------------------------------------------------------------------------------


def ensure_private_dir(path: Path, *, own: Callable[[str], bool] | None = None) -> str | None:
    """Create `path` (and parents) and make it private to the user.

    POSIX: mode `0700` (docs/decisions/0002). Windows: a protected ACL (docs/decisions/0036),
    which also closes what is already in the folder; `own` limits that to the direct children
    whose name it accepts. Returns a warning when Windows cannot protect the folder, else None.
    """
    path = Path(path)
    path.mkdir(parents=True, exist_ok=True)
    if IS_WINDOWS:
        from . import winacl  # Windows only

        return winacl.make_private(str(path), own)
    os.chmod(path, 0o700)
    return None


def missing_ancestors(path: Path) -> list[Path]:
    """The folders above `path` that do not exist yet, deepest first."""
    missing = []
    for parent in Path(path).parents:
        if os.path.exists(os_path(parent)):
            break
        missing.append(parent)
    return missing


def make_dirs(directory: Path) -> None:
    os.makedirs(os_path(directory), exist_ok=True)


def make_pinned_dir(directory: Path) -> bool:
    """Create one physical directory. Return False if another writer made it first."""
    try:
        os.mkdir(os_path(directory))
    except FileExistsError as exc:
        if link_kind(directory) != "dir":
            raise ChangedError(f"{directory.name} is no longer a real directory") from exc
        return False
    return True


def check_pinned(path: Path, *, directory: bool = False) -> None:
    """A recorded physical path may be missing, but no component may now be a link (0041)."""
    if not path.is_absolute() or ".." in path.parts:
        raise BackupError("invalid pinned path in the journal")
    for part in (*reversed(path.parents), path):
        try:
            mode = os.lstat(os_path(part)).st_mode
        except FileNotFoundError:
            return  # an absent suffix cannot redirect a restore
        except OSError as exc:
            raise BackupError(f"cannot check the physical path {part}") from exc
        expected = stat.S_ISDIR if directory or part != path else stat.S_ISREG
        if not expected(mode) or is_junction(os_path(part)):
            raise BackupError(f"{part} changed. Restore the original physical path and retry")


def unlink_pinned(path: Path) -> None:
    """Remove only a regular file at its recorded physical location, if still present."""
    check_pinned(path)
    try:
        os.unlink(os_path(path))
    except FileNotFoundError:
        pass


def remove_empty_dirs(dirs: list[Path], *, pinned: bool = False) -> None:
    """Remove each folder if it is empty (deepest first); a folder with content is left alone."""
    for directory in dirs:
        if pinned:
            check_pinned(directory, directory=True)
        try:
            os.rmdir(os_path(directory))
        except OSError:
            pass


# -- link inspection ---------------------------------------------------------------------------


def link_kind(path: Path) -> str:
    """'absent', 'symlink', 'junction', 'dir' (a real folder), 'file' or 'other'."""
    text = os_path(path)
    if os.path.islink(text):
        return "symlink"
    if is_junction(text):
        return "junction"
    if not os.path.lexists(text):
        return "absent"
    if os.path.isdir(text):
        return "dir"
    if os.path.isfile(text):
        return "file"
    return "other"


def _strip_win_prefix(text: str) -> str:
    for prefix in ("\\\\?\\UNC\\", "\\\\?\\", "\\??\\"):
        if text.startswith(prefix):
            rest = text[len(prefix) :]
            return ("\\\\" + rest) if prefix.endswith("UNC\\") else rest
    return text


def read_link(path: Path) -> str:
    """Where a symlink or junction points, as stored (the Windows `\\\\?\\` prefix is removed)."""
    return _strip_win_prefix(os.readlink(os_path(path)))


def is_dir_symlink(path: Path) -> bool:
    """True for a symlink to a folder. On Windows the link itself says so, target or no target;
    elsewhere only an existing target can tell."""
    text = os_path(path)
    if IS_WINDOWS:
        return bool(os.lstat(text).st_file_attributes & stat.FILE_ATTRIBUTE_DIRECTORY)
    return os.path.isdir(text)


def resolved(path: str | Path) -> str:
    """The place `path` names, with links followed, in the form `same_target` compares."""
    real = os.path.realpath(_strip_win_prefix(str(path)))
    # Windows already answers with the names as they are on disk; macOS keeps them as given
    return os.path.normcase(real) if IS_WINDOWS else _one_name(real)


def same_target(a: str | Path, b: str | Path) -> bool:
    """True when two link targets name the same place (case, `..`, drive prefix, symlinks)."""
    a, b = _strip_win_prefix(str(a)), _strip_win_prefix(str(b))
    norm = lambda p: os.path.normcase(os.path.normpath(os.path.abspath(p)))  # noqa: E731
    return norm(a) == norm(b) or resolved(a) == resolved(b)


def same_link_target(a: str, b: str) -> bool:
    """True when two recorded link targets name the same entry, without following that entry.

    A link to `C` and a link to what `C` leads to are two different links: replacing the one by the
    other is a write, and an undo has to put back the one that was there.
    """
    a, b = _strip_win_prefix(str(a)), _strip_win_prefix(str(b))
    if os.path.isabs(a) != os.path.isabs(b):
        return False
    a, b = os.path.normpath(a), os.path.normpath(b)  # a trailing separator repeats no part
    if os.path.isabs(a):
        return entry_key(a) == entry_key(b)
    return os.path.normcase(a) == os.path.normcase(b) if IS_WINDOWS else a == b


def _other_case(name: str) -> str:
    return "".join(c.swapcase() if c.isascii() else c for c in name)


def _one_spelling(name: str, *, ignore_case: bool) -> str:
    """`name` in the spelling that all names of the same entry share."""
    if IS_WINDOWS:
        return os.path.normcase(name) if ignore_case else name
    if ignore_case or sys.platform == "darwin":  # macOS also ignores how accents are composed
        name = unicodedata.normalize("NFD", name)
    return name.casefold() if ignore_case else name


def entry_key(path: str | Path, known: dict | None = None) -> str:
    """The identity of the named entry at `path`: `realpath(parent)/name` (docs/decisions/0027).

    Two paths with one key are one place on disk, also when a parent folder is a link. The entry
    itself is not followed, and nothing has to exist.

    `known` keeps what the file system said, for a caller that asks about many paths in one look.
    """
    if known is not None and (found := known.get(("key", str(path)))) is not None:
        return found
    text = _strip_win_prefix(str(path))
    parent = os.path.dirname(text)
    folder = None if known is None else known.get(("folder", parent))
    if folder is None:
        folder = _strip_win_prefix(os.path.realpath(parent))
    key = _one_name(os.path.join(folder, os.path.basename(os.path.abspath(text))), known)
    if known is not None:
        known["folder", parent], known["key", str(path)] = folder, key
    return key


def _one_name(path: str, known: dict | None = None) -> str:
    """The absolute `path` in the spelling that all names of the same place share.

    Whether case counts is asked from the file system, by looking up each existing name in its
    other case; a name that does not exist follows the rule of the folders above it.
    """
    drive, rest = os.path.splitdrive(path)
    here = drive + os.sep
    parts = [os.path.normcase(drive)]
    ignore_case = IS_WINDOWS or sys.platform == "darwin"
    for name in filter(None, rest.split(os.sep)):
        seen = None if known is None else known.get((here, name))
        if seen is None:
            other = _other_case(name)
            if other != name:
                try:
                    found = os.lstat(os_path(os.path.join(here, name)))
                except (OSError, ValueError):
                    pass
                else:
                    ignore_case = _is_entry(os.path.join(here, other), found)
            spelled = _one_spelling(name, ignore_case=ignore_case)
            if known is not None:
                known[here, name] = spelled, ignore_case
        else:
            spelled, ignore_case = seen
        parts.append(spelled)
        here = os.path.join(here, name)
    return os.sep.join(parts)


def _is_entry(path: str, found: os.stat_result) -> bool:
    try:
        return os.path.samestat(os.lstat(os_path(path)), found)
    except OSError:
        return False


def native_link_kind() -> str:
    """The kind of directory link this OS gets: a junction on Windows, a symlink elsewhere."""
    return "junction" if IS_WINDOWS else "symlink"


# -- link creation and removal -----------------------------------------------------------------


def create_junction(link: Path, target: str | Path) -> None:
    """Create a Windows directory junction `link` -> `target`. No administrator rights needed.

    The target does not have to exist (docs/decisions/0035): only a restore may rely on that. A
    new link is made with `create_dir_link`, which insists on an existing folder.
    """
    if not IS_WINDOWS:
        raise OSError("junctions exist on Windows only")
    from . import junction

    junction.create(_extended(link), _strip_win_prefix(str(target)))


def create_dir_link(link: Path, target: Path) -> None:
    """Make `link` a directory link to the existing folder `target` (junction or symlink)."""
    link, target = Path(os.path.abspath(link)), Path(os.path.abspath(target))
    if not os.path.isdir(os_path(target)):
        raise FileNotFoundError(errno.ENOENT, "the link target is not a folder", str(target))
    if IS_WINDOWS:
        create_junction(link, target)
    else:
        os.symlink(target, link, target_is_directory=True)


def create_symlink(link: Path, target: str, *, directory: bool) -> None:
    """Re-create a symlink exactly as it was recorded (`target` is used verbatim)."""
    os.symlink(target, os_path(link), target_is_directory=directory)


def can_create_symlinks() -> bool:
    """May this process create a symlink? Windows needs a privilege or developer mode for it.

    Found out by making one in a temporary folder that is removed again.
    """
    try:
        with tempfile.TemporaryDirectory(prefix="all-agents-") as folder:
            probe = os.path.join(folder, "probe")
            os.symlink(folder, probe, target_is_directory=True)
            remove_link(Path(probe))
    except OSError:
        return False
    return True


def recreate_problem(path: Path) -> str | None:
    """Why the link at `path` could not be made again once it is removed; None when it could.

    Anything else than a link has a backup with its content, so it is never a problem here.
    """
    kind = link_kind(path)
    if kind == "junction":
        from . import junction

        try:
            junction.reparse_buffer(read_link(path))
        except OSError as exc:
            return str(exc)
    elif kind == "symlink" and IS_WINDOWS and not can_create_symlinks():
        return "it is a symlink, and this account may not create symlinks (Windows developer mode)"
    return None


def remove_link(path: Path) -> None:
    """Remove a symlink or junction itself, never the folder it points at."""
    kind = link_kind(path)
    if kind == "junction":
        os.rmdir(os_path(path))
    elif kind == "symlink":
        if IS_WINDOWS and is_dir_symlink(path):
            os.rmdir(os_path(path))  # a directory symlink is removed like a folder on Windows
        else:
            os.unlink(os_path(path))
    else:
        raise BackupError(f"{path} is not a link; refusing to remove it")


# -- copied trees ------------------------------------------------------------------------------


def _is_link_entry(entry: os.DirEntry) -> bool:
    return entry.is_symlink() or is_junction(entry.path)


def tree_hash(root: Path) -> str:
    """A hash of a folder's content: every folder and file name (sorted) and every file's bytes.

    The marker file at the top is not part of it. File modes are not part of it (a copied tree
    is compared by content). A link inside the tree is refused, and so is a tree above
    `MAX_TREE_FILES` or `MAX_TREE_BYTES`: the cost guard of docs/decisions/0010.
    """
    digest = hashlib.sha256()
    totals = {"files": 0, "bytes": 0}

    def walk(directory: str, prefix: str) -> None:
        with os.scandir(directory) as scan:
            entries = sorted(scan, key=lambda e: e.name)
        for entry in entries:
            rel = f"{prefix}{entry.name}"
            if rel == MARKER_NAME:
                continue
            if _is_link_entry(entry):
                raise BackupError(f"{entry.path} is a link inside a copied tree; not supported")
            if entry.is_dir(follow_symlinks=False):
                digest.update(f"D {rel}\n".encode())
                walk(entry.path, f"{rel}/")
                continue
            size, inner = 0, hashlib.sha256()
            with open(entry.path, "rb") as handle:
                for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                    size += len(chunk)
                    totals["bytes"] += len(chunk)
                    if totals["bytes"] > MAX_TREE_BYTES:
                        raise BackupError(f"{root} is larger than {MAX_TREE_BYTES} bytes")
                    inner.update(chunk)
            totals["files"] += 1
            if totals["files"] > MAX_TREE_FILES:
                raise BackupError(f"{root} has more than {MAX_TREE_FILES} files")
            digest.update(f"F {rel} {size} {inner.hexdigest()}\n".encode())

    walk(str(root), "")
    return digest.hexdigest()


def tree_modes(root: Path) -> dict[str, int]:
    """POSIX permission bits of every file in a tree, by relative path. Empty on Windows."""
    if IS_WINDOWS:
        return {}
    modes: dict[str, int] = {}
    base = Path(root)
    for current, _dirs, files in os.walk(base):
        for name in files:
            full = Path(current) / name
            modes[full.relative_to(base).as_posix()] = os.stat(full).st_mode & 0o7777
    return modes


def apply_tree_modes(root: Path, modes: dict[str, int]) -> None:
    for rel, mode in modes.items():
        target = Path(root) / rel
        if target.is_file():
            os.chmod(target, mode)


def copy_tree(src: Path, dest: Path, *, private: bool = False) -> None:
    """Copy a folder to a path that does not exist. `private`: folders 0700, files 0600 on POSIX.

    On Windows a private copy gets its ACL by inheritance from the folder it is made in. Mode
    0700 is not used there: newer Python versions turn it into an ACL for the *owner* of the
    folder, which is not the user when an elevated process made it (docs/decisions/0036).
    A link inside the source is refused (see `tree_hash`).
    """
    os.mkdir(dest, 0o700 if private and not IS_WINDOWS else 0o777)
    with os.scandir(src) as scan:
        entries = sorted(scan, key=lambda e: e.name)
    for entry in entries:
        if _is_link_entry(entry):
            raise BackupError(f"{entry.path} is a link inside a copied tree; not supported")
        target = Path(dest) / entry.name
        if entry.is_dir(follow_symlinks=False):
            copy_tree(Path(entry.path), target, private=private)
            continue
        shutil.copyfile(entry.path, target)
        if private:
            if not IS_WINDOWS:
                os.chmod(target, 0o600)
        else:
            shutil.copymode(entry.path, target)


def _rmtree_onerror(func, path, _exc) -> None:
    os.chmod(path, 0o700)  # a read-only file blocks removal on Windows
    func(path)


def remove_tree(path: Path) -> None:
    """Remove a folder and everything in it."""
    if sys.version_info >= (3, 12):
        shutil.rmtree(path, onexc=lambda func, p, exc: _rmtree_onerror(func, p, exc))
    else:
        shutil.rmtree(path, onerror=_rmtree_onerror)


def rename_entry(src: Path, dest: Path, *, replace: bool = False, pinned: bool = False) -> None:
    """Rename a file, folder or link, with the short Windows retry of 0006.

    `dest` must not exist, unless `replace` is set: then a file (or, on POSIX, a link) that is
    there is replaced in one step.
    """
    rename = os.replace if replace else os.rename
    attempts = 5 if IS_WINDOWS else 1
    for attempt in range(1, attempts + 1):
        if pinned:
            check_pinned(src)
            check_pinned(dest)
        try:
            rename(os_path(src), os_path(dest))
            break
        except PermissionError:
            if attempt == attempts:
                raise
            time.sleep(0.05 * attempt)
    fsync_dir(Path(dest).parent)


def temp_sibling(path: Path) -> Path:
    """A not-yet-existing path next to `path`, so a rename into place stays on one filesystem."""
    return Path(path).with_name(f"{_TMP_PREFIX}{Path(path).name}-{uuid.uuid4().hex[:8]}")


def swap_siblings(path: Path, op_id: str) -> tuple[Path, Path]:
    """The two names next to `path` that a restore for operation `op_id` uses: (staged, aside).

    `staged` holds a new entry that is being built, or an old one that is being dropped: it can
    always be deleted. `aside` holds the whole entry that was at `path`. The names depend only on
    the operation and the path, so a later run finds what a killed one left.
    """
    name = Path(path).name
    key = hashlib.sha256(os.fsencode(f"{op_id}/{name}")).hexdigest()[:12]
    base = f"{_TMP_PREFIX}{name[:40]}-{key}"
    return Path(path).with_name(f"{base}.new"), Path(path).with_name(f"{base}.old")


def remove_entry(path: Path) -> None:
    """Remove whatever is at `path`, one of the engine's own temporary names; nothing is fine."""
    kind = link_kind(path)
    if kind == "absent":
        return
    if kind in ("symlink", "junction"):
        remove_link(path)
    elif kind == "dir":
        remove_tree(Path(os_path(path)))
    else:
        if IS_WINDOWS:
            os.chmod(os_path(path), 0o600)  # a read-only file cannot be removed on Windows
        os.unlink(os_path(path))


def marker_bytes(source: Path, digest: str) -> bytes:
    doc = {
        "format": MARKER_FORMAT,
        "version": MARKER_VERSION,
        "source": str(source),
        "tree_sha256": digest,
    }
    return (json.dumps(doc, indent=2) + "\n").encode("utf-8")


def read_marker(directory: Path) -> dict | None:
    """The marker of a copied folder, or None when the folder has no valid marker."""
    try:
        doc = json.loads((Path(directory) / MARKER_NAME).read_text("utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(doc, dict) or doc.get("format") != MARKER_FORMAT:
        return None
    if not isinstance(doc.get("tree_sha256"), str):
        return None
    return {"source": str(doc.get("source", "")), "tree_sha256": doc["tree_sha256"]}


def make_marked_copy(src: Path, dest: Path) -> str:
    """Copy folder `src` to the absent path `dest` with a marker; return the tree hash.

    The copy is built beside `dest` and renamed into place, so `dest` is either absent or whole.
    """
    digest = tree_hash(src)
    tmp = temp_sibling(dest)
    try:
        copy_tree(src, tmp)
        if tree_hash(tmp) != digest:
            raise BackupError(f"{src} changed while it was being copied")
        atomic_write(tmp / MARKER_NAME, marker_bytes(Path(src), digest))
        rename_entry(tmp, dest)
    except BaseException:
        if os.path.lexists(tmp):
            remove_tree(tmp)
        raise
    return digest
