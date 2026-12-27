"""Finalize a batch of ops, and check all of it before anything is written (docs/decisions/0027).

`ordered`, `places` and `check_places` are the finalization. The preview and the apply use the same
functions, so what a person confirms is what runs:

- CLI steps run first, then source files, then tool files and links, and ledger-only work last;
- a path is identified by its named entry (`fsops.entry_key`), and a file also by the file that a
  write to it changes. Two ops that meet in one place must compose (0041) or are refused.

`check_batch` runs under the lock, before the operation is opened. It compares the whole batch with
the current state. Everything here is read-only and refuses with `PlanError`.
"""

from __future__ import annotations

import os
import unicodedata
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import replace
from pathlib import Path

from .._core.mask import mask_name, mask_text
from ..model import (
    EXECUTABLE_OPS,
    LEDGER_OPS,
    UNKNOWN,
    Conflict,
    DeleteAuthority,
    EditFile,
    Env,
    ItemRef,
    Kind,
    Link,
    Op,
    Plan,
    RecordBaseline,
    RunCli,
    Transfer,
    WantedLink,
)
from . import backup, baseline, clistep, compose, fsops, journal, links
from .atomic import resolve_target
from .errors import BackupError, LinkError, PlaceError, PlanError, StaleError

AGAIN = "nothing was written. Run the command again to see the new plan"

#: The identity of one op: its kind, then the keys of the places it uses.
Place = tuple[str, ...]
Triple = tuple[str, str, str]

_WORK = (*EXECUTABLE_OPS, *LEDGER_OPS)


# -- order ---------------------------------------------------------------------------------------


def ordered(env: Env, ops: Sequence[Op]) -> list[Op]:
    """`ops` with the work in the order it runs. Conflicts and gaps keep their positions."""
    source = fsops.entry_key(os.path.realpath(env.config_dir)) + os.sep

    def phase(op: Op) -> int:
        if isinstance(op, RunCli):
            return 0
        if isinstance(op, LEDGER_OPS):
            return 3
        in_source = isinstance(op, EditFile) and fsops.entry_key(op.path).startswith(source)
        return 1 if in_source else 2

    runs = iter(sorted((op for op in ops if isinstance(op, _WORK)), key=phase))
    return [next(runs) if isinstance(op, _WORK) else op for op in ops]


# -- path identity -------------------------------------------------------------------------------


def _shown(op: Op) -> Path | None:
    if isinstance(op, RecordBaseline):
        return None
    if isinstance(op, RunCli):
        return op.storage
    return op.link if isinstance(op, (Link, Transfer)) else op.path


def place(op: Op) -> Place:
    """Where `op` acts. `PlaceError` when that cannot be told."""
    try:
        if isinstance(op, RecordBaseline):
            return ("ledger",)
        if isinstance(op, (Link, Transfer)):  # a transfer relies on the entry, so nobody writes it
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


def _routes(op: Op) -> Iterable[Path]:
    if isinstance(op, EditFile) and isinstance(op.transform, compose.Frozen):
        yield from op.transform.routes
        yield op.transform.target
    else:
        yield _shown(op)


def check_places(
    ops: Sequence[Op], where: Sequence[Place], *, sharing: Iterable[Place] = ()
) -> None:
    """Refuse two ops that meet in one place, and a CLI step that needs what the batch writes."""
    pairs = [(op, at) for op, at in zip(ops, where, strict=True) if at != ("ledger",)]
    folders = _Folders()
    writers: dict[str, Op] = {}
    shared = set(sharing)
    locations = {id(op): at for op, at in pairs}
    made: dict[str, Op] = {}  # the entries that a `Link` creates, replaces or removes
    for op, (kind, *keys) in pairs:
        if kind == "cli":
            continue
        for key in dict.fromkeys(keys):
            other = writers.setdefault(key, op)
            at = locations[id(op)]
            if other is not op and not (at in shared and locations[id(other)] == at):
                _refuse_overlap(op, other, "are one place on disk, and both would change")
        if kind == "link":
            made[keys[0]] = op

    def below_a_link(path: str | Path) -> Op | None:
        return next((made[key] for key in folders.above(path) if key in made), None)

    def through_a_link(path: Path) -> Op | None:
        # A route can cross an entry that neither its spelling nor realpath mentions.
        for step in (path, *path.parents):
            for key in links.passes(step):
                if key in made:
                    return made[key]
        return None

    for op, (kind, *_keys) in pairs:
        if made:
            for path in _routes(op):
                other = below_a_link(path)
                if other is None and kind in ("file", "cli"):
                    other = below_a_link(os.path.realpath(path))
                if other is None and isinstance(op, EditFile) and (
                    locations[id(op)] in shared or isinstance(op.transform, compose.Frozen)
                ):
                    try:
                        other = through_a_link(Path(path))
                    except LinkError as exc:
                        raise PlaceError("cannot check the route of a file edit", [op]) from exc
                if other is not None:
                    _refuse_overlap(
                        op, other, "depend on each other: the first is inside the second"
                    )
        if kind != "cli":
            continue
        used = [op.storage, *(arg for arg in op.argv if os.path.isabs(arg))]
        for path in used:
            key = _key_or_none(path)
            if key is None:
                continue
            try:
                real = os.path.realpath(path)
            except (OSError, ValueError):  # e.g. an argument whose last component contains NUL
                continue
            other = writers.get(key) or writers.get(_key_or_none(real))
            if other is None and made:
                other = below_a_link(path) or below_a_link(real)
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


