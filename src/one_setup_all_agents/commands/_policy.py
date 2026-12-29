"""Resolve-only MCP policy choices and their ordinary-sync evidence (0042)."""

from __future__ import annotations

import os
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING

from .._core.mask import mask_name
from ..adapters import all_adapters
from ..adapters._common import sha256_hex, stored_bytes
from ..adapters.base import ConfigUnreadable
from ..config_source import MCP_NAME, desired_for
from ..drift.classify import conflict_ref
from ..drift.resolve import Choice, Decision, Refused
from ..engine import fsops, journal, preflight
from ..engine.errors import PlaceError, PlanError
from ..engine.plan import DISABLE_REASON, blocked_names, build_plan
from ..model import UNKNOWN, EditFile, Kind, RecordBaseline, RunCli, Scope

if TYPE_CHECKING:
    from ._decide import World


def targets(world: World, entry):
    return {
        t: a
        for t, a in sorted(world.adapters.items())
        if Kind.MCP in a.capabilities and (entry.tools is None or t in entry.tools)
    }


def switchless(world, entry):
    return tuple(t for t, a in targets(world, entry).items() if not a.mcp_disable_supported)


def candidate(world, ref, decision):
    entry = world.source.servers.get(ref.key)
    if (
        decision.choice not in (Choice.DISABLE, Choice.ENABLE)
        or not entry
        or ref.tool != world.tool
        or ref.tool not in targets(world, entry)
        or decision.origin is not None
        or mask_name(ref.key) != ref.key
    ):
        raise Refused("not an applicable readable shared server")
    disabled = entry.disabled_for
    on = entry.server.enabled
    disabling = decision.choice is Choice.DISABLE
    required = switchless(world, entry) if disabling and decision.scope == "global" else ()
    answers = dict(decision.answers)
    if (
        len(answers) != len(decision.answers)
        or set(answers) != set(required)
        or not set(answers.values()) <= {"remove", "keep"}
    ):
        raise Refused("answer remove or keep exactly once for every applicable switchless tool")
    if len(set(answers.values())) > 1:
        raise Refused("mixed remove and keep answers cannot be represented; choose again")
    if decision.scope == "here" and on:
        if disabling and world.adapter.mcp_disable_supported and ref.tool not in disabled:
            disabled += (ref.tool,)
        elif not disabling:
            disabled = tuple(t for t in disabled if t != ref.tool)
    elif decision.scope == "global" and disabling == on:
        if "keep" in answers.values():
            disabled = tuple(t for t in disabled if t not in required)
            disabled += tuple(
                t
                for t, a in targets(world, entry).items()
                if a.mcp_disable_supported and t not in disabled
            )
        else:
            on = not disabling
    result = replace(entry, server=replace(entry.server, enabled=on), disabled_for=disabled)
    if result == entry:
        raise Refused("this choice would leave the shared policy unchanged")
    return result


def options(world, record):
    ref = record.ref
    entry = world.source.servers.get(ref.key)
    if not entry or ref.tool not in targets(world, entry):
        return {}
    enabled = entry.server.enabled
    ids = switchless(world, entry)
    data = dict(
        enabled=enabled,
        absent=world.items[ref].member is None,
        disabled_for=entry.disabled_for,
        effective_disabled=[
            t for t in targets(world, entry) if not enabled or t in entry.disabled_for
        ],
        required_switchless=ids if enabled else (),
        scopes={},
        blockers={},
        switchless_effects={},
    )
    probes = []
    if enabled:
        if ref.tool in entry.disabled_for:
            probes.append(Decision(Choice.ENABLE, scope="here"))
        elif world.adapter.mcp_disable_supported:
            probes.append(Decision(Choice.DISABLE, scope="here"))
        for answer in ("remove", "keep") if ids else ("remove",):
            probes.append(
                Decision(Choice.DISABLE, scope="global", answers=tuple((t, answer) for t in ids))
            )
    else:
        probes.append(Decision(Choice.ENABLE, scope="global"))
    for d in probes:
        batch = world.batch({ref: d}, scan=False)
        action = d.choice.value
        if batch.blockers:
            key = f"{action} {d.scope}" + (f" ({d.answers[0][1]})" if d.answers else "")
            data["blockers"][key] = [r for reasons in batch.blockers.values() for r in reasons]
        else:
            for tool, answer in d.answers:
                effect = batch.policy[replace(ref, tool=tool)]
                data["switchless_effects"].setdefault(tool, {})[answer] = effect.message
            scopes = data["scopes"].setdefault(action, [])
            if d.scope not in scopes:
                scopes.append(d.scope)
    return data


