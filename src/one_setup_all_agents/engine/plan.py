"""Build a reviewable plan from the adapters' ops, and render it as text.

`build_plan` is the engine's half of planning: it asks every adapter, for every kind, with the
`owned` keys the ledger records for that tool and kind, then merges the results (docs/decisions/
0008, 0009, 0010). It reads the ledger and the adapters' own reads; it writes nothing.

An owned item is changed or removed only while it is as the ledger's baseline of it says
(docs/decisions/0027). Otherwise it becomes a `Conflict`, and the other items go on without it.

The source of truth (the config directory) is NOT read here. Whoever calls `build_plan` loads
the desired state and passes it in as `DesiredState` (one for all tools, or a mapping of tool id
to `DesiredState` when tools get different servers or skills). The loader is a later plan item.
"""

from __future__ import annotations

import os
import shlex
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path

from .._core.mask import (
    has_secret_argv,
    mask_args,
    mask_fallbacks,
    mask_name,
    mask_text,
    printable,
)
from .._core.named import Apart, mask_command
from ..adapters.base import ToolAdapter
from ..model import (
    EXECUTABLE_OPS,
    INSTRUCTIONS_KEY,
    Conflict,
    EditFile,
    Env,
    ItemRef,
    ItemValue,
    Kind,
    Link,
    McpServer,
    Observation,
    Op,
    Plan,
    RecordBaseline,
    RunCli,
    Scope,
    SkillRef,
    Transfer,
    Unsupported,
    WantedLink,
)
from . import baseline, fsops, journal, links, preflight
from .errors import PlanError


@dataclass(frozen=True)
class DesiredState:
    """The neutral desired state, per kind (docs/decisions/0009).

    `None` for a core kind (instructions, mcp, skills) means "not managed in this run": the kind
    is skipped. The optional kinds (hooks, permissions, memory) are always asked, so that a tool
    that cannot express them shows an `Unsupported` entry in the plan.
    """

    instructions: str | None = None
    mcp: Mapping[str, McpServer] | None = None
    skills: Sequence[SkillRef] | None = None
    hooks: object | None = None
    permissions: object | None = None
    memory: object | None = None
    mcp_disabled_here: frozenset[str] = frozenset()
    skill_exclusions: Sequence[SkillRef] = ()
    skill_switches: Sequence[SkillRef] = ()
    skill_switch_targets: Mapping[str, Path] = field(default_factory=dict)
    skill_visibility: Mapping[str, bool] = field(default_factory=dict)

    def items(self, kind: Kind) -> dict[str, ItemValue]:
        """The wanted value of every item of a core kind, by key. Empty for an unmanaged kind."""
        if kind is Kind.INSTRUCTIONS:
            return {} if self.instructions is None else {INSTRUCTIONS_KEY: self.instructions}
        if kind is Kind.MCP:
            return dict(self.mcp or {})
        if kind is Kind.SKILL_SWITCHES:
            return {skill.name: skill for skill in self.skill_switches}
        return {skill.name: skill for skill in self.skills or ()} if kind is Kind.SKILLS else {}


#: The order in which kinds are planned for each adapter.
KIND_ORDER = (
    Kind.INSTRUCTIONS,
    Kind.MCP,
    Kind.SKILLS,
    Kind.HOOKS,
    Kind.PERMISSIONS,
    Kind.MEMORY,
)
_CORE_KINDS = (Kind.INSTRUCTIONS, Kind.MCP, Kind.SKILLS)


def _state_for(desired: DesiredState | Mapping[str, DesiredState], tool: str) -> DesiredState:
    if isinstance(desired, Mapping):
        return desired.get(tool, DesiredState())
    return desired


DISABLE_REASON = (
    "this tool has no declared per-server disable switch. The local entry and ownership "
    "stay unchanged. Remove the tool from disabled_for to clear the request. To withdraw "
    "an owned entry, also leave the tool out of the target list in tools. Normal deletion "
    "and baseline guards apply."
)


def blocked_names(adapter: ToolAdapter, state: DesiredState) -> frozenset[str]:
    return frozenset() if adapter.mcp_disable_supported else state.mcp_disabled_here


def _partition(
    adapter: ToolAdapter,
    env: Env,
    state: DesiredState,
    real_owned: Collection[str],
    blocked: frozenset[str],
) -> tuple[DesiredState, list[Conflict]]:
    """Keep blocked names out of both sides of reconciliation, even on retries."""
    headers = set()
    if blocked.difference(real_owned):
        headers = {
            n.server
            for n in adapter.import_notes(env, Scope.GLOBAL)
            if n.field == "header" and not n.server_hidden and n.server not in real_owned
        }
    path = adapter.paths(env, Scope.GLOBAL).mcp
    conflicts = []
    for key in sorted(blocked):
        prefix = (
            "An unowned MCP server has literal headers and was left alone. "
            if key in headers
            else ""
        )
        conflicts.append(
            Conflict(
                adapter.id,
                Kind.MCP,
                mask_name(key),
                prefix + DISABLE_REASON,
                path,
                ItemRef(adapter.id, Kind.MCP, key),
                disable_blocked=True,
            )
        )
    return replace(state, mcp={k: v for k, v in state.mcp.items() if k not in blocked}), conflicts


