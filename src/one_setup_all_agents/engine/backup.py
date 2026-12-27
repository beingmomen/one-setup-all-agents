"""Capture and restore the state of a path.

Layout and format are in docs/decisions/0005-journal-backup-ledger.md. A path is described as
one of these states (a dict with a `state` key, stored as `before` and `after` in the journal):

    {"state": "absent"}
    {"state": "file", "sha256", "mode"}                      (+ "backup" in a before-state)
    {"state": "symlink", "target"}
    {"state": "dir_link", "kind": "junction" | "symlink", "target"}
    {"state": "copy_tree", "tree_sha256", "marker": {...}}   (+ "backup", "modes" in a before-state)

`capture` records the state of a path and, for a file or a copied tree, writes its content into
the operation's `files/NNNN` payload (fsynced, `0600` in a `0700` folder on POSIX). `restore`
puts a path back to a recorded state. Backup contents are never printed: errors name the path
and the problem only.

A restore never loses what is at the path (docs/decisions/0035): the wanted entry is built and
checked next to the path first, and a failure puts the current entry back.

A real folder that all-agents did not create (no copy marker) has no state: `describe` raises
`BackupError`, and the engine never replaces or deletes it (docs/decisions/0007).
"""

from __future__ import annotations

import contextlib
import hashlib
import os
import stat
from pathlib import Path

from . import fsops
from .atomic import atomic_write
from .errors import BackupError
from .journal import op_dir

BACKUP_DIR = "files"


class FileChangedError(BackupError):
    """A regular file changed or disappeared while being described or captured."""


@contextlib.contextmanager
def _reading_file(path: Path):
    """Only disappearance of the observed file is drift. Payload storage errors propagate."""
    try:
        yield
    except FileNotFoundError as exc:
        raise FileChangedError(f"{path.name} disappeared while it was being read") from exc


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def backup_ref(slot: int) -> str:
    """The journal's reference to a payload: `files/0001` (relative to the operation folder)."""
    return f"{BACKUP_DIR}/{slot:04d}"


def payload_path(state_dir: Path, op_id: str, ref: str) -> Path:
    return op_dir(state_dir, op_id) / ref


def describe(path: Path) -> dict:
    """The current state of `path`, without writing anything."""
    path = Path(path)
    kind = fsops.link_kind(path)
    if kind == "absent":
        return {"state": "absent"}
    if kind in ("symlink", "junction"):
        target = fsops.read_link(path)
        if kind == "junction":
            return {"state": "dir_link", "kind": "junction", "target": target}
        if fsops.is_dir_symlink(path):
            return {"state": "dir_link", "kind": "symlink", "target": target}
        return {"state": "symlink", "target": target}
    real = Path(fsops.os_path(path))
    if kind == "file":
        with _reading_file(real):
            data = real.read_bytes()
            mode = stat.S_IMODE(os.stat(real).st_mode)
        return {"state": "file", "sha256": _sha256(data), "mode": mode}
    if kind == "dir":
        marker = fsops.read_marker(real)
        if marker is None:
            raise BackupError(
                f"{path} is a real folder that all-agents did not create (no copy marker); "
                "it is never replaced or removed"
            )
        return {"state": "copy_tree", "tree_sha256": fsops.tree_hash(real), "marker": marker}
    raise BackupError(f"{path} is not a regular file, folder or link")


def _is_symlink(state: dict) -> bool:
    return state["state"] == "symlink" or state.get("kind") == "symlink"


def states_match(a: dict | None, b: dict | None) -> bool:
    """True when two recorded states describe the same thing.

    A file's permission bits are compared on POSIX only, and only when both states know them.
    A POSIX symlink does not say whether it is meant for a folder, so `dir_link` becomes `symlink`
    there when the target disappears; the two match when they point at the same entry. Link targets
    are not followed (`fsops.same_link_target`).
    """
    if a is None or b is None:
        return a is b
    if not fsops.IS_WINDOWS and _is_symlink(a) and _is_symlink(b):
        return fsops.same_link_target(a["target"], b["target"])
    if a["state"] != b["state"]:
        return False
    state = a["state"]
    if state == "absent":
        return True
    if state == "file":
        if a["sha256"] != b["sha256"]:
            return False
        modes = (a.get("mode"), b.get("mode"))
        return fsops.IS_WINDOWS or None in modes or modes[0] == modes[1]
    if state == "symlink":
        return fsops.same_link_target(a["target"], b["target"])
    if state == "dir_link":
        return a["kind"] == b["kind"] and fsops.same_link_target(a["target"], b["target"])
    if state == "copy_tree":
        # the marker is part of the copy: it says which folder the copy is of
        return a["tree_sha256"] == b["tree_sha256"] and a["marker"] == b["marker"]
    raise BackupError(f"unknown state {state!r}")