def _check_dependencies(ops: Sequence[Op], groups: Mapping[Place, list[EditFile]]) -> None:
    """Moving an edit earlier, or dropping its group, must not change another op's meaning."""
    owners = {ref: group for group in groups.values() for op in group for ref in _refs(op)}
    for op in ops:
        for ref in _refs(op):
            group = owners.get(ref)
            if group and all(op is not edit for edit in group):
                raise PlaceError(
                    "another operation relies on an item of these edits; nothing was written",
                    [*group, op],
                )


def _implicated(ops: Sequence[Op], found: Mapping[int, Place], exc: PlaceError) -> list[Op]:
    """Keep refusals on original objects. Never retry a sibling or an ownership dependency
    of a refused group as independent work."""
    refused = {id(op) for op in exc.ops}
    keys = {key for i in refused for key in found.get(i, ())[1:]}
    for op in exc.ops:
        if id(op) not in found and isinstance(op, EditFile):
            keys.add(_key_or_none(op.path))
    groups: dict[Place, list[EditFile]] = {}
    for op in ops:
        if isinstance(op, EditFile) and id(op) in found:
            groups.setdefault(found[id(op)], []).append(op)
    refs: set[ItemRef] = set()
    while True:
        before = len(refused)
        for at, group in groups.items():
            if keys.intersection(at[1:]):
                refused.update(map(id, group))
                if len(group) > 1:
                    refs.update(ref for op in group for ref in _refs(op))
        for op in ops:
            if id(op) not in refused and refs.intersection(_refs(op)):
                refused.add(id(op))
                keys.update(found[id(op)][1:])
        if len(refused) == before:
            return [op for op in ops if id(op) in refused]


def finalize(env: Env, plan: Plan, *, for_apply: bool = False) -> Plan:
    """Prepare the entire batch before confirmation. A raw apply cannot authorize a reduced
    batch when an edit fails. A confirmed plan keeps its exact order, places and approved bytes.
    """
    work = plan.work
    for op in work:
        if isinstance(op, RunCli):
            _check_subject(op)
    if plan.places is not None:
        if len(work) != len(plan.places):
            raise PlanError(f"the confirmed work changed; {AGAIN}")
        return plan

    found: dict[int, Place] = {}
    edits: dict[Place, list[EditFile]] = {}
    error = None
    for op in work:
        try:
            at = found[id(op)] = place(op)
        except PlaceError as exc:
            error = exc
            continue
        if isinstance(op, EditFile):
            edits.setdefault(at, []).append(op)
    if error:
        failed = [op for op in work if id(op) not in found]
        exc = PlaceError(str(error), failed)
        raise PlaceError(str(error), _implicated(work, found, exc)) from error

    groups = {at: group for at, group in edits.items() if len(group) > 1}
    try:
        check_places(work, [found[id(op)] for op in work], sharing=groups)
        if groups:
            originals = {
                at: compose.prepare_group(group, at[1:], env.config_dir)
                for at, group in groups.items()
            }
            _check_dependencies(work, groups)
    except PlaceError as exc:
        raise PlaceError(str(exc), _implicated(work, found, exc)) from exc

    prepared: list[Op] = []
    composed = set(plan.composed_refs)
    done: set[Place] = set()
    for op in plan.ops:
        at = found.get(id(op))
        if at not in groups:
            prepared.append(op)
        elif at not in done:
            done.add(at)
            group = groups[at]
            composed.update(ref for edit in group for ref in _refs(edit))
            result = compose.compose_edit_files(group, *originals.pop(at))
            if isinstance(result[0], Conflict):
                if for_apply:
                    raise PlaceError("the edits of a file could not be verified", group)
            else:
                found[id(result[0])] = at
            prepared.extend(result)

    ops = ordered(env, prepared)
    where = tuple(found[id(op)] for op in ops if isinstance(op, _WORK))
    return replace(plan, ops=ops, places=where, composed_refs=frozenset(composed))