@dataclass(frozen=True)
class Evidence:
    member: object
    keys: object
    problem: str
    writable: bool
    digest: object
    route: tuple
    owned: bool
    baseline: object
    detection: tuple


def _route(path):
    if path is None:
        return ()
    try:
        real = fsops.resolved(path)
        stat = os.stat(fsops.os_path(path)) if os.path.exists(fsops.os_path(path)) else None
        return (
            fsops.entry_key(path),
            fsops.entry_key(real),
            (stat.st_dev, stat.st_ino) if stat else None,
        )
    except (OSError, ValueError):
        return ()


def _snapshot(env, adapter, ref, *, active):
    path = adapter.paths(env, Scope.GLOBAL).mcp
    raw = stored_bytes(path)
    route = _route(path)
    keys = member = UNKNOWN
    problem = "unverified or ambiguous MCP membership"
    writable = False
    try:
        keys = adapter.raw_keys(env, Scope.GLOBAL, Kind.MCP)
        member = adapter.raw_member(env, Scope.GLOBAL, Kind.MCP, ref.key)
        read = adapter.read_mcp(env, Scope.GLOBAL) if active else {}
        # Readers may skip a malformed entry, but cannot invent a stored one.
        if member is None and ref.key in read:
            problem = "inconsistent MCP membership"
            member = UNKNOWN
        if (
            raw is not UNKNOWN
            and keys is not UNKNOWN
            and member is not UNKNOWN
            and {k for k in keys if k.casefold() == ref.key.casefold()}
            == ({ref.key} if member is not None else set())
            and adapter.policy_structure(raw, ref.key, writing=False)
        ):
            problem = ""
            writable = adapter.policy_structure(raw, ref.key, writing=True)
    except (ConfigUnreadable, OSError, ValueError, RecursionError):
        problem = "unreadable MCP configuration"
    if raw != stored_bytes(path) or route != _route(path):
        raise PlanError(f"MCP storage changed; {preflight.AGAIN}")
    return member, keys, problem, writable, raw, route


def evidence(world, ref):
    adapter = world.adapters[ref.tool]
    member, keys, problem, writable, raw, route = _snapshot(
        world.env, adapter, ref, active=ref.tool in world.views
    )
    tables = journal.tables(world.env.state_dir)
    key = (ref.tool, Kind.MCP.value, ref.key)
    detection = adapter.detect(world.env)
    return Evidence(
        member,
        keys,
        problem,
        writable,
        sha256_hex(raw) if isinstance(raw, bytes) else raw,
        route,
        key in tables[journal.OWNED],
        tables[journal.BASELINE].get(key),
        (detection.installed, detection.binary),
    )


def describe(world, ref, seen):
    setting = world.source.tools.get(ref.tool)
    configured = "unconfigured" if setting is None else "enabled" if setting.enabled else "disabled"
    installed = (
        "installed"
        if any(d.tool == ref.tool and d.installed for d in world.detections)
        else "undetected"
    )
    active = "active" if ref.tool in world.views else "inactive"
    member = seen.problem or (
        "absent" if seen.member is None else "owned" if seen.owned else "foreign"
    )
    return f"{ref.tool} ({configured}, {installed}, {active}, {member})"


def _routes(env, adapters):
    paths = {
        t: a.paths(env, Scope.GLOBAL).mcp for t, a in adapters.items() if Kind.MCP in a.capabilities
    }
    paths["shared source"] = env.config_dir / MCP_NAME
    routes = {t: _route(path) for t, path in paths.items()}

    return paths, routes


def _check_aliases(routes, owner, dest, route, in_place):
    for tool, other in routes.items():
        if tool == owner or not other:
            continue
        if route[1] == other[1] or (in_place and route[2] and route[2] == other[2]):
            raise Refused(f"shared MCP storage at {dest} also used by {tool}")