def _plan_kind(
    adapter: ToolAdapter,
    env: Env,
    scope: Scope,
    kind: Kind,
    desired: DesiredState,
    owned: frozenset[str],
) -> list[Op]:
    if kind is Kind.INSTRUCTIONS:
        return adapter.plan_instructions(env, scope, desired.instructions, owned)
    if kind is Kind.MCP:
        return adapter.plan_mcp(env, scope, desired.mcp, owned)
    if kind is Kind.SKILLS:
        return adapter.plan_skills(env, scope, desired.skills, owned)
    if kind is Kind.SKILL_SWITCHES:
        return adapter.plan_skill_switches(
            env, scope, desired.skill_switches, desired.skills or (), owned,
            planned_targets=desired.skill_switch_targets,
            visibility=desired.skill_visibility,
        )
    method = {
        Kind.HOOKS: (adapter.plan_hooks, desired.hooks),
        Kind.PERMISSIONS: (adapter.plan_permissions, desired.permissions),
        Kind.MEMORY: (adapter.plan_memory, desired.memory),
    }[kind]
    return method[0](env, scope, method[1], owned)


def _where(ops: Iterable[Op], refs: Collection[ItemRef]) -> dict[ItemRef, Path | None]:
    """The file that each of `refs` would change in."""
    return {
        ref: op.storage if isinstance(op, RunCli) else op.path
        for op in ops
        if isinstance(op, (EditFile, RunCli))
        for ref in _changed_refs(op)
        if ref in refs
    }


def _changed_refs(op: Op) -> tuple[ItemRef, ...]:
    subject = (op.subject,) if isinstance(op, RunCli) and op.subject is not None else ()
    return tuple(dict.fromkeys((*op.claims, *op.releases, *subject)))


def _observe(
    adapter: ToolAdapter,
    env: Env,
    scope: Scope,
    kind: Kind,
    state: DesiredState,
    keys: Iterable[str],
) -> dict[ItemRef, Observation]:
    """The owned items `keys` of one tool and kind, each read once."""
    wanted = state.items(kind)
    seen = {}
    for key in sorted(keys):
        member = adapter.raw_member(env, scope, kind, key)
        view = adapter.owned_view(env, scope, kind, key, member=member, desired=wanted.get(key))
        seen[ItemRef(adapter.id, kind, key)] = Observation(member, view)
    return seen


def _unproven(
    adapter: ToolAdapter,
    env: Env,
    scope: Scope,
    ops: Iterable[Op],
    seen: Mapping[ItemRef, Observation],
    baselines: Mapping[tuple[str, str, str], object],
) -> dict[ItemRef, str]:
    """The owned items that `ops` would change although nothing proves that nobody else did, with
    the reason (`baseline.problem`)."""
    problems = {}
    for op in ops:
        if not isinstance(op, EXECUTABLE_OPS):
            continue
        for ref in _changed_refs(op):
            found = seen.get(ref)
            if found is None or found.view.agrees:
                continue

            def under(basis: str, ref: ItemRef = ref, found: Observation = found):
                return adapter.local_view(
                    env, scope, ref.kind, ref.key, member=found.member, basis=basis
                )

            why = baseline.problem(baselines.get((ref.tool, ref.kind.value, ref.key)), found, under)
            if why:
                problems[ref] = why
    return problems


def _plan_rest(
    adapter: ToolAdapter,
    env: Env,
    scope: Scope,
    kind: Kind,
    state: DesiredState,
    owned: frozenset[str],
    planned: Sequence[Op],
    problems: Mapping[ItemRef, str],
) -> list[Op]:
    """`planned` without the items in `problems`: a `Conflict` for each, and the rest of the kind
    planned again, because one op can change several items of a file."""
    keys = {ref.key for ref in problems}
    path = _where(planned, problems)
    ops: list[Op] = [
        Conflict(
            ref.tool, Kind.SKILLS if kind is Kind.SKILL_SWITCHES else kind, ref.key, why, path[ref]
        )
        for ref, why in problems.items()
    ]
    if kind is Kind.INSTRUCTIONS:  # one item: nothing is left to plan
        return ops + [op for op in planned if not isinstance(op, EXECUTABLE_OPS)]
    left = {key: value for key, value in state.items(kind).items() if key not in keys}
    if kind is Kind.MCP:
        rest = replace(state, mcp=left)
    elif kind is Kind.SKILL_SWITCHES:
        rest = replace(
            state,
            skill_switches=tuple(left.values()),
            skills=tuple(skill for skill in state.skills or () if skill.name not in keys),
        )
    else:
        rest = replace(state, skills=tuple(left.values()))
    retry = _plan_kind(adapter, env, scope, kind, rest, owned - keys)
    lost = tuple(
        (ref, text)
        for op in planned
        if isinstance(op, Unsupported)
        for ref, text in op.global_gaps
        if ref in problems
    )
    if lost:
        for i, op in enumerate(retry):
            if isinstance(op, Unsupported) and (op.global_gaps or op.other_gaps):
                retry[i] = replace(
                    op,
                    global_gaps=op.global_gaps + lost,
                    reason="; ".join([op.reason, *(text for _, text in lost)]),
                )
                break
        else:
            retry.append(Unsupported(adapter.id, kind, "; ".join(t for _, t in lost), lost))
    return ops + retry


#: How often one kind is planned when its items keep changing meanwhile.
_TRIES = 3


