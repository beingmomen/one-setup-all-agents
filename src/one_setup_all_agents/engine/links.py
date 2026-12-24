"""Execute a `Link` op: junction, symlink or copy plus marker, and the removal of an owned link.

Rules (docs/decisions/0007, 0009, 0010):

- A link is made as a directory junction on Windows (no administrator rights) and as a symlink
  on Linux and macOS. The target must be an existing folder.
- If linking fails and the op has `allow_copy_fallback`, the folder is copied and a marker file
  with the tree hash is written inside it (`fsops.make_marked_copy`). Without the flag a failure
  is an error.
- Something that already sits at the link path is replaced or removed only if it is a link,
  junction or marked copy AND the ledger records the op's item as owned. A regular file, a real
  folder and anything unowned are never touched. A marked copy that was edited after it was made
  is also refused (its content would be lost).
- `Link(target=None)` removes the link; it needs `releases` and every released item owned.
- A `Transfer` moves only the ownership (docs/decisions/0027): the entry must satisfy every tool
  that still wants it, and is never written.
- An item that nobody owns is removed only with a `DeleteAuthority` for it (docs/decisions/0027).

This module decides and acts; `apply.py` does the journal around it. Nothing here is called by
an adapter.
"""

from __future__ import annotations

import os
from collections.abc import Callable, Iterable
from pathlib import Path

from ..model import ItemRef, Link, Transfer, WantedLink
from . import backup, fsops
from .errors import BackupError, LinkError


def _triple(ref: ItemRef) -> tuple[str, str, str]:
    return (ref.tool, ref.kind.value, ref.key)


def expected_after(op: Link) -> dict:
    """The state the link path should have once `op` ran (the fallback is decided at run time)."""
    if op.target is None:
        return {"state": "absent"}
    return {
        "state": "dir_link",
        "kind": fsops.native_link_kind(),
        "target": os.path.abspath(op.target),
    }


# -- entries that several tools use (docs/decisions/0027) -----------------------------------------


def unreadable(path: Path) -> str | None:
    """Why it cannot be told what is at `path`. None when it can, also when nothing is there."""
    try:
        os.lstat(fsops.os_path(path))
    except (FileNotFoundError, NotADirectoryError):
        return None
    except (OSError, ValueError) as exc:
        return f"it cannot be read ({type(exc).__name__})"
    return None


def unmet(path: Path, target: Path) -> str | None:
    """Why the entry at `path` does not give a tool the skill folder `target`; None when it does.

    A link must lead to `target`. A marked copy must name `target` as its source, and both its own
    content and the content of `target` must still be what its marker says.
    """
    try:
        state = unreadable(path) or fsops.link_kind(path)
        if state == "absent":
            return "it is gone"
        if not os.path.isdir(fsops.os_path(target)):
            return "the shared skill folder it needs is missing"
        if state in ("symlink", "junction"):
            return None if fsops.same_target(path, target) else "it leads to another folder"
        if state != "dir":
            return "it is a file" if state == "file" else state
        marker = fsops.read_marker(path)
        if marker is None:
            return "it is not a copy that all-agents made"
        source = marker["source"]
        if not os.path.isabs(source) or not fsops.same_target(source, target):
            return "it is a copy of another folder"
        if fsops.tree_hash(path) != marker["tree_sha256"]:
            return "it is a copy that was edited"
        if fsops.tree_hash(target) != marker["tree_sha256"]:
            return "it is a copy of an older version of the skill"
    except (BackupError, OSError) as exc:
        return f"it cannot be compared with the shared skill folder ({type(exc).__name__})"
    return None


def remaining(op: Link | Transfer) -> list[WantedLink]:
    """The wishes for the entry that stay when `op` has run."""
    return [want for want in op.consumers if want.ref not in op.releases]


def by_place(wants: Iterable[WantedLink]) -> dict[str, list[WantedLink]]:
    """The wishes by the entry they are about (`fsops.entry_key`)."""
    places: dict[str, list[WantedLink]] = {}
    for want in wants:
        places.setdefault(fsops.entry_key(want.link), []).append(want)
    return places


def _wishes(wants: Iterable[WantedLink]) -> set[tuple[ItemRef, str]]:
    return {(want.ref, fsops.resolved(want.target)) for want in wants}


