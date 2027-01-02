"""Observe the items of the active tools for `status` (docs/decisions/0024). Read-only.

This is the I/O half of the drift model: it asks each adapter for the raw member and the owned view
of every item that anything knows about, and `drift/` classifies the result. Nothing is written.
"""

from __future__ import annotations

import json
import os
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING

from .._core.named import Apart
from ..adapters.base import ToolAdapter
from ..config_source import SourceConfig, ToolSettings
from ..detect import mask_home
from ..drift.classify import classify, classify_kind, conflict_ref, kind_record
from ..drift.model import Item, Record, State
from ..engine import baseline, fsops
from ..engine.fsops import entry_key
from ..engine.plan import DesiredState
from ..model import (
    INSTRUCTIONS_KEY,
    UNKNOWN,
    Env,
    ItemRef,
    ItemValue,
    Kind,
    Link,
    McpServer,
    Plan,
    Scope,
    SkillRef,
    Transfer,
)
from ..reader import ToolReading

if TYPE_CHECKING:
    from ..drift import report

KINDS = (Kind.INSTRUCTIONS, Kind.MCP, Kind.SKILLS)


@dataclass(frozen=True)
class ToolView:
    """What `status` knows about one active tool."""

    adapter: ToolAdapter
    reading: ToolReading
    desired: DesiredState
    owned: Mapping[str, Sequence[str]]  # kind value -> the keys the ledger records
    excluded: Mapping[Kind, Collection[str]] = field(default_factory=dict)

    @property
    def is_legacy(self) -> bool:
        """An adapter without `raw_member` cannot tell its items apart: it is reported per kind."""
        return type(self.adapter).raw_member is ToolAdapter.raw_member

    def reader_errors(self, kind: Kind) -> tuple[str, ...]:
        return tuple(p.message for p in self.reading.problems if p.kind is kind)

    def wanted(self, kind: Kind) -> dict[str, ItemValue]:
        return self.desired.items(kind)

    def present(self, kind: Kind) -> dict[str, ItemValue]:
        if kind is Kind.INSTRUCTIONS:
            found = self.reading.instructions
            return {} if found is None else {INSTRUCTIONS_KEY: found.text}
        if kind is Kind.MCP:
            return dict(self.reading.mcp)
        return {skill.name: skill for skill in self.reading.skills}


def excluded_keys(source: SourceConfig, tool: str, desired: DesiredState) -> dict[Kind, set[str]]:
    """The keys the shared config leaves out for this tool on purpose."""
    settings = source.tools.get(tool, ToolSettings())
    return {
        Kind.MCP: source.servers.keys() - (desired.mcp or {}).keys(),
        Kind.SKILLS: set(settings.skills_exclude),
    }


def tool_views(
    source: SourceConfig,
    adapters: Sequence[ToolAdapter],
    readings: Sequence[ToolReading],
    desired: Mapping[str, DesiredState],
    ledger: Mapping[str, Mapping[str, Sequence[str]]],
) -> dict[str, ToolView]:
    """The view of every active tool, by its id."""
    by_tool = {reading.tool: reading for reading in readings}
    return {
        a.id: ToolView(
            adapter=a,
            reading=by_tool[a.id],
            desired=desired[a.id],
            owned=ledger.get(a.id, {}),
            excluded=excluded_keys(source, a.id, desired[a.id]),
        )
        for a in adapters
    }


@dataclass(frozen=True)
class Observed:
    """What was found in some tools: the rows for whole kinds, and every single item."""

    rows: list[Record]
    items: list[Item]
    kinds: set[tuple[str, Kind]]  # the tools and kinds that `items` were looked for in

    def records(self, plan: Plan, *, unfinished: bool) -> list[Record]:
        return self.rows + classify(self.items, plan, kinds=self.kinds, unfinished=unfinished)


def drift_records(
    env: Env, tools: Sequence[ToolView], plan: Plan, *, unfinished: bool
) -> list[Record]:
    """The rows of `changes`, against the full plan that a plain `sync` would run."""
    return observe(env, tools, plan, unfinished=unfinished).records(plan, unfinished=unfinished)