def _plan_owned(
    adapter: ToolAdapter,
    env: Env,
    scope: Scope,
    kind: Kind,
    state: DesiredState,
    owned: frozenset[str],
    baselines: Mapping[tuple[str, str, str], object],
    overrides: frozenset[str] = frozenset(),
) -> tuple[list[Op], dict[ItemRef, Observation], dict[ItemRef, str]]:
    """The ops of one core kind, what they were planned from, and the links that may not change.

    The items that may not change are planned around, and that reads the tool a second time. What
    was compared with the baselines must still be there then, or an edit from in between would count
    as what `sync` itself left.
    """
    filtered, allowed, conflicts = state, owned | overrides, []
    if kind is Kind.MCP and scope is Scope.GLOBAL and (blocked := blocked_names(adapter, state)):
        filtered, conflicts = _partition(adapter, env, state, owned, blocked)
        allowed -= blocked
    for _ in range(_TRIES):
        planned = _plan_kind(adapter, env, scope, kind, filtered, allowed)
        seen = _observe(adapter, env, scope, kind, state, owned)
        problems = _unproven(adapter, env, scope, planned, seen, baselines)
        links_of = {ref for op in planned if isinstance(op, Link) for ref in _changed_refs(op)}
        held = {ref: problems.pop(ref) for ref in links_of & problems.keys()}
        if not problems:
            return [*conflicts, *planned], seen, held
        planned = _plan_rest(adapter, env, scope, kind, filtered, allowed, planned, problems)
        if _observe(adapter, env, scope, kind, state, owned) == seen:
            return [*conflicts, *planned], seen, held
    raise PlanError(
        f"the {kind.value} items of {adapter.id} keep changing while they are compared; "
        f"{preflight.AGAIN}"
    )


def _baselines_to_record(
    items: Mapping[ItemRef, Observation],
    baselines: Mapping[tuple[str, str, str], object],
    ops: Iterable[Op],
) -> list[Op]:
    """The owned items that agree on both sides and whose baseline does not say so yet. What `ops`
    change is recorded with that change."""
    changing = {
        ref
        for op in ops
        if isinstance(op, (*EXECUTABLE_OPS, Transfer))
        for ref in (*op.claims, *op.releases)
    }
    changing.update(op.subject for op in ops if isinstance(op, Conflict) and op.disable_blocked)
    groups: dict[tuple[str, Kind], list[tuple[ItemRef, str, str]]] = {}
    for ref, found in items.items():
        now = None if ref in changing else baseline.agreed(found.view)
        if now is not None and now != baselines.get((ref.tool, ref.kind.value, ref.key)):
            row = (ref, now["basis"], now["view"])
            groups.setdefault((ref.tool, ref.kind), []).append(row)
    return [RecordBaseline(tuple(rows)) for rows in groups.values()]


def runcli_has_secret(op: RunCli) -> bool:
    """Check both commands before the engine records them in the journal."""
    return has_secret_argv(op.argv) or has_secret_argv(op.inverse_argv)


def _refused_runcli(ops: Sequence[Op], i: int, tool: str, kind: Kind) -> tuple[tuple, Conflict]:
    """The Conflict for a held-back command. A command without a claim (the remove half of a
    replacement) is keyed by the next command that has one, so a server gets one conflict."""
    op = ops[i]
    ref = next(iter(op.claims + op.releases), op.subject)
    for later in ops[i + 1 :]:
        if ref is not None:
            break
        if isinstance(later, RunCli):
            ref = next(iter(later.claims + later.releases), None)
    item = mask_name(ref.key) if ref else mask_text(op.description)
    reason = (
        secret_conflict_reason(item)
        if runcli_has_secret(op)
        else "not run: another command for this tool in the same plan holds a secret-looking "
        "value; fix that one first"
    )
    identity = (ref.tool, ref.kind, ref.key) if ref else (tool, kind, op.description)
    conflict = Conflict(
        tool=ref.tool if ref else tool,
        kind=ref.kind if ref else kind,
        key=item,
        reason=reason,
        subject=ref,
    )
    return identity, conflict


def _hold_back(planned_ops: Sequence[Op], tool: str, kind: Kind) -> list[Op]:
    """Replace every command of one tool and kind with a Conflict, keeping the other ops.

    A replacement is a remove plus an add, and running only the remove would delete the
    server, so all of them are held back. One Conflict per server (by its original name, not
    the masked one); the direct secret reason wins over "not run".
    """
    out: list[Op] = []
    slot: dict[tuple, int] = {}  # original identity -> index of its Conflict in `out`
    for i, op in enumerate(planned_ops):
        if not isinstance(op, RunCli):
            out.append(op)
            continue
        where, conflict = _refused_runcli(planned_ops, i, tool, kind)
        at = slot.get(where)
        if at is None:
            slot[where] = len(out)
            out.append(conflict)
        elif out[at].reason.startswith("not run") and not conflict.reason.startswith("not run"):
            out[at] = conflict
    return out


def secret_conflict_reason(item: str) -> str:
    """Return the Conflict reason for a RunCli argument that looks like a secret."""
    return (
        f"an argument of {item} looks like a secret; if it is a secret, "
        "move it to an environment variable; if it is not (for example a long server name), "
        "shorten or split it"
    )


