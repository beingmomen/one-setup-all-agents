"""Finalize a batch of ops, and check all of it before anything is written (docs/decisions/0027).

`ordered`, `places` and `check_places` are the finalization. The preview and the apply use the same
functions, so what a person confirms is what runs:

- CLI steps run first, then source files, then tool files and links;
- a path is identified by its named entry (`fsops.entry_key`), and a file also by the file that a
  write to it changes. Two ops that meet in one place are refused.

`check_batch` runs under the lock, before the operation is opened. It compares the whole batch with
the current state. Everything here is read-only and refuses with `PlanError`.
"""

from __future__ import annotations

import os
from collections.abc import Callable, Iterable, Sequence
from pathlib import Path

from .._core.mask import mask_name, mask_text
from ..model import (
    EXECUTABLE_OPS,
    Conflict,
    EditFile,
    Env,
    ItemRef,
    Link,
    Op,
    Plan,
    RunCli,
    WantedLink,
)
from . import backup, clistep, fsops, links
from .atomic import resolve_target
from .errors import BackupError, LinkError, PlaceError, PlanError

AGAIN = "nothing was written. Run the command again to see the new plan"

#: The identity of one op: its kind, then the keys of the places it uses.
Place = tuple[str, ...]
Triple = tuple[str, str, str]


# -- order ---------------------------------------------------------------------------------------


def ordered(env: Env, ops: Sequence[Op]) -> list[Op]:
    """`ops` with the executable ones in the order they run. The others keep their positions."""
    source = fsops.entry_key(os.path.realpath(env.config_dir)) + os.sep

    def phase(op: Op) -> int:
        if isinstance(op, RunCli):
            return 0
        in_source = isinstance(op, EditFile) and fsops.entry_key(op.path).startswith(source)
        return 1 if in_source else 2

    runs = iter(sorted((op for op in ops if isinstance(op, EXECUTABLE_OPS)), key=phase))
    return [next(runs) if isinstance(op, EXECUTABLE_OPS) else op for op in ops]


# -- path identity -------------------------------------------------------------------------------


def _shown(op: Op) -> Path | None:
    if isinstance(op, RunCli):
        return op.storage
    return op.link if isinstance(op, Link) else op.path


def place(op: Op) -> Place:
    """Where `op` acts. `PlaceError` when that cannot be told."""
    try:
        if isinstance(op, Link):
            return ("link", fsops.entry_key(op.link))
        if isinstance(op, RunCli):
            path, real = op.storage, os.path.realpath(op.storage)
        else:
            path, real = op.path, resolve_target(Path(op.path))
        kind = "cli" if isinstance(op, RunCli) else "file"
        return (kind, fsops.entry_key(path), fsops.entry_key(real))
    except (OSError, ValueError) as exc:
        reason = f"cannot tell which file would change: {exc}; nothing was written"
        raise PlaceError(reason, [op]) from exc


def places(ops: Iterable[Op]) -> tuple[Place, ...]:
    return tuple(place(op) for op in ops)


class _Folders:
    """The keys of all folders above a path. Many ops share a folder, so the keys are kept."""

    def __init__(self) -> None:
        self._known: dict[str, frozenset[str]] = {}

    def above(self, path: str | Path) -> frozenset[str]:
        folder = os.path.dirname(os.path.abspath(path))
        if folder not in self._known:
            is_top = os.path.dirname(folder) == folder
            here = frozenset() if is_top else frozenset({fsops.entry_key(folder)})
            self._known[folder] = here if is_top else here | self.above(folder)
        return self._known[folder]


def _refuse_overlap(op: Op, other: Op, why: str) -> None:
    raise PlaceError(
        f"{_shown(op)} and {_shown(other)} {why}; nothing was written. "
        "Give each tool its own file or folder there, then run the command again",
        [op, other],
    )


def check_places(ops: Sequence[Op], where: Sequence[Place]) -> None:
    """Refuse two ops that meet in one place, and a CLI step that needs what the batch writes."""
    folders = _Folders()
    writers: dict[str, Op] = {}
    made: dict[str, Op] = {}  # the entries that a `Link` creates, replaces or removes
    for op, (kind, *keys) in zip(ops, where, strict=True):
        if kind == "cli":
            continue
        for key in keys:
            if writers.setdefault(key, op) is not op:
                _refuse_overlap(op, writers[key], "are one place on disk, and both would change")
        if kind == "link":
            made[keys[0]] = op

    def below_a_link(path: str | Path) -> Op | None:
        return next((made[key] for key in folders.above(path) if key in made), None)

    for op, (kind, *keys) in zip(ops, where, strict=True):
        other = below_a_link(_shown(op)) if made else None
        if other is not None:
            _refuse_overlap(op, other, "depend on each other: the first is inside the second")
        if kind != "cli":
            continue
        used = [op.storage, *(arg for arg in op.argv if os.path.isabs(arg))]
        for path in used:
            key = _key_or_none(path)
            other = writers.get(key) or (below_a_link(path) if made and key else None)
            if other is None and path is op.storage:
                other = writers.get(keys[1])
            if other is not None:
                _refuse_overlap(op, other, "cannot change together: a tool command uses the second")