def storage(world, ops, *, future=None):
    paths, routes = _routes(world.env, world.adapters)
    if future and routes.get(future):
        _check_aliases(
            routes,
            future,
            world.shown(paths[future]),
            routes[future],
            not world.adapters[future].mcp_atomic_replace,
        )
    for op in ops:
        if not isinstance(op, (EditFile, RunCli)):
            continue
        cli = isinstance(op, RunCli)
        dest = op.storage if cli else op.path
        owner = (
            op.subject.tool
            if cli
            else next((r.tool for r in (*op.claims, *op.releases) if r.kind is Kind.MCP), None)
        )
        if not owner and dest == paths["shared source"]:
            owner = "shared source"
        route = _route(dest)
        try:
            destination = preflight.place(op)
        except PlaceError as exc:
            raise Refused("cannot prove the MCP write destination") from exc
        if (
            not route
            or destination[2] != route[1]
            or (owner and (not routes.get(owner) or route[1] != routes[owner][1]))
        ):
            raise Refused("cannot prove the MCP write destination")
        _check_aliases(routes, owner, world.shown(dest), route, cli)
    return routes


@dataclass(frozen=True)
class Effect:
    seen: Evidence
    message: str
    work: str = ""
    after: bytes | None = None


def forecast(world, ref, decision, source, plan):
    adapter = world.adapters[ref.tool]
    seen = evidence(world, ref)
    name = ref.key
    here = ref.tool == world.tool
    active = ref.tool in world.views
    before = desired_for(world.source, ref.tool)
    state = desired_for(source, ref.tool)
    wanted = state.mcp[name]
    switch = adapter.mcp_disable_supported
    blocked = name in blocked_names(adapter, state)
    changed = (
        before.mcp[name].enabled != wanted.enabled
        or (name in blocked_names(adapter, before)) != blocked
    )
    removing = not switch and not source.servers[name].server.enabled
    if here and seen.problem:
        raise Refused(seen.problem)
    if here and seen.member != world.items[ref].member:
        raise PlanError(f"selected MCP member changed; {preflight.AGAIN}")
    unread = active and world.views[ref.tool].reader_errors(Kind.MCP)
    if active and removing and (seen.problem or unread):
        reason = seen.problem or "unreadable MCP configuration"
        raise Refused(f"{ref.tool}: {reason}; removal requires known membership")
    if blocked:
        return Effect(seen, DISABLE_REASON)
    flag = "enabled" if wanted.enabled else "disabled"
    if not active:
        # No live plan: check the known destination of a possible future install,
        # owned update or withdrawal without granting authority over foreign entries.
        possible = (seen.owned and seen.member is not None) or (
            not removing and (seen.member is None or seen.problem)
        )
        if changed and possible:
            agrees = (
                not seen.problem
                and adapter.owned_view(
                    world.env, Scope.GLOBAL, Kind.MCP, name, member=seen.member, desired=wanted
                ).agrees
            )
            if not agrees:
                storage(world, (), future=ref.tool)
        future = (
            "withdraw only if owned and safe; never install"
            if removing
            else f"may install or update as {flag}"
        )
        return Effect(seen, f"no write now; when active, sync {future}")
    if seen.problem or unread:
        reason = seen.problem or "unreadable MCP configuration"
        return Effect(seen, reason + "; no write until verified")
    moves = [op for op in plan.executable if ref in (*op.claims, *op.releases)]
    conflicts = [c.reason for c in plan.conflicts if conflict_ref(c) == ref]
    if not changed:
        message = f"policy remains {flag}; no immediate change"
        if conflicts:
            message += "; sync blocked: " + "; ".join(conflicts)
        elif moves:
            verb = "install" if seen.member is None else "update"
            message += f"; a later safe sync may {verb} it"
        return Effect(seen, message)
    storage(world, moves)
    if conflicts:
        return Effect(seen, "kept: " + "; ".join(conflicts))
    if seen.member is not None and not seen.owned:
        return Effect(seen, "foreign member retained without ownership")
    repair = not switch and decision.scope == "here"
    if not moves:
        if repair:
            return Effect(seen, "source only; a later sync can record proven agreement")
        if any(isinstance(op, RecordBaseline) and ref in op.refs for op in plan.ops):
            return Effect(seen, "record baseline only", "baseline")
        if removing and seen.member is None:
            return Effect(seen, "remains absent; no installation or withdrawal")
        gap = world._gap(ref, wanted, state)
        return Effect(
            seen, gap or ("remains absent" if seen.member is None else f"retained; policy {flag}")
        )
    if not seen.writable:
        if removing:
            raise Refused(f"{ref.tool}: duplicate JSON keys prevent a safe withdrawal")
        if any(isinstance(op, RunCli) for op in moves):
            raise Refused(f"{ref.tool}: duplicate JSON keys prevent a safe CLI write")
        return Effect(seen, "source only; duplicate or ambiguous native switch prevents a write")
    after = adapter.planned_member(world.env, Scope.GLOBAL, name, moves)
    if after is UNKNOWN:
        return Effect(seen, "cannot verify final native member")
    if any(ref in op.releases for op in moves):
        if removing and seen.owned and seen.member is not None and after is None:
            return Effect(seen, "remove and release ownership", "release")
        return Effect(seen, "ordinary sync may withdraw it; policy grants no such removal")
    if (
        after is None
        or not adapter.owned_view(
            world.env, Scope.GLOBAL, Kind.MCP, name, member=after, desired=wanted
        ).agrees
    ):
        return Effect(seen, "cannot verify the requested native state")
    if seen.member is not None and not switch:
        return Effect(seen, "source only; a later safe sync may replace the native definition")
    if seen.member is not None and not adapter.switch_only(
        world.env, seen.member, after, wanted.enabled
    ):
        return Effect(
            seen,
            f"source only; later sync may change other native fields and the switch ({flag})",
        )
    if repair:
        return Effect(seen, "source only; a later safe sync may install and claim it")
    verb = "install and claim" if seen.member is None else "change only the switch to"
    gap = world._gap(ref, wanted, state)
    note = f"; settings not stored: {gap}" if gap else ""
    return Effect(seen, f"{verb} {flag}{note}", "claim", after)


