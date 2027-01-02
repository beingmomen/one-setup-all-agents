"""The adapter callbacks that the engine needs to look at the items of a tool (docs/decisions/0027).

The engine imports no adapter, so the commands build them here.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from pathlib import Path

from ..adapters import get_adapter
from ..adapters.base import ToolAdapter
from ..engine.clistep import CliObserver
from ..model import (
    UNKNOWN,
    Env,
    ItemRef,
    ItemValue,
    Kind,
    Observation,
    OwnedView,
    Scope,
    Unknown,
)


def cli_observer(env: Env, find: Callable[[str], ToolAdapter] = get_adapter) -> CliObserver:
    """Read items through the adapters. `find` raises for an unknown tool: its items are unknown."""

    def storage(ref: ItemRef) -> Path | None:
        paths = find(ref.tool).paths(env, Scope.GLOBAL)
        return {
            Kind.INSTRUCTIONS: paths.instructions,
            Kind.MCP: paths.mcp,
            Kind.SKILL_SWITCHES: paths.mcp,
            Kind.SKILLS: paths.skills_dir,
        }.get(ref.kind, paths.settings)

    def member(ref: ItemRef) -> bytes | None | Unknown:
        return find(ref.tool).raw_member(env, Scope.GLOBAL, ref.kind, ref.key)

    def view(
        ref: ItemRef,
        stored: bytes | None | Unknown,
        wanted: ItemValue | None,
    ) -> OwnedView:
        adapter = find(ref.tool)
        return adapter.owned_view(
            env, Scope.GLOBAL, ref.kind, ref.key, member=stored, desired=wanted
        )

    def local(
        ref: ItemRef, stored: bytes | None | Unknown, basis: str
    ) -> bytes | None | Unknown:
        adapter = find(ref.tool)
        return adapter.local_view(
            env, Scope.GLOBAL, ref.kind, ref.key, member=stored, basis=basis
        )

    return CliObserver(storage, member, view, local)


def observe_tools(env: Env, adapters: Iterable[ToolAdapter]) -> dict[ItemRef, Observation]:
    """Every stored item of these tools now, where the tool can list its items."""
    refs = []
    for adapter in adapters:
        for kind in (Kind.INSTRUCTIONS, Kind.MCP, Kind.SKILLS):
            keys = adapter.raw_keys(env, Scope.GLOBAL, kind)
            if keys is not UNKNOWN:
                refs += [ItemRef(adapter.id, kind, key) for key in sorted(keys)]
    return observe_items(env, refs)


def observe_items(env: Env, refs: Iterable[ItemRef]) -> dict[ItemRef, Observation]:
    """How the tools hold `refs` now, for `Plan.observed`."""
    observer = cli_observer(env)
    seen = {}
    for ref in refs:
        member = observer.member(ref)
        seen[ref] = Observation(member, observer.view(ref, member, None))
    return seen