def show_refusals(env: Env, plan: Plan) -> Plan:
    """`finalize` for a report: the ops that it refuses are shown as conflicts of their items."""
    while True:
        try:
            return finalize(env, plan)
        except PlaceError as exc:
            refused = {id(op) for op in exc.ops}
            ops: list[Op] = []
            seen: set[ItemRef] = set()
            for op in plan.ops:
                if id(op) not in refused:
                    ops.append(op)
                    continue
                for ref in sorted(_refs(op) - seen, key=_triple):
                    seen.add(ref)
                    ops.append(
                        Conflict(ref.tool, ref.kind, mask_name(ref.key), str(exc), _shown(op), ref)
                    )
            if not seen:
                raise  # no reportable item: never silently discard work or retry unchanged
            plan = replace(plan, ops=ops, places=None, composed_refs=plan.composed_refs | seen)


# -- the check under the lock --------------------------------------------------------------------


def _triple(ref: ItemRef) -> Triple:
    return (ref.tool, ref.kind.value, ref.key)


def _refs(op: Op) -> set[ItemRef]:
    if isinstance(op, RecordBaseline):
        return set(op.refs)
    refs = {*op.claims, *op.releases}
    if isinstance(op, (Link, Transfer)):
        refs.update(want.ref for want in op.consumers)
    elif isinstance(op, RunCli) and op.subject is not None:
        refs.add(op.subject)
    return refs


def edit_target(op: EditFile, at: Place, config_dir: Path) -> Path:
    """Check every route of a prepared edit, including the path used for capture and undo."""
    frozen = op.transform
    if not isinstance(frozen, compose.Frozen):
        return resolve_target(Path(op.path))
    try:
        if compose.in_source(at[1:], config_dir):
            raise OSError
        for path in frozen.routes:
            if (
                place(replace(op, path=path)) != at
                or fsops.entry_key(compose.physical(path)) != at[2]
            ):
                raise OSError
        if (
            fsops.entry_key(frozen.target) != at[2]
            or compose.physical(frozen.target) != frozen.target
        ):
            raise OSError
    except (PlaceError, OSError, ValueError) as exc:
        raise StaleError("a file route changed. Run the command again") from exc
    return frozen.target


def _check_file(op: EditFile, at: Place, config_dir: Path) -> None:
    real = edit_target(op, at, config_dir)
    try:
        state = backup.describe(real)
    except backup.FileChangedError as exc:
        if isinstance(op.transform, compose.Frozen):
            raise StaleError(f"{exc}; {AGAIN}") from exc
        raise
    if state["state"] not in ("absent", "file"):
        raise PlanError(f"{real} is not a regular file; nothing was written")
    if state.get("sha256") != op.expect_sha256:
        if isinstance(op.transform, compose.Frozen):
            raise StaleError(f"{real.name} changed since it was planned; {AGAIN}")
        raise PlanError(f"{real.name} changed since it was planned; {AGAIN}")


def _check_step(op: RunCli, observer: clistep.CliObserver | None) -> None:
    seen = clistep.observe(observer, op.subject)
    problem = clistep.mismatch(seen, clistep.storage_id(op.storage), op.before)
    if problem:
        raise PlanError(f"cannot run the tool command, {problem}; {AGAIN}")


def check_unchanged(
    op: Link, plan: Plan, owned: set[Triple], observer: clistep.CliObserver | None
) -> None:
    """Refuse `op` when an owned item of it is not as the plan saw it: what was compared with the
    baseline must be what the link replaces. Files and CLI steps have a hash of their own for that.
    """
    for ref in (*op.claims, *op.releases):
        if _triple(ref) not in owned or ref not in plan.observed:
            continue
        member = clistep.observe(observer, ref).member
        if member is UNKNOWN or member != plan.observed[ref].member:
            raise PlanError(f"{op.link} changed since it was planned; {AGAIN}")


