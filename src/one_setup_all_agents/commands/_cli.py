"""The adapter callbacks that the engine needs to run and undo CLI steps (docs/decisions/0027).

The engine imports no adapter, so the commands build them here.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

from ..adapters import get_adapter
from ..adapters.base import ToolAdapter
from ..engine.clistep import CliObserver
from ..model import (
    Env,
    ItemRef,
    Kind,
    McpServer,
    OwnedView,
    Scope,
    SkillRef,
    Unknown,
)


def cli_observer(env: Env, find: Callable[[str], ToolAdapter] = get_adapter) -> CliObserver:
    """Read items through the adapters. `find` raises for an unknown tool: its items are unknown."""

    def storage(ref: ItemRef) -> Path | None:
        paths = find(ref.tool).paths(env, Scope.GLOBAL)
        return {
            Kind.INSTRUCTIONS: paths.instructions,
            Kind.MCP: paths.mcp,
            Kind.SKILLS: paths.skills_dir,
        }.get(ref.kind, paths.settings)

    def member(ref: ItemRef) -> bytes | None | Unknown:
        return find(ref.tool).raw_member(env, Scope.GLOBAL, ref.kind, ref.key)

    def view(
        ref: ItemRef,
        stored: bytes | None | Unknown,
        wanted: str | McpServer | SkillRef | None,
    ) -> OwnedView:
        adapter = find(ref.tool)
        return adapter.owned_view(
            env, Scope.GLOBAL, ref.kind, ref.key, member=stored, desired=wanted
        )

    return CliObserver(storage, member, view)