def build_plan(
    env: Env,
    adapters: Iterable[ToolAdapter],
    desired: DesiredState | Mapping[str, DesiredState],
    *,
    scope: Scope = Scope.GLOBAL,
    kinds: Iterable[Kind] | None = None,
    consumers: Iterable[ToolAdapter] | None = None,
    skill_keys: Collection[str] | None = None,
    skill_ops: Sequence[Op] = (),
) -> Plan:
    """Ask each adapter to plan `desired` and merge the results into one `Plan`.

    `desired` is one `DesiredState` for every adapter, or a mapping of adapter id to its own
    (an adapter missing from the mapping gets nothing planned for the core kinds). `kinds`
    limits the kinds asked (default: all, in `KIND_ORDER`). Links to one entry from several
    adapters are merged (`merge_links`). The ops are in the order they run (`preflight.ordered`):
    CLI steps first, and within one phase adapter by adapter, kind by kind. Two ops that meet in one
    place are composed or refused by `preflight.finalize`. This plan is provisional until
    that step, which must precede confirmation (0041).

    `consumers` are all enabled and installed tools (default: `adapters`), also those that are not
    selected for writing, and `desired` covers them too. Nothing is planned for them; they only
    protect the skill links they want (docs/decisions/0027).

    Owned items that agree with the shared config and have no baseline yet become `RecordBaseline`
    work. The plan keeps what it read of the owned items (`Plan.observed`), so nobody reads them
    again.

    Raises `PlanError` when the items of a tool keep changing while they are read.

    Pure: reads the ledger and the tools' current state, writes nothing. A second call right
    after a successful apply returns an empty plan when there are no conflicts (idempotence is
    part of the adapter contract).
    """
    wanted = set(kinds if kinds is not None else KIND_ORDER)
    adapters = list(adapters)
    everyone = adapters if consumers is None else [*consumers]
    if scope is Scope.GLOBAL and Kind.SKILLS in wanted:
        wanted.add(Kind.SKILL_SWITCHES)
    checks_skills = scope is Scope.GLOBAL and Kind.SKILL_SWITCHES in wanted
    wants = link_consumers(env, everyone, desired, scope=scope) if (
        Kind.SKILLS in wanted or checks_skills
    ) else []
    known: dict = {}
    readers = links.by_place(wants, known) if checks_skills and any(
        _state_for(desired, a.id).skill_exclusions for a in adapters
    ) else {}
    tables = journal.tables(env.state_dir)  # read once: the whole plan fits it
    ledger, baselines = frozenset(tables[journal.OWNED]), tables[journal.BASELINE]
    ops: list[Op] = []
    items: dict[ItemRef, Observation] = {}
    held: dict[ItemRef, str] = {}  # the links that may not change, for `merge_links`
    gaps: dict[ItemRef, tuple[str, ...]] = {}
    places: dict[ItemRef, str] = {}
    switches: dict[ItemRef, ItemValue] = {}
    for adapter in adapters:
        state = _state_for(desired, adapter.id)
        for kind in KIND_ORDER:
            if kind not in wanted:
                continue
            if kind in _CORE_KINDS and getattr(state, kind.value) is None:
                continue
            owned = frozenset(key for *of, key in ledger if of == [adapter.id, kind.value])
            if kind is Kind.SKILLS and skill_keys is not None:
                state = replace(
                    state, skills=tuple(skill for skill in state.skills if skill.name in skill_keys)
                )
                owned = owned.intersection(skill_keys)
            if kind in _CORE_KINDS:
                planned_ops, seen, blocked = _plan_owned(
                    adapter, env, scope, kind, state, owned, baselines
                )
                items.update(seen)
                held.update(blocked)
            else:
                planned_ops = _plan_kind(adapter, env, scope, kind, state, owned)
            if any(isinstance(op, RunCli) and runcli_has_secret(op) for op in planned_ops):
                planned_ops = _hold_back(planned_ops, adapter.id, kind)
            ops.extend(planned_ops)
    if Kind.SKILLS in wanted:
        ops = merge_links(ops, wants, ledger, held)
    if checks_skills:
        physical = [*skill_ops, *ops]
        written = {
            fsops.entry_key(op.link, known): op.target for op in physical
            if isinstance(op, Link)
        }
        for adapter in adapters:
            state = _state_for(desired, adapter.id)
            if state.skills is None:
                continue
            state, ineffective, shared = _shared_exclusions(adapter, env, state, readers, known)
            gaps.update(ineffective)
            places.update(shared)
            if not adapter.skill_disable_supported:
                continue
            candidates = (*state.skills, *state.skill_switches)
            visibility = {skill.name: True for skill in state.skills}
            visibility.update((skill.name, False) for skill in state.skill_switches)
            kind = Kind.SKILL_SWITCHES
            owned = frozenset(key for *of, key in ledger if of == [adapter.id, kind.value])
            if skill_keys is not None:
                state = replace(
                    state,
                    skills=tuple(skill for skill in state.skills if skill.name in skill_keys),
                    skill_switches=tuple(
                        skill for skill in state.skill_switches if skill.name in skill_keys
                    ),
                )
                owned = owned.intersection(skill_keys)
            state, guarded, conflicts = _guard_skill_switches(
                adapter.id, state, shared, readers, written, physical
            )
            planned_targets = {
                want.ref.key: target
                for want in adapter.wanted_links(env, scope, candidates)
                if (target := written.get(fsops.entry_key(want.link, known))) is not None
            }
            state = replace(
                state, skill_switch_targets=planned_targets, skill_visibility=visibility
            )
            switches.update(
                (ItemRef(adapter.id, kind, key), skill)
                for key, skill in state.items(kind).items()
            )
            planned, seen, _ = _plan_owned(
                adapter, env, scope, kind, state, owned - guarded, baselines
            )
            ops += [*conflicts, *planned]
            items.update(seen)
    ops += _baselines_to_record(items, baselines, ops)
    return Plan(
        preflight.ordered(env, ops),
        owned=ledger,
        baselines=baselines,
        observed=items,
        wanted={**wanted_items([*adapters, *everyone], desired), **switches},
        skill_exclusion_gaps=gaps,
        skill_switch_places=places,
    )