def _check_records(op: RecordBaseline, plan: Plan, observer: clistep.CliObserver | None) -> None:
    for ref, basis, state in op.records:
        now = baseline.observed(observer, ref, plan.wanted.get(ref))
        if now != {"basis": basis, "view": state}:
            raise PlanError(f"an item of {ref.tool} changed since it was planned; {AGAIN}")


def check_adopted(
    adopt: Iterable[ItemRef], plan: Plan, observer: clistep.CliObserver | None
) -> None:
    """What `init` showed is what it takes over."""
    for ref in adopt:
        shown = plan.observed.get(ref)
        if shown is not None and shown.member is not UNKNOWN:
            if clistep.observe(observer, ref).member != shown.member:
                raise PlanError(f"an item of {ref.tool} changed since it was planned; {AGAIN}")


def _is_removal(op: Op, ref: ItemRef) -> bool:
    if ref not in op.releases:
        return False
    if isinstance(op, Link):
        return op.target is None
    return not isinstance(op, RunCli) or op.subject == ref  # `_check_subject` saw what it wants


def check_grant(
    grant: DeleteAuthority,
    op: Op,
    owned: set[Triple],
    observer: clistep.CliObserver | None,
    now: dict[str, list[WantedLink]] | None,
) -> None:
    """Refuse the removal `op` of an unowned item unless the item is still the one that the person
    agreed to delete, and no tool uses its link. `now` holds the wishes of all tools (`by_place`).
    Called before the operation opens and again right before the removal."""
    ref = grant.ref
    what = f"cannot delete the {ref.kind.value} item '{mask_name(ref.key)}' of {ref.tool}"
    if _triple(ref) in owned:
        raise PlanError(f"{what}: all-agents owns it now; {AGAIN}")
    if place(op) != grant.destination:
        raise PlanError(f"{what}: it is in another place now; {AGAIN}")
    if isinstance(op, Link):
        links.check_shared(op, now)
        if now is None or links.remaining(op) or owners(op, owned, observer):
            raise PlanError(f"{what}: another tool uses {op.link}; {AGAIN}")
    state = clistep.observe(observer, ref).state
    if not clistep.is_known(state) or state == clistep.ABSENT_STATE or state != grant.member:
        raise PlanError(f"{what}: it is not as it was shown, or it cannot be read; {AGAIN}")


def _check_grants(
    grants: Sequence[DeleteAuthority],
    ops: Sequence[Op],
    owned: set[Triple],
    observer: clistep.CliObserver | None,
    now: dict[str, list[WantedLink]] | None,
) -> None:
    """Every grant needs exactly one removal of its item, and nothing else may touch that item."""
    if len({grant.ref for grant in grants}) != len(grants):
        raise PlanError("an item has two permissions to be deleted; nothing was written")
    for grant in grants:
        ref = grant.ref
        using = [op for op in ops if ref in _refs(op) or ref in getattr(op, "releases", ())]
        if len(using) != 1 or not _is_removal(using[0], ref) or ref in using[0].claims:
            raise PlanError(
                f"the permission to delete '{mask_name(ref.key)}' of {ref.tool} needs exactly one "
                "step, which removes it; nothing was written"
            )
        # An edit of a file can install another member, which the adapter declares (0008). A command
        # and a link act on one entry, so there the other claim would have no effect of its own.
        if using[0].claims and not isinstance(using[0], EditFile):
            raise PlanError(
                f"the step that deletes '{mask_name(ref.key)}' of {ref.tool} claims another item "
                "too; nothing was written"
            )
        check_grant(grant, using[0], owned, observer, now)


def owners(
    op: Link, owned: set[Triple], observer: clistep.CliObserver | None
) -> list[ItemRef]:
    """The recorded owners of the entry at `op.link`, also tools that are disabled or not selected.
    A tool whose skills folder is not known counts as one."""

    def folded(name: str) -> str:  # to look up only the places that can be the same one
        return unicodedata.normalize("NFD", name).casefold()

    here, name = fsops.entry_key(op.link), folded(Path(op.link).name)
    found = []
    for tool, kind, key in sorted(owned):
        if kind == Kind.SKILLS.value and folded(key) == name:
            ref = ItemRef(tool, Kind.SKILLS, key)
            folder = clistep.storage(observer, ref)
            if folder is None or fsops.entry_key(folder / key) == here:
                found.append(ref)
    return found