def observe(env: Env, tools: Sequence[ToolView], plan: Plan, *, unfinished: bool) -> Observed:
    """Look at the items of `tools`. `plan` is the full plan of all active tools, also those that
    are not looked at: another tool's op can change a shared folder entry."""
    records: list[Record] = []
    items: list[Item] = []
    kinds = set()
    for tool in tools:
        for kind in KINDS:
            messages = tool.reader_errors(kind)
            protected = [
                c.reason
                for c in plan.conflicts
                if c.disable_blocked and (c.tool, c.kind) == (tool.adapter.id, kind)
            ]
            if messages:  # the container cannot be read: nothing is said about its members
                records.append(
                    kind_record(
                        tool.adapter.id,
                        kind,
                        state=State.UNREADABLE,
                        blockers=[*messages, *protected],
                        unfinished=unfinished,
                    )
                )
            elif tool.is_legacy or (protected and kind not in tool.adapter.capabilities):
                row = classify_kind(
                    tool.adapter.id, kind, plan, tool.present(kind), unfinished=unfinished
                )
                records += [row] if row else []
            elif kind in tool.adapter.capabilities:
                kinds.add((tool.adapter.id, kind))
                items += _observe(env, tool, kind, plan)
    return Observed(records, items, kinds)


def _planned_keys(plan: Plan, tool: str, kind: Kind, folder: Path | None) -> set[str]:
    """The items of one tool that the plan touches: those it names, and the entries of the tool's
    skills folder that it links or removes for another tool."""
    refs = {c.subject for c in plan.conflicts if c.subject is not None}
    keys = {
        ref.key for ref in plan.skill_exclusion_gaps if ref.tool == tool and ref.kind is kind
    }
    for op in plan.executable:
        refs.update(op.claims, op.releases)
        if kind is Kind.SKILLS and folder is not None and isinstance(op, Link):
            if entry_key(op.link) == entry_key(folder / op.link.name):
                keys.add(op.link.name)
    kinds = (kind, Kind.SKILL_SWITCHES) if kind is Kind.SKILLS else (kind,)
    return keys | {ref.key for ref in refs if ref.tool == tool and ref.kind in kinds}


def _observe(
    env: Env, tool: ToolView, kind: Kind, plan: Plan, *, bounded: bool = False
) -> list[Item]:
    adapter = tool.adapter
    folder = adapter.paths(env, Scope.GLOBAL).skills_dir
    wanted, present = tool.wanted(kind), tool.present(kind)
    owned = set(tool.owned.get(kind.value, ()))
    keys = {*wanted, *owned, *_planned_keys(plan, adapter.id, kind, folder)}
    if kind is Kind.INSTRUCTIONS:
        keys.add(INSTRUCTIONS_KEY)
    keys.update(_unseen(present, keys) if kind is Kind.SKILLS else present)
    stored = adapter.raw_keys(env, Scope.GLOBAL, kind)
    if stored is not UNKNOWN:  # also what the reader skips
        for key in sorted(stored - present.keys()):
            if kind is Kind.SKILLS and folder is not None:
                keys |= _unseen({key: SkillRef(key, folder / key)}, keys)
            else:
                keys.add(key)
    excluded = tool.excluded.get(kind, ())
    items = []
    for key in sorted(keys):
        ref = ItemRef(adapter.id, kind, key)
        if ref in plan.observed:  # the plan has read every owned item already
            member, view = plan.observed[ref].member, plan.observed[ref].view
        else:
            member = adapter.raw_member(env, Scope.GLOBAL, kind, key)
            if bounded and kind is Kind.SKILLS and isinstance(member, bytes):
                # A copy marker cannot prove the current content. Only status may hash trees.
                if json.loads(member).get("kind") == "copy":
                    continue
            view = adapter.owned_view(
                env, Scope.GLOBAL, kind, key, member=member, desired=wanted.get(key)
            )
        place = None
        if kind is Kind.SKILLS and "\0" not in key:
            entry = present[key].path if key in present else folder and folder / key
            place = entry and entry_key(entry)
        items.append(
            Item(
                ref=ref,
                member=member,
                view=view,
                owned=key in owned,
                excluded=key in excluded,
                origin=baseline.origin(plan.baselines.get((ref.tool, kind.value, key)), view),
                place=place,
            )
        )
    return items


def _unseen(present: Mapping[str, SkillRef], keys: Collection[str]) -> set[str]:
    """The skill folders on disk that no key in `keys` names already. On a file system that ignores
    case, `Demo` in the shared config and `demo` on disk are one skill."""
    folded = {key.casefold(): key for key in keys}
    out = set()
    for name, skill in present.items():
        other = folded.get(name.casefold())
        if other is None or (name != other and not _same_entry(skill.path, other)):
            out.add(name)
    return out


