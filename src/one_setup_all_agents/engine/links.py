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
import stat
import unicodedata
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from ..model import ItemRef, Link, Op, Transfer, WantedLink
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


def by_place(
    wants: Iterable[WantedLink], known: dict | None = None
) -> dict[str, list[WantedLink]]:
    """The wishes by the entry they are about (`fsops.entry_key`)."""
    places: dict[str, list[WantedLink]] = {}
    for want in wants:
        places.setdefault(fsops.entry_key(want.link, known), []).append(want)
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


# -- entries that lead through another entry (docs/decisions/0040) --------------------------------

#: How many links one way may follow, as operating systems limit it.
MAX_HOPS = 40

STALE_THROUGH = "{entry} no longer leads through {through}"
STALE_NEW = "a tool now reaches a skill through {entry}"
STALE_UNREADABLE = "it cannot be told any more whether another tool reaches {entry}"


#: Says of a step of a way, by its name and its `lstat`, whether its key is worth asking.
_Step = Callable[[str, os.stat_result], bool]


def passes(
    path: Path, *, hops: int = MAX_HOPS, known: dict | None = None, only: _Step | None = None
) -> tuple[str, ...]:
    """The entry keys of every place that the way from `path` to its final folder goes through,
    `path` itself left out. `LinkError` when the way cannot be followed to its end.

    The way is followed as the OS does it, one component at a time, also through links that stand
    in the middle of a target. A missing entry ends it: then it leads nowhere (`unmet` says so).
    With `only` (`_can_be_one_of`), the places it turns down are left out: a key costs many looks.
    """
    try:
        return _walk(Path(path), hops, {} if known is None else known, only)
    except (OSError, ValueError) as exc:
        raise LinkError(f"{path} cannot be followed ({type(exc).__name__})") from exc


def _walk(path: Path, hops: int, known: dict, only: _Step | None) -> tuple[str, ...]:
    found: dict[str, None] = {}
    here, names, followed = os.path.abspath(path), [], 0
    seen = {(here, ())}  # each link with what was still to walk after it: a repeat goes round
    try:
        at_link = _look(here)[0]
    except (FileNotFoundError, NotADirectoryError):
        return ()
    while True:
        if at_link:
            followed += 1
            if followed > hops:
                raise LinkError(f"the way from {path} goes through more than {hops} links")
            target = _followed(here)
            drive, rest = os.path.splitdrive(target)
            names = [name for name in rest.replace("/", os.sep).split(os.sep) if name] + names
            here = drive + os.sep
        if not names:
            return tuple(found)
        name = names.pop(0)
        if name in (".", ".."):  # `here` is no link by now, so `..` is the folder above it
            here, at_link = os.path.dirname(here) if name == ".." else here, False
            continue
        step = os.path.join(here, name)
        try:
            at_link, info = _look(step)
        except (FileNotFoundError, NotADirectoryError):
            return tuple(found)
        if only is None or only(name, info):
            key = fsops.entry_key(step, known)
            if key != fsops.entry_key(path, known):
                found[key] = None
        if at_link:
            state = (step, tuple(names))
            if state in seen:
                raise LinkError(f"the way from {path} goes round in a circle")
            seen.add(state)
        here = step


def _look(path: str) -> tuple[bool, os.stat_result]:
    """Whether a symlink or junction is at `path`, and what is there, with one look. Raises
    `OSError` when nothing is there or it cannot be read: `fsops.link_kind` would call both absent.
    """
    info = os.lstat(fsops.os_path(path))
    junction = fsops.IS_WINDOWS and info.st_reparse_tag == stat.IO_REPARSE_TAG_MOUNT_POINT
    return stat.S_ISLNK(info.st_mode) or junction, info


def _alike(name: str) -> str:
    return unicodedata.normalize("NFD", name).casefold()


def _can_be_one_of(entries: Iterable[Path]) -> _Step:
    """A test of a step that says no only when it cannot be one of `entries`: two names of one
    entry differ at most in case and accents, or the system has one file for them."""
    names, files = set(), set()
    for entry in entries:
        names.add(_alike(entry.name))
        try:
            info = os.lstat(fsops.os_path(entry))
        except (OSError, ValueError):
            continue
        files.add((info.st_dev, info.st_ino))
    return lambda name, info: _alike(name) in names or (info.st_dev, info.st_ino) in files