def capture(
    state_dir: Path, op_id: str, path: Path, slot: int, *, current: dict | None = None
) -> dict:
    """Record the state of `path` for operation `op_id`; return it as a journal `before` state.

    For a file or a copied tree the content is also written to the payload `files/<slot>`.
    `current` can pass a state the caller just read with `describe`, to avoid hashing twice.
    """
    path = Path(path)
    state = dict(describe(path) if current is None else current)
    if state["state"] == "file":
        with _reading_file(path):
            data = path.read_bytes()
        if _sha256(data) != state["sha256"]:
            raise FileChangedError(f"{path.name} changed while it was being backed up")
        ref = backup_ref(slot)
        target = payload_path(state_dir, op_id, ref)
        fsops.ensure_private_dir(target.parent)
        atomic_write(target, data, sensitive=True)
        state["backup"] = ref
    elif state["state"] == "copy_tree":
        ref = backup_ref(slot)
        target = payload_path(state_dir, op_id, ref)
        fsops.ensure_private_dir(target.parent)
        fsops.copy_tree(path, target, private=True)
        if fsops.tree_hash(target) != state["tree_sha256"]:
            raise BackupError(f"{path.name} changed while it was being backed up")
        state["backup"] = ref
        state["modes"] = fsops.tree_modes(path)
    return state


def _matches(path: Path, state: dict) -> bool:
    try:
        return states_match(describe(path), state)
    except BackupError:
        return False


def _payload(state_dir: Path, op_id: str, path: Path, state: dict) -> Path:
    """The payload that `state` refers to, checked to be there and undamaged."""
    payload = payload_path(state_dir, op_id, state["backup"])
    kind = fsops.link_kind(payload)
    if kind == "absent":
        raise BackupError(f"the backup of {path.name} is missing; not restoring it")
    if state["state"] == "file":
        intact = kind == "file" and _sha256(payload.read_bytes()) == state["sha256"]
    else:
        intact = kind == "dir" and _matches(payload, state)
    if not intact:
        raise BackupError(f"the backup of {path.name} is damaged; not restoring it")
    return payload


def _build(staged: Path, state: dict, payload: Path | None, *, pinned: bool = False) -> None:
    """Make the entry that `state` describes at the absent path `staged`."""
    wanted = state["state"]
    if not pinned:
        staged = Path(fsops.os_path(staged))
    if wanted == "file":
        mode = state.get("mode")
        atomic_write(
            staged,
            payload.read_bytes(),
            sensitive=mode is not None and (mode & 0o077) == 0,
            mode=None if fsops.IS_WINDOWS else mode,
            pinned=pinned,
        )
    elif wanted == "copy_tree":
        fsops.copy_tree(payload, staged)
        fsops.apply_tree_modes(staged, state.get("modes", {}))
    elif state.get("kind") == "junction":
        fsops.create_junction(staged, state["target"])
    else:
        fsops.create_symlink(staged, state["target"], directory=wanted == "dir_link")


def _replaced_in_one_step(current: dict, state: dict) -> bool:
    """True when one rename can put the new entry over the current one, with no moment without
    either. Windows can do that for files only, and no OS can do it for a real folder."""
    kinds = {"file"} if fsops.IS_WINDOWS else {"file", "symlink", "dir_link"}
    return current["state"] in kinds and state["state"] in kinds


def _unlink(path: Path, current: dict) -> None:
    if current["state"] == "file":
        os.unlink(fsops.os_path(path))
    else:
        fsops.remove_link(path)


def _drop(staged: Path, aside: Path) -> None:
    """Delete the entry at `aside`. It takes the `staged` name first, so that `aside` is always
    whole: a run killed half way through a folder leaves the rest under the disposable name."""
    fsops.remove_entry(staged)
    fsops.rename_entry(aside, staged)
    fsops.remove_entry(staged)