def check_shared(op: Link | Transfer, now: dict[str, list[WantedLink]] | None) -> None:
    """Refuse `op` (LinkError) when it is no longer right for every tool that uses the entry, or
    when what it removes could not be put back. Called under the lock, before anything is written.

    `now` holds the wishes of all tools at this moment (`by_place`), or None if nobody asked again.
    """
    place = fsops.entry_key(op.link)
    if any(fsops.entry_key(want.link) != place for want in op.consumers):
        raise LinkError(f"{op.link} is no longer the same place for every tool that uses it")
    if now is not None and _wishes(now.get(place, ())) != _wishes(op.consumers):
        raise LinkError(f"the tools that want {op.link} are not the same any more")
    if isinstance(op, Transfer):
        return  # nothing is removed; `check_transfer` looks at the entry
    problem = fsops.recreate_problem(Path(op.link))
    if problem:
        raise LinkError(f"{op.link} could not be put back by an undo: {problem}")


def check_transfer(op: Transfer, owned: set[tuple[str, str, str]]) -> None:
    """Refuse `op` (LinkError) unless the entry is as every remaining tool needs it now."""
    if not op.releases or not {_triple(r) for r in op.releases} <= owned:
        raise LinkError(f"the ledger does not record {op.link} as owned any more")
    wants = remaining(op)
    if not wants:
        raise LinkError(f"no tool is left that wants {op.link}")
    for want in wants:
        problem = unmet(Path(op.link), want.target)
        if problem:
            raise LinkError(f"{op.link} is not as {want.ref.tool} needs it: {problem}")


# -- one op --------------------------------------------------------------------------------------


def _require_owned(
    op: Link, owned: set[tuple[str, str, str]], what: str, granted: set[tuple[str, str, str]]
) -> None:
    claims = {_triple(r) for r in op.claims}
    releases = {_triple(r) for r in op.releases}
    if op.target is None:
        if not releases:
            raise LinkError(
                f"refusing to remove {op.link}: the op does not say which owned item it releases"
            )
        if not releases <= owned | granted:
            raise LinkError(f"refusing to remove {op.link}: the ledger does not record it as owned")
    elif not ((claims | releases) & owned):
        raise LinkError(f"refusing to {what} {op.link}: the ledger does not record it as owned")


def check(
    op: Link,
    current: dict,
    owned: set[tuple[str, str, str]],
    *,
    target_comes: bool = False,
    granted: set[tuple[str, str, str]] = frozenset(),
) -> None:
    """Refuse the op (LinkError) unless it may act on what is at the link path now.

    `target_comes`: an earlier op of the same batch makes the target, so it may be missing still.
    `granted`: the unowned items that it may remove.
    """
    state = current["state"]
    if state == "file":
        raise LinkError(f"{op.link} is a regular file; refusing to replace it with a link")
    if op.target is not None and not target_comes and not os.path.isdir(fsops.os_path(op.target)):
        raise LinkError(f"link target {op.target} is not an existing folder")
    if state == "absent":
        return
    if op.target is not None and backup.states_match(current, expected_after(op)):
        return  # already as wanted
    _require_owned(op, owned, "remove" if op.target is None else "replace", granted)
    if state == "copy_tree" and current["tree_sha256"] != current["marker"]["tree_sha256"]:
        raise LinkError(
            f"{op.link} is a copy that was edited after all-agents made it; refusing to discard it"
        )


def execute(op: Link, current: dict, on_expected: Callable[[dict], None]) -> None:
    """Make the link path match `op`. `check` has already passed for `current`.

    `on_expected(state)` is called before the copy fallback starts, with the state that the copy
    will have, so the journal knows what to expect (write-ahead).
    """
    link = Path(op.link)
    state = current["state"]
    if op.target is None:
        if state == "absent":
            return
        _remove(link, state)
        return
    if backup.states_match(current, expected_after(op)):
        return
    if state != "absent":
        _remove(link, state)
    fsops.make_dirs(link.parent)
    try:
        fsops.create_dir_link(link, Path(op.target))
    except OSError as exc:
        if not op.allow_copy_fallback:
            raise LinkError(f"cannot link {op.link}: {type(exc).__name__}: {exc}") from exc
        digest = fsops.tree_hash(Path(op.target))
        on_expected(
            {
                "state": "copy_tree",
                "tree_sha256": digest,
                "marker": {"source": str(op.target), "tree_sha256": digest},
            }
        )
        fsops.make_marked_copy(Path(op.target), link)


def _remove(link: Path, state: str) -> None:
    if state == "copy_tree":
        fsops.remove_tree(link)
    else:
        fsops.remove_link(link)