def _check_subject(op: RunCli) -> None:
    """A CLI step must say which item it changes, where that is, and what must become of it."""
    problem = None
    if op.subject is None or op.storage is None:
        problem = "does not say which item it changes and where the tool keeps it"
    elif (op.wanted is None and op.subject in op.claims) or (
        op.wanted is not None and op.subject in op.releases
    ):
        problem = "wants something else for its item than what it claims or releases"
    if problem:
        reason = f"the tool command '{mask_text(op.description)}' {problem}; nothing was written"
        raise PlaceError(reason, [op])


def _key_or_none(path: str | Path) -> str | None:
    try:
        return fsops.entry_key(path)
    except (OSError, ValueError):  # an argument that only looks like a path
        return None


def finalize(env: Env, plan: Plan) -> Plan:
    """`plan` in the order it runs, with the identity of every place. `PlanError` if it cannot."""
    found: dict[int, Place] = {}
    for op in plan.ops:
        if isinstance(op, RunCli):
            _check_subject(op)
        if isinstance(op, EXECUTABLE_OPS):
            found[id(op)] = place(op)
    ops = ordered(env, plan.ops)
    runs = [op for op in ops if isinstance(op, EXECUTABLE_OPS)]
    where = tuple(found[id(op)] for op in runs)
    check_places(runs, where)
    return Plan(ops, owned=plan.owned, places=where)


def show_refusals(env: Env, plan: Plan) -> Plan:
    """`finalize` for a report: the ops that it refuses are shown as conflicts of their items."""
    while True:
        try:
            return finalize(env, plan)
        except PlaceError as exc:
            refused = {id(op) for op in exc.ops}
            ops: list[Op] = []
            for op in plan.ops:
                ops += _conflicts(op, str(exc)) if id(op) in refused else [op]
            plan = Plan(ops, owned=plan.owned)


def _conflicts(op: Op, reason: str) -> list[Op]:
    refs = op.claims + op.releases or ((op.subject,) if isinstance(op, RunCli) else ())
    return [
        Conflict(ref.tool, ref.kind, mask_name(ref.key), reason, _shown(op), subject=ref)
        for ref in refs
    ]


# -- the check under the lock --------------------------------------------------------------------


def _triple(ref: ItemRef) -> Triple:
    return (ref.tool, ref.kind.value, ref.key)


def _refs(op: Op) -> set[ItemRef]:
    refs = {*op.claims, *op.releases}
    if isinstance(op, Link):
        refs.update(want.ref for want in op.consumers)
    elif isinstance(op, RunCli):
        refs.add(op.subject)
    return refs


def _check_file(op: EditFile) -> None:
    real = resolve_target(Path(op.path))
    state = backup.describe(real)
    if state["state"] not in ("absent", "file"):
        raise PlanError(f"{real} is not a regular file; nothing was written")
    if state.get("sha256") != op.expect_sha256:
        raise PlanError(f"{real.name} changed since it was planned; {AGAIN}")


def _check_step(op: RunCli, observer: clistep.CliObserver | None) -> None:
    seen = clistep.observe(observer, op.subject)
    problem = clistep.mismatch(seen, clistep.storage_id(op.storage), op.before)
    if problem:
        raise PlanError(f"cannot run the tool command, {problem}; {AGAIN}")


def check_batch(
    ops: Sequence[Op],
    plan: Plan,
    owned: set[Triple],
    adopt: Iterable[ItemRef] = (),
    *,
    observer: clistep.CliObserver | None,
    wanted_links: Callable[[], Iterable[WantedLink]] | None,
) -> None:
    """Refuse the whole batch (`PlanError`) unless all of it still fits the state it was made for.

    `ops` are the executable ops of the finalized `plan`, `owned` what the ledger says now.
    """
    if places(ops) != plan.places:
        raise PlanError(f"a path leads to another place than in the plan; {AGAIN}")
    if plan.owned is not None:
        for ref in sorted({ref for op in ops for ref in _refs(op)}, key=_triple):
            if (_triple(ref) in plan.owned) != (_triple(ref) in owned):
                raise PlanError(f"the ledger changed for an item of {ref.tool}; {AGAIN}")
    has_links = any(isinstance(op, Link) for op in ops)
    now = links.by_place(wanted_links()) if has_links and wanted_links is not None else None
    folders = _Folders()
    coming: set[str] = set()  # the folders that the ops so far make
    subjects: set[ItemRef] = set()
    recorded = owned
    owned = owned | {_triple(ref) for ref in adopt}
    try:
        for op in ops:
            if isinstance(op, EditFile):
                _check_file(op)
                if has_links:
                    coming |= folders.above(op.path)
            elif isinstance(op, Link):
                links.check_shared(op, recorded, now)
                target_comes = op.target is not None and fsops.entry_key(op.target) in coming
                links.check(op, backup.describe(op.link), owned, target_comes=target_comes)
                if op.target is not None:
                    coming.add(fsops.entry_key(op.link))
            elif op.subject not in subjects:
                _check_step(op, observer)
                subjects.add(op.subject)
            owned |= {_triple(ref) for ref in op.claims}
            owned -= {_triple(ref) for ref in op.releases}
    except (LinkError, BackupError, OSError) as exc:
        raise PlanError(f"{exc}; {AGAIN}") from exc