def settle(op_id: str, path: Path, state: dict, *, pinned: bool = False) -> None:
    """Clear up after a `restore` of `path` to `state` that was killed half way.

    Either the wanted entry was already in place, and the old one is dropped, or the old one is
    put back. Does nothing when there was no such restore.
    """
    path = Path(path)
    staged, aside = fsops.swap_siblings(path, op_id)
    if pinned:
        # A pinned restore replaces a regular file in one step. It never moves anything aside.
        fsops.check_pinned(path)
        fsops.unlink_pinned(staged)
        return
    if fsops.link_kind(aside) != "absent":
        if _matches(path, state):
            _drop(staged, aside)
        elif fsops.link_kind(path) == "absent":
            fsops.rename_entry(aside, path)
        else:
            raise BackupError(
                f"{path} was created after a restore of it was interrupted; the entry it had "
                f"before is kept at {aside}. Move one of the two away, then run undo again"
            )
    fsops.remove_entry(staged)


def _put_back(path: Path, staged: Path, aside: Path) -> None:
    """Undo a swap that failed: the entry at `aside` returns to `path`."""
    if fsops.link_kind(aside) != "absent":
        try:
            if fsops.link_kind(path) != "absent" and fsops.link_kind(staged) == "absent":
                fsops.rename_entry(path, staged)
            if fsops.link_kind(path) != "absent":
                raise FileExistsError(f"something else is at {path}")
            fsops.rename_entry(aside, path)
        except OSError as exc:
            raise BackupError(
                f"restoring {path.name} failed and the entry it had could not be put back: "
                f"{exc}. The entry is kept at {aside}"
            ) from exc
    with contextlib.suppress(OSError):  # disposable; the next run clears it
        fsops.remove_entry(staged)


def _check(path: Path, state: dict, name: str) -> None:
    if not states_match(describe(path), state):
        raise BackupError(f"restoring {name} did not produce the recorded state")


def _restore_pinned(path: Path, staged: Path, state: dict, payload: Path | None) -> None:
    """Restore a composed edit without switching to the general link and directory swap."""
    if state["state"] == "absent":
        fsops.unlink_pinned(path)
    else:
        created = []
        try:
            for directory in reversed(fsops.missing_ancestors(path)):
                fsops.check_pinned(directory, directory=True)
                if fsops.make_pinned_dir(directory):
                    created.insert(0, directory)
            _build(staged, state, payload, pinned=True)
            _check(staged, state, path.name)
            fsops.rename_entry(staged, path, replace=True, pinned=True)
        except BaseException:
            fsops.unlink_pinned(staged)
            fsops.remove_empty_dirs(created, pinned=True)
            raise
    fsops.check_pinned(path)
    _check(path, state, path.name)


def restore(
    state_dir: Path, op_id: str, path: Path, state: dict, *, pinned: bool = False
) -> None:
    """Put `path` back to the recorded `state`, then check that it really is.

    Whatever is at the path now is replaced, except a real folder without a marker (refused).
    If anything fails, the entry that was there is still there or is put back. A process killed
    half way is handled by `settle`.
    """
    path = Path(path)
    wanted = state["state"]
    if wanted not in ("absent", "file", "symlink", "dir_link", "copy_tree"):
        raise BackupError(f"unknown state {wanted!r}")
    if state.get("kind") == "junction" and not fsops.IS_WINDOWS:
        raise BackupError(f"{path.name} was a junction; junctions exist on Windows only")
    if pinned and wanted not in ("absent", "file"):
        raise BackupError(f"{path.name} has an invalid pinned before-state")
    settle(op_id, path, state, pinned=pinned)
    current = describe(path)
    if states_match(current, state):
        return
    payload = None
    if wanted in ("file", "copy_tree"):
        payload = _payload(state_dir, op_id, path, state)
    staged, aside = fsops.swap_siblings(path, op_id)
    if pinned:
        _restore_pinned(path, staged, state, payload)
        return
    new_dirs = [] if wanted == "absent" else fsops.missing_ancestors(path)
    try:
        if wanted != "absent":
            fsops.make_dirs(path.parent)
            _build(staged, state, payload)
            _check(staged, state, path.name)
        if _replaced_in_one_step(current, state):
            fsops.rename_entry(staged, path, replace=True)
        elif wanted == "absent" and current["state"] != "copy_tree":
            _unlink(path, current)
        else:
            if current["state"] != "absent":
                fsops.rename_entry(path, aside)
            if wanted != "absent":
                fsops.rename_entry(staged, path)
        _check(path, state, path.name)
    except BaseException:
        _put_back(path, staged, aside)
        fsops.remove_empty_dirs(new_dirs)
        raise
    if fsops.link_kind(aside) != "absent":
        try:
            _drop(staged, aside)
        except OSError as exc:
            raise BackupError(
                f"{path.name} was put back, but the entry it replaced could not be removed: "
                f"{exc}. It is next to it, named {staged.stem}; run undo again to finish"
            ) from exc