def _shared_exclusions(
    adapter: ToolAdapter,
    env: Env,
    state: DesiredState,
    readers: Mapping[str, list[WantedLink]],
    known: dict,
) -> tuple[DesiredState, dict[ItemRef, tuple[str, ...]], dict[ItemRef, str]]:
    """A native switch is needed only while another tool wants the same entry."""
    excluded = {skill.name: skill for skill in state.skill_exclusions}
    switches = []
    gaps = {}
    places = {}
    for want in adapter.wanted_links(env, Scope.GLOBAL, state.skill_exclusions):
        place = fsops.entry_key(want.link, known)
        others = {reader.ref.tool for reader in readers.get(place, ())} - {adapter.id}
        if not others:
            continue
        if adapter.skill_disable_supported:
            switches.append(excluded[want.ref.key])
            places[replace(want.ref, kind=Kind.SKILL_SWITCHES)] = place
        else:
            gaps[want.ref] = tuple(sorted(others))
    return replace(state, skill_switches=tuple(switches)), gaps, places


def _guard_skill_switches(
    tool: str,
    state: DesiredState,
    places: Mapping[ItemRef, str],
    readers: Mapping[str, list[WantedLink]],
    written: Mapping[str, Path | None],
    physical_ops: Sequence[Op],
) -> tuple[DesiredState, set[str], list[Conflict]]:
    """Do not turn off an entry whose current or planned target is unsafe to reconcile."""
    guarded = set()
    conflicts = []
    for skill in state.skill_switches:
        place = places[ItemRef(tool, Kind.SKILL_SWITCHES, skill.name)]
        others = [want for want in readers[place] if want.ref.tool != tool]
        path = others[0].link
        already = [
            op for op in physical_ops if isinstance(op, Conflict) and op.kind is Kind.SKILLS
            and op.path is not None and fsops.entry_key(op.path) == place
        ]
        if already:
            guarded.add(skill.name)
            if not any(conflict.tool == tool for conflict in already):
                conflicts.append(Conflict(tool, Kind.SKILLS, skill.name, already[0].reason, path))
            continue
        final = written.get(place)
        if final is not None and all(fsops.same_target(final, want.target) for want in others):
            continue
        problem = next(
            (reason for want in others if (reason := links.unmet(path, want.target))), None
        )
        if problem:
            guarded.add(skill.name)
            if problem != "it is gone":
                reason = f"cannot disable the shared entry: {problem}"
                conflicts.append(Conflict(tool, Kind.SKILLS, skill.name, reason, path))
    return replace(
        state, skill_switches=tuple(s for s in state.skill_switches if s.name not in guarded)
    ), guarded, conflicts


def plan_items(
    env: Env,
    adapter: ToolAdapter,
    kind: Kind,
    desired: DesiredState,
    approved: Collection[str],
    shown: Mapping[ItemRef, Observation],
    *,
    guarded: Collection[str] = (),
    scope: Scope = Scope.GLOBAL,
) -> Plan:
    """The plan for the items of one tool and kind that a person decided on (docs/decisions/0026).

    `approved` are the items that may be written, whether or not all-agents owns them and whatever
    their baseline says: the person saw how they are now. `desired` holds only those of them that
    the tool must have afterwards; the others are removed. The adapter is asked about nothing else,
    so every other item stays as it is.

    Guarded MCP names share the native transform but use ordinary ownership and baselines.
    Finalize the combined batch before showing it for confirmation (0041).

    `shown` is how each chosen item was when the person decided. `PlanError` when one is not so any
    more, because then the decision was about something else.
    """
    ops: list[Op] = []
    tables = journal.tables(env.state_dir)
    allowed = frozenset(approved)
    if kind is Kind.MCP and scope is Scope.GLOBAL:
        blocked = blocked_names(adapter, desired) & allowed
        if blocked:
            real = {
                key
                for tool, k, key in tables[journal.OWNED]
                if tool == adapter.id and k == kind.value
            }
            desired, ops = _partition(adapter, env, desired, real, blocked)
            allowed -= blocked
    if guarded:
        if kind is not Kind.MCP or allowed.intersection(guarded):
            raise PlanError("invalid guarded MCP scope")
        owned = frozenset(
            key for key in guarded if (adapter.id, kind.value, key) in tables[journal.OWNED]
        )
        guarded_ops, seen, _ = _plan_owned(
            adapter, env, scope, kind, desired, owned, tables[journal.BASELINE], overrides=allowed
        )
        ops += guarded_ops
        if any(isinstance(op, RunCli) and runcli_has_secret(op) for op in ops):
            ops = _hold_back(ops, adapter.id, kind)
        ops += _baselines_to_record(seen, tables[journal.BASELINE], ops)
    elif allowed:
        ops += _plan_kind(adapter, env, scope, kind, desired, allowed)
        if any(isinstance(op, RunCli) and runcli_has_secret(op) for op in ops):
            ops = _hold_back(ops, adapter.id, kind)
    for ref, found in shown.items():
        if adapter.raw_member(env, scope, ref.kind, ref.key) != found.member:
            raise PlanError(f"an item of {ref.tool} changed since it was shown; {preflight.AGAIN}")
    return Plan(
        ops,
        owned=frozenset(tables[journal.OWNED]),
        baselines=tables[journal.BASELINE],
        observed=dict(shown),
    )


def wanted_items(
    adapters: Iterable[ToolAdapter], desired: DesiredState | Mapping[str, DesiredState]
) -> dict[ItemRef, ItemValue]:
    """What `desired` wants of every item of `adapters`, in the core kinds."""
    return {
        ItemRef(adapter.id, kind, key): value
        for adapter in adapters
        for kind in _CORE_KINDS
        for key, value in _state_for(desired, adapter.id).items(kind).items()
    }


# -- links that several tools use (docs/decisions/0007, 0012, 0027) ------------------------------