def evaluate(world, decisions, source, desired):
    effects = {}
    plans = {}
    for ref, decision in decisions.items():
        for t, adapter in targets(world, source.servers[ref.key]).items():
            if decision.scope == "here" and t != world.tool:
                continue
            other = replace(ref, tool=t)
            if t in world.views and t not in plans:
                plans[t] = preflight.show_refusals(
                    world.env, build_plan(world.env, [adapter], desired, kinds=[Kind.MCP])
                )
            effects[other] = forecast(world, other, decision, source, plans.get(t))
    return effects


def verify_final_switch(world, ref, ops):
    """Check the exact composed JSONC too, before planned_member loses duplicates."""
    adapter = world.adapters[ref.tool]
    for op in ops:
        if isinstance(op, EditFile) and ref in op.claims:
            raw = stored_bytes(op.path)
            if raw is UNKNOWN or (sha256_hex(raw) if raw is not None else None) != op.expect_sha256:
                raise PlanError(f"MCP storage changed; {preflight.AGAIN}")
            if not adapter.policy_structure(op.transform(raw), ref.key, writing=True):
                raise Refused("duplicate or ambiguous switch in final native file")


def guard_cli(world, plan, observer):
    """Check object pairs even immediately before each CLI launch and inverse."""
    subjects = {op.subject for op in plan.executable if isinstance(op, RunCli)}

    def member(ref):
        if ref in subjects:
            seen = evidence(world, ref)
            if not seen.writable:
                return UNKNOWN
            try:
                storage(world, [op for op in plan.executable if isinstance(op, RunCli)])
            except Refused:
                return UNKNOWN
            return seen.member
        return observer.member(ref)

    return replace(observer, member=member, guarded_member=member)


def undo_observer(env, observer):
    """Only marked entries need the policy guard. Recovery may have no readable source."""

    def guarded_member(ref):
        adapters = {a.id: a for a in all_adapters()}
        member, _, _, writable, _, route = _snapshot(env, adapters[ref.tool], ref, active=True)
        if not writable or not route:
            return UNKNOWN
        _, routes = _routes(env, adapters)
        if routes.get(ref.tool) != route:
            return UNKNOWN
        _check_aliases(routes, ref.tool, "CLI storage", route, True)
        return member

    return replace(observer, guarded_member=guarded_member)