def _same_entry(path: Path, name: str) -> bool:
    try:
        return os.path.samestat(os.lstat(path), os.lstat(path.parent / name))
    except (OSError, ValueError):
        return False


# -- details -------------------------------------------------------------------------------------


def details(env: Env, tool: ToolView, plan: Plan, record: Record) -> report.Details:
    """The masked paths and diff of one row."""

    from ..drift import report

    def clean(text: str) -> str:
        return mask_home(text, env)

    kind = record.kind
    paths = tool.adapter.paths(env, Scope.GLOBAL)
    places = [{Kind.INSTRUCTIONS: paths.instructions, Kind.MCP: paths.mcp}.get(kind)]
    diff: list[str] = []
    if record.ref is None:
        places += [p.path for p in tool.reading.problems if p.kind is kind]
    else:
        key = record.ref.key
        local, wanted = tool.present(kind).get(key), tool.wanted(kind).get(key)
        moves = [*plan.executable, *(op for op in plan.ops if isinstance(op, Transfer))]
        ops = [op for op in moves if record.ref in (*op.claims, *op.releases)]
        if kind is Kind.SKILLS and paths.skills_dir is not None:
            entry = paths.skills_dir / key
            if local is None and fsops.link_kind(entry) != "absent":
                local = SkillRef(key, entry)  # the reader skips a link that leads nowhere
            in_folder = local is not None and entry_key(local.path) == entry_key(
                entry.parent / local.path.name
            )
            if in_folder and ops and not any(isinstance(op, (Link, Transfer)) for op in ops):
                local = None  # the change is elsewhere (a manifest): this entry stays as it is
            switch = replace(record.ref, kind=Kind.SKILL_SWITCHES)
            for op in plan.executable:
                if switch in op.claims:
                    places.append(op.path)
                    diff.append("disable the skill in this tool; the shared entry stays")
                elif switch in op.releases:
                    places.append(op.path)
                    diff.append("remove the managed disable setting")
        if isinstance(local, SkillRef):
            places.append(local.path)
        places += [getattr(op, "path", None) or getattr(op, "link", None) for op in ops]
        places += [c.path for c in plan.conflicts if conflict_ref(c) == record.ref]
        if record.state is not None and not (record.disable_blocked or diff):
            diff = _diff(env, tool, record, local, wanted, clean)
        if record.is_ledger_only:
            diff.append(report.LEDGER_ONLY)
    shown = dict.fromkeys(report.shown_path(clean(str(p))) for p in places if p is not None)
    return report.Details(tuple(shown), tuple(diff))


def _diff(
    env: Env,
    tool: ToolView,
    record: Record,
    local: ItemValue | None,
    wanted: ItemValue | None,
    clean: Callable[[str], str],
) -> list[str]:
    from ..drift import report

    apart = Apart()  # for both sides

    def lines(value: ItemValue) -> list[str]:
        if isinstance(value, McpServer):
            return report.server_lines(value, clean, apart)
        if isinstance(value, SkillRef):
            return [f"skill folder: {report.shown_path(clean(_skill_source(value.path)))}"]
        return report.text_lines(clean(value), apart)

    if record.state is State.UNREADABLE:
        return []
    if isinstance(wanted, McpServer):
        # as the tool would hold it: a field that it cannot store is not a difference
        wanted = tool.adapter.normalize_mcp({wanted.name: wanted}, env).get(wanted.name)
        if wanted and local and wanted.startup_timeout_sec is None:
            local = _without_timeout(local)
    before = None if local is None else lines(local)
    if before is None and record.state is not State.SHARED_ONLY:
        before = [report.UNSHOWN_ENTRY]  # the reader skips it, or read another one
    after = None
    if record.state is not State.LOCAL_ONLY:
        after = [report.UNSHOWN_ENTRY] if wanted is None else lines(wanted)
    return report.diff_lines(before, after)


def _without_timeout(server: McpServer) -> McpServer:
    """The shared config sets no timeout, so the one in the tool is the user's own choice."""
    return replace(server, startup_timeout_sec=None)


def _skill_source(path: Path) -> str:
    """Where a skill folder gets its content: the target of a link, the source of a marked copy."""
    if fsops.link_kind(path) in ("symlink", "junction"):
        return os.path.realpath(path)
    marker = fsops.read_marker(path)
    return str(path if marker is None else marker["source"])