def link_consumers(
    env: Env,
    adapters: Iterable[ToolAdapter],
    desired: DesiredState | Mapping[str, DesiredState],
    *,
    scope: Scope = Scope.GLOBAL,
) -> list[WantedLink]:
    """Every skill link that `adapters` want to exist, whether or not they plan an op for it."""
    wants: list[WantedLink] = []
    for adapter in adapters:
        skills = _state_for(desired, adapter.id).skills
        if skills is not None:
            wants += adapter.wanted_links(env, scope, skills)
    return wants


def _union(a: tuple[ItemRef, ...], b: tuple[ItemRef, ...]) -> tuple[ItemRef, ...]:
    return a + tuple(r for r in b if r not in a)


def _tools(refs: Iterable[ItemRef]) -> str:
    return ", ".join(sorted({ref.tool for ref in refs}))


def _blocked(refs: Iterable[ItemRef], path: Path, reason: str) -> list[Op]:
    """One `Conflict` per item, so that nothing is written at `path`."""
    items = list(dict.fromkeys(refs))
    if not items:  # an op without claims and releases must not disappear silently
        items = [ItemRef("engine", Kind.SKILLS, os.path.basename(str(path)))]
    return [Conflict(ref.tool, ref.kind, ref.key, reason, path) for ref in items]


#: A repair: an entry that leads through an entry that changes is pointed straight at its folder
#: (docs/decisions/0040).
REPAIR = (
    "point it straight at the shared skill folder: it leads through {through}, which this run "
    "{removes}"
)
#: Why the entry that another one leads through stays as it is (docs/decisions/0040).
_REACHED = "not changed: {tools} {reach} this skill through this entry, from {entry}"
BLOCK_FOREIGN = (
    f"{_REACHED}, and all-agents did not make that entry. Point it at the shared skill folder or "
    "remove it, then run the command again"
)
BLOCK_SCOPE = f"{_REACHED}. Run `all-agents sync`, which settles both"
BLOCK_UNMET = f"{_REACHED}, but {{problem}}"
BLOCK_TARGETS = f"{_REACHED}, and want different folders there"
BLOCK_RESTORE = f"{_REACHED}, and that entry could not be put back by an undo: {{problem}}"
BLOCK_UNREADABLE = (
    "not changed: it cannot be told whether another tool reaches this skill through this entry "
    "({problem})"
)


def _moves(
    releases: Sequence[ItemRef], claims: Sequence[ItemRef], owned: Collection[tuple[str, str, str]]
) -> str:
    """Who releases a shared entry, who keeps it and who takes it over, in words."""
    keep = [ref for ref in claims if (ref.tool, ref.kind.value, ref.key) in owned]
    take = [ref for ref in claims if ref not in keep]
    moves = [f"{_tools(releases)} releases"] if releases else []
    moves += [f"{_tools(keep)} keeps"] if keep else []
    moves += [f"{_tools(take)} takes over"] if take else []
    return ", ".join(moves)


def _transfer(removal: Link, owned: Collection[tuple[str, str, str]]) -> list[Op]:
    """A withdrawal of an entry that other tools still want: only the ownership moves.

    It is ledger-only work, so it needs no baseline: the entry stays as it is. If the entry is not
    as every remaining tool needs it, the withdrawal is a `Conflict`: it neither removes nor repairs
    the entry.
    """
    wants = links.remaining(removal)
    stay = tuple(dict.fromkeys(want.ref for want in wants))
    problem = links.unmet(removal.link, wants[0].target)  # they all want the same folder
    if problem:
        reason = f"not withdrawn: {_tools(stay)} still uses this entry, but {problem}"
        return _blocked(removal.releases, removal.link, reason)
    moves = _moves(removal.releases, stay, owned)
    return [
        Transfer(
            link=removal.link,
            target=wants[0].target,
            description=f"keep the shared link, only the ownership changes: {moves} "
            f"({removal.description})",
            claims=stay,
            releases=removal.releases,
            consumers=removal.consumers,
        )
    ]


def _at_one_place(
    planned: Sequence[Link | Conflict],
    wants: Sequence[WantedLink],
    owned: Collection[tuple[str, str, str]],
    held: Mapping[ItemRef, str],
) -> list[Op]:
    """The ops for one entry on disk, from what the tools planned and what all tools want there."""
    ops = [op for op in planned if isinstance(op, Link)]
    conflicts = [op for op in planned if isinstance(op, Conflict)]
    path = planned[0].link if isinstance(planned[0], Link) else planned[0].path
    claims: tuple[ItemRef, ...] = ()
    releases: tuple[ItemRef, ...] = ()
    for op in ops:
        claims, releases = _union(claims, op.claims), _union(releases, op.releases)
    stay = [want for want in wants if want.ref not in releases]
    makes = [op for op in ops if op.target is not None]
    targets = [op.target for op in makes] + [want.target for want in stay]
    if any(not fsops.same_target(targets[0], target) for target in targets[1:]):
        asking = [*claims, *(want.ref for want in stay)]
        reported = [c.subject or ItemRef(c.tool, c.kind, c.key) for c in conflicts]
        reason = f"{_tools(asking)} want different folders at this path; nothing is written there"
        return _blocked([*asking, *releases, *reported], path, reason)
    if not ops:
        return conflicts
    op = replace(
        (makes or ops)[0],
        claims=claims,
        releases=releases,
        affected=tuple(dict.fromkeys(pair for op in ops for pair in op.affected)),
        consumers=tuple(wants),
    )
    if not makes and stay:
        return _transfer(op, owned) + conflicts
    unproven = {ref: held[ref] for ref in (*claims, *releases) if ref in held}
    if unproven:
        other = f"{_tools(unproven)} uses this entry too, and there it was changed; left alone"
        return [
            Conflict(ref.tool, ref.kind, ref.key, unproven.get(ref, other), path)
            for ref in dict.fromkeys((*claims, *releases))
        ] + conflicts
    problem = links.unreadable(path)
    if problem is None:
        problem = fsops.recreate_problem(path)
        problem = problem and f"an undo could not put this entry back: {problem}"
    if problem:
        return _blocked((*claims, *releases), path, f"{problem}; left alone") + conflicts
    if makes:
        allowed = [m.allow_copy_fallback for m in makes] + [w.allow_copy_fallback for w in stay]
        leaving = f" ({_tools(releases)} releases it)" if releases else ""
        op = replace(op, allow_copy_fallback=all(allowed), description=f"{op.description}{leaving}")
    return [op, *conflicts]