def _followed(link: str) -> str:
    """Where `link` points, as an absolute path. A relative target counts from the folder of the
    link as the system sees it: Linux and macOS take the real folder and follow each `..`;
    Windows takes the folder as it is named, also a linked one, and settles `..` as text."""
    target = fsops.read_link(link)
    if not os.path.isabs(target):
        folder = os.path.dirname(link)
        target = os.path.join(folder if fsops.IS_WINDOWS else os.path.realpath(folder), target)
    return os.path.normpath(target) if fsops.IS_WINDOWS else target


@dataclass(frozen=True)
class Dependent:
    """A wanted entry without a link op of its own that leads through an entry that changes."""

    place: str  # its entry key
    wants: tuple[WantedLink, ...]
    through: tuple[Link, ...] = ()  # the breaking ops on its way, nearest first
    way: frozenset[str] = frozenset()  # all the places of `passes`
    problem: str | None = None  # why its way cannot be told; then `through` is empty


def breaks(op: Op) -> bool:
    """True when `op` removes the entry that is there, or makes it lead to another folder."""
    if not isinstance(op, Link) or fsops.link_kind(op.link) == "absent":
        return False
    return op.target is None or not fsops.same_target(op.link, op.target)


def dependents(
    candidates: Sequence[Op],
    places: Mapping[str, Sequence[WantedLink]],
    written: Collection[str],
    known: dict | None = None,
) -> list[Dependent]:
    """The wanted entries that lead through an entry that one of `candidates` removes or points
    elsewhere. `places` are the wanted entries (`by_place`), `written` the entry keys of the places
    that have a `Link` of their own.

    Reads no link unless a candidate is such an op.
    """
    changes = [op for op in candidates if breaks(op)]
    if not changes:
        return []
    known = {} if known is None else known
    changing = {fsops.entry_key(op.link, known): op for op in changes}
    may_change = _can_be_one_of(op.link for op in changes)
    found = []
    for place, wanted in places.items():
        if place in written:
            continue
        entry = wanted[0].link
        try:
            if not _look(str(entry))[0]:
                continue
            through = tuple(
                op
                for key in passes(entry, known=known, only=may_change)
                if (op := changing.get(key)) and _takes_away(op, wanted)
            )
            if through:  # repairs are put in order by the whole way
                way = frozenset(passes(entry, known=known))
                found.append(Dependent(place, tuple(wanted), through, way))
        except (FileNotFoundError, NotADirectoryError):
            continue
        except (OSError, ValueError) as exc:
            problem = f"{entry} cannot be read ({type(exc).__name__})"
            found.append(Dependent(place, tuple(wanted), problem=problem))
            continue
        except LinkError as exc:
            found.append(Dependent(place, tuple(wanted), problem=str(exc)))
    return found


def _takes_away(op: Link, wants: Sequence[WantedLink]) -> bool:
    """Whether an entry that leads through `op.link` loses the folder it wants by `op`."""
    return op.target is None or any(
        not fsops.same_target(op.target, want.target) for want in wants
    )


def concerns(found: Dependent, op: Link) -> bool:
    """Whether the unreadable record `found` is about the skill that `op` changes."""
    names = {op.link.name, *(ref.key for ref in (*op.claims, *op.releases))}
    wanted = {want.ref.key.casefold() for want in found.wants}
    return not wanted.isdisjoint(name.casefold() for name in names)


def new_dependent(
    ops: Sequence[Op], places: Mapping[str, Sequence[WantedLink]], written: Collection[str]
) -> str | None:
    """Why `ops` may not run any more: an entry now leads through one that they change, or it
    cannot be told whether it does. A plan leaves no such entry without a `Link` of its own."""
    for found in dependents(ops, places, written):
        if found.through:
            return STALE_NEW.format(entry=found.through[0].link)
        for op in ops:
            if breaks(op) and concerns(found, op):
                return STALE_UNREADABLE.format(entry=op.link)
    return None


def check_through(op: Link) -> None:
    """Refuse (`LinkError`) the repair `op` unless its entry is still a link that leads through
    `op.through` to the folder it is to point at."""
    stale = LinkError(STALE_THROUGH.format(entry=op.link, through=op.through))
    if fsops.link_kind(op.link) not in ("symlink", "junction"):
        raise stale
    way = passes(Path(op.link), only=_can_be_one_of([op.through]))
    if fsops.entry_key(op.through) not in way or unmet(op.link, op.target):
        raise stale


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