def check_disown(
    refs: Iterable[ItemRef], owned: set[Triple], observer: clistep.CliObserver | None
) -> None:
    """Only an owned item that is proven absent in the tool can be given up without a change."""
    for ref in refs:
        what = f"cannot give up the {ref.kind.value} item '{mask_name(ref.key)}' of {ref.tool}"
        if _triple(ref) not in owned:
            raise PlanError(f"{what}: all-agents does not own it; {AGAIN}")
        if clistep.observe(observer, ref).member is not None:
            raise PlanError(f"{what}: it is not proven that the tool has it no more; {AGAIN}")


def check_batch(
    ops: Sequence[Op],
    plan: Plan,
    tables: Mapping[str, journal.Rows],
    adopt: Iterable[ItemRef] = (),
    *,
    config_dir: Path,
    observer: clistep.CliObserver | None,
    wanted_links: Callable[[], Iterable[WantedLink]] | None,
    grants: Sequence[DeleteAuthority] = (),
    disown: Sequence[ItemRef] = (),
) -> None:
    """Refuse the whole batch (`PlanError`) unless all of it still fits the state it was made for.

    `ops` are the work of the finalized `plan`, `tables` what the ledger says now.
    """
    recorded = set(tables[journal.OWNED])
    if plan.composed_refs.intersection((*adopt, *disown)):
        raise PlanError("an item of combined edits cannot change owner separately")
    for op, at in zip(ops, plan.places, strict=True):
        if isinstance(op, EditFile) and isinstance(op.transform, compose.Frozen):
            # A route that was safe at confirmation and now fails to resolve is stale.
            edit_target(op, at, config_dir)
        elif place(op) != at:
            raise PlanError(f"a path leads to another place than in the plan; {AGAIN}")
    check_places(ops, plan.places)
    touched = sorted({ref for op in ops for ref in _refs(op)}, key=_triple)
    if plan.owned is not None:
        now_baselines = tables[journal.BASELINE]
        for item in map(_triple, (*touched, *adopt, *disown)):
            if (item in plan.owned) != (item in recorded) or (
                plan.baselines.get(item) != now_baselines.get(item)
            ):
                raise PlanError(f"the ledger changed for an item of {item[0]}; {AGAIN}")
    check_adopted(adopt, plan, observer)
    if set(disown) & {*touched, *adopt}:
        raise PlanError("an item cannot be given up and changed in one run; nothing was written")
    has_links = any(isinstance(op, (Link, Transfer)) for op in ops)
    now = links.by_place(wanted_links()) if has_links and wanted_links is not None else None
    granted = {_triple(grant.ref) for grant in grants}
    folders = _Folders()
    coming: set[str] = set()  # the folders that the ops so far make
    subjects: set[ItemRef] = set()
    owned = recorded | {_triple(ref) for ref in adopt}
    try:
        _check_grants(grants, ops, owned, observer, now)
        check_disown(disown, recorded, observer)
        for op, at in zip(ops, plan.places, strict=True):
            if isinstance(op, RecordBaseline):
                _check_records(op, plan, observer)
                continue
            strange = {_triple(ref) for ref in op.releases} - owned - granted
            if strange and not isinstance(op, (Link, Transfer)):  # `links` refuses them itself
                raise PlanError(
                    f"the plan removes an item of {min(strange)[0]} that all-agents does not own; "
                    "nothing was written"
                )
            if isinstance(op, EditFile):
                _check_file(op, at, config_dir)
                if has_links:
                    coming |= folders.above(op.path)
            elif isinstance(op, Transfer):
                links.check_shared(op, now)
                links.check_transfer(op, recorded)
            elif isinstance(op, Link):
                links.check_shared(op, now)
                check_unchanged(op, plan, recorded, observer)
                target_comes = op.target is not None and fsops.entry_key(op.target) in coming
                if op.through is not None:
                    links.check_through(op)
                links.check(
                    op,
                    backup.describe(op.link),
                    owned,
                    target_comes=target_comes,
                    granted=granted,
                )
                if op.target is not None:
                    coming.add(fsops.entry_key(op.link))
            elif op.subject not in subjects:
                _check_step(op, observer)
                subjects.add(op.subject)
            owned |= {_triple(ref) for ref in op.claims}
            owned -= {_triple(ref) for ref in op.releases}
        if now is not None:  # no entry that leads through a changing one appeared since the plan
            changes = [op for op in ops if isinstance(op, Link)]
            written = {fsops.entry_key(op.link) for op in changes}
            if problem := links.new_dependent(changes, now, written):
                raise PlanError(f"{problem}; {AGAIN}")
    except (LinkError, BackupError, OSError) as exc:
        raise PlanError(f"{exc}; {AGAIN}") from exc