def _why_no_repair(
    found: links.Dependent,
    owned: Collection[tuple[str, str, str]],
    held: Mapping[ItemRef, str],
    transfer: Transfer | None,
    repairable: Collection[str] | None,
) -> str | None:
    """Why the entry of `found` may not be pointed straight at its folder; None when it may."""
    entry, wants = found.wants[0].link, found.wants
    refs = [want.ref for want in wants]
    says = {"tools": _tools(refs), "reach": "reaches" if len(refs) == 1 else "reach"}
    says["entry"] = entry
    if any(not fsops.same_target(wants[0].target, want.target) for want in wants):
        return BLOCK_TARGETS.format(**says)
    # a repair only shortens a way that works; it never changes which folder a tool sees
    if problem := links.unmet(entry, wants[0].target):
        return BLOCK_UNMET.format(**says, problem=problem)
    # only those that keep it: a tool that releases it can have another record of it
    if reason := next((held[ref] for ref in refs if ref in held), None):
        return reason
    if transfer is None and not any((r.tool, r.kind.value, r.key) in owned for r in refs):
        return BLOCK_FOREIGN.format(**says)
    if problem := links.unreadable(entry) or fsops.recreate_problem(entry):
        return BLOCK_RESTORE.format(**says, problem=problem)
    # last: `sync` is named only when it would settle this
    if repairable is not None and not {ref.tool for ref in refs} <= set(repairable):
        return BLOCK_SCOPE.format(**says)
    return None


def _repair(
    found: links.Dependent,
    through: Link,
    transfer: Transfer | None,
    owned: Collection[tuple[str, str, str]],
) -> Link:
    wants = found.wants
    words = REPAIR.format(
        through=through.link,
        removes="removes" if through.target is None else "points at another folder",
    )
    if transfer is None:  # only its owners claim it: a repair takes nothing over
        claims = tuple(
            w.ref for w in wants if (w.ref.tool, w.ref.kind.value, w.ref.key) in owned
        )
        releases: tuple[ItemRef, ...] = ()
    else:  # with the claims and releases of the transfer, so that no entry is left without owner
        claims, releases = transfer.claims, transfer.releases
        words = f"{words} ({_moves(releases, claims, owned)})"
    return Link(
        wants[0].link,
        wants[0].target,
        words,
        all(want.allow_copy_fallback for want in wants),
        claims=claims,
        releases=releases,
        consumers=wants,
        through=through.link,
    )


def _settle_dependents(
    ops: list[Op],
    wanted: Mapping[str, Sequence[WantedLink]],
    owned: Collection[tuple[str, str, str]],
    held: Mapping[ItemRef, str],
    repairable: Collection[str] | None,
    known: dict,
) -> list[Op]:
    """`ops` with the entries that lead through an entry that `ops` remove or point elsewhere.

    Such an entry is pointed straight at its folder before that op runs, or the op is blocked
    with a `Conflict` (docs/decisions/0040).
    """
    keys = {
        id(op): fsops.entry_key(op.link, known) for op in ops if isinstance(op, (Link, Transfer))
    }
    transfers = {keys[id(op)]: op for op in ops if isinstance(op, Transfer)}
    blocked: dict[int, str] = {}  # id of a breaking op -> the first reason against it
    while True:  # an op that is blocked leaves its entry to be looked at like the others
        live = [op for op in ops if id(op) not in blocked]
        written = {keys[id(op)] for op in live if isinstance(op, Link)}
        repairs: list[links.Dependent] = []
        before = len(blocked)
        for found in links.dependents(live, wanted, written, known):
            if found.problem is not None:
                reason = BLOCK_UNREADABLE.format(problem=found.problem)
                stops = [op for op in live if links.breaks(op) and links.concerns(found, op)]
            else:
                transfer = transfers.get(found.place)
                reason = _why_no_repair(found, owned, held, transfer, repairable)
                stops = found.through if reason else ()
                if not reason:
                    repairs.append(found)
            for op in stops:
                blocked.setdefault(id(op), reason)
        if len(blocked) == before:
            break
    # farthest first: else the entry on the way of another one moves before that one was checked
    places = {found.place for found in repairs}
    made = {
        found.place: _repair(found, found.through[0], transfers.get(found.place), owned)
        for found in sorted(repairs, key=lambda found: -len(found.way & places))
    }
    prepared = {keys[id(op)] for found in repairs for op in found.through}
    out: list[Op] = []
    placed = False
    for op in ops:
        if id(op) in blocked:
            out += _blocked((*op.claims, *op.releases), op.link, blocked[id(op)])
            continue
        if not placed and isinstance(op, Link) and keys[id(op)] in prepared:
            out += made.values()  # before the first op that they prepare
            placed = True
        if not (isinstance(op, Transfer) and keys[id(op)] in made):
            out.append(op)
    return out


def merge_links(
    ops: Sequence[Op],
    consumers: Iterable[WantedLink] = (),
    owned: Collection[tuple[str, str, str]] = frozenset(),
    held: Mapping[ItemRef, str] | None = None,
    repairable: Collection[str] | None = None,
) -> list[Op]:
    """Turn the `Link` ops for one entry on disk into one op that is right for every tool.

    Entries are matched by `fsops.entry_key`, so a parent folder that is a link is no second place.
    `consumers` are the links that all enabled and installed tools want, also tools that are not
    selected for writing (`link_consumers`); `owned` words the preview and says which entries may
    be repaired. `held` are the items that may not change, with the reason: nothing is written at
    their entries. `repairable` are the tools whose entries may be repaired; None means any tool.

    - All remove, and nobody wants the entry: one removal with the releases of all.
    - All that want it want the same folder: one op that makes it, with the claims and releases of
      the planning tools. `allow_copy_fallback` stays on only if every tool allows it.
    - Some remove, and the rest have nothing to do: only the ownership moves (`_transfer`).
    - Different folders, an entry that cannot be read, a withdrawal while the entry is not as
      another tool needs it, or a link that could not be put back: a `Conflict` for the items, and
      nothing is written.
    - A wanted entry that leads through an entry that is removed or pointed elsewhere is pointed
      straight at its folder first, or that op is a `Conflict` (`_settle_dependents`).
    """
    known: dict = {}  # what the file system said, for all the entries of this look
    places: dict[str, list[Link | Conflict]] = {}
    keys: list[str | None] = []
    for op in ops:
        path = None
        if isinstance(op, Link):
            path = op.link
        elif isinstance(op, Conflict) and op.kind is Kind.SKILLS:
            path = op.path
        key = None if path is None else fsops.entry_key(path, known)
        keys.append(key)
        if key is not None:
            places.setdefault(key, []).append(op)
    wanted = links.by_place(consumers, known) if places else {}
    out: list[Op] = []
    for op, key in zip(ops, keys, strict=True):
        if key is None:
            out.append(op)
        elif key in places:  # the first op for this entry: settle all of them here
            out += _at_one_place(places.pop(key), wanted.get(key, ()), owned, held or {})
    return _settle_dependents(out, wanted, owned, held or {}, repairable, known)


# -- rendering -----------------------------------------------------------------------------------


def _argv(argv: Sequence[str], apart: Apart) -> str:
    return shlex.join(mask_command(mask_args(argv, canonical=True), apart))


def _describe(op: Op, number: int, apart: Apart) -> str:
    if isinstance(op, EditFile):
        how = "create" if op.expect_sha256 is None else "edit"
        tag = " [sensitive]" if op.sensitive else ""
        return f"{number}. {how} file {op.path}{tag}: {op.description}"
    if isinstance(op, Link):
        if op.target is None:
            return f"{number}. remove link {op.link}: {op.description}"
        fallback = " (copy if linking fails)" if op.allow_copy_fallback else ""
        return f"{number}. link {op.link} -> {op.target}{fallback}: {op.description}"
    if isinstance(op, RunCli):
        return (
            f"{number}. run {_argv(op.argv, apart)}: {op.description}\n"
            f"     inverse: {_argv(op.inverse_argv, apart)}"
        )
    if isinstance(op, Transfer):
        return f"{number}. no change on disk at {op.link}: {op.description}"
    if isinstance(op, RecordBaseline):
        ref = op.refs[0]
        names = ", ".join(printable(mask_name(ref.key)) for ref in op.refs)
        return (
            f"{number}. no change in the tool: record that {ref.tool} {ref.kind.value} agrees with "
            f"the shared config: {names}"
        )
    raise TypeError(f"not an executable op: {type(op).__name__}")


def work_lines(plan: Plan) -> list[str]:
    """Every file, link and command of `plan`, in the order they run. Not masked yet."""
    apart = Apart()  # for all lines: an inverse can hold the value that another step replaces
    return [_describe(op, i, apart) for i, op in enumerate(plan.work, 1)]


def render_plan(plan: Plan) -> str:
    """Render a plan as human-readable text for the dry run. Secrets are masked.

    Shows what would run (in order), then conflicts (left alone) and unsupported kinds. File
    contents are never shown. Every line passes through the mask.
    """
    executable = plan.work
    conflicts = [op for op in plan.ops if isinstance(op, Conflict)]
    unsupported = [op for op in plan.ops if isinstance(op, Unsupported)]
    lines = [
        f"Plan: {len(executable)} change(s), {len(conflicts)} conflict(s), "
        f"{len(unsupported)} unsupported"
    ]
    if executable:
        lines.append("To run:")
        lines.extend(f"  {line}" for line in work_lines(plan))
    if conflicts:
        lines.append("Conflicts (left alone, not changed):")
        for op in conflicts:
            where = f" at {op.path}" if op.path else ""
            key = mask_name(op.key)  # a server name may itself be a credential
            lines.append(f"  - {op.tool} {op.kind.value} '{key}'{where}: {op.reason}")
    if unsupported:
        lines.append("Not supported by the tool (shown so the gap is visible):")
        lines.extend(f"  - {op.tool} {op.kind.value}: {op.reason}" for op in unsupported)
    if not (executable or conflicts):
        lines.append("Nothing to do.")
    # each entry on its own: a stray quote in one entry can never hide the entries after it
    text = "\n".join(mask_fallbacks(line) for line in lines)
    return "\n".join(mask_text(line) for line in text.split("\n")) + "\n"
