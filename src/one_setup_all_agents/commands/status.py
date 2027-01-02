"""Implementation of the `all-agents status` command (docs/decisions/0018, 0024). Read-only."""

from __future__ import annotations

import argparse
from collections.abc import Sequence
from dataclasses import replace

from .._core.mask import mask_name, mask_text
from ..adapters import all_adapters
from ..adapters.base import ConfigUnreadable
from ..config_source import (
    SOURCE_CONFIG_NAME,
    SourceError,
    desired_all,
    load_source,
)
from ..context import CommandContext
from ..detect import detect_all, mask_home, render_detections
from ..drift import report
from ..drift.classify import conflict_ref
from ..drift.model import Recommendation, Record, State
from ..engine import journal
from ..engine.errors import EngineError, PlanError, StaleError, recovery_command
from ..engine.plan import build_plan
from ..engine.preflight import show_refusals
from ..model import SOURCE_SCOPE, UNKNOWN, ItemRef, Kind, Plan, RecordBaseline, Unsupported
from ..reader import read_all
from ..ui import say, say_json, warn
from ._decide import World
from ._drift import Observed, ToolView, details, observe, tool_views

#: One row of `changes`, with its details when they were asked for.
Row = tuple[Record, report.Details | None]


def _render_unfinished(ctx: CommandContext, unfinished: list[dict]) -> str:
    lines = []
    for op in unfinished:
        affected = [f"{pair['tool']}/{pair['kind']}" for pair in op["affected"]]
        if op["unknown_scope"]:
            affected.append("global/unknown")
        op_id = op["id"]
        lines.append(
            f"Unfinished operation {op_id}: needs_inspection ({', '.join(affected)}). "
            f"Run `{recovery_command(ctx.env, op_id)}` to recover it."
        )
    return "\n".join(lines)


def _warn_unfinished(ctx: CommandContext, unfinished: list[dict]) -> None:
    commands = ", ".join(f"`{recovery_command(ctx.env, op['id'])}`" for op in reversed(unfinished))
    warn(ctx, f"unfinished operation(s) need inspection: run {commands}")


def _affected_pairs(entry: dict, known_tools: set[str]) -> tuple[set[tuple[str, str]], bool]:
    known_kinds = {kind.value for kind in Kind}
    pairs = set()
    unknown = False
    for field in ("claims", "releases", "affected"):
        refs = entry.get(field, [])
        if not isinstance(refs, list) or not all(isinstance(ref, dict) for ref in refs):
            raise journal.JournalError("journal.json has invalid affected references")
        for ref in refs:
            tool, kind = ref.get("tool"), ref.get("kind")
            if (
                isinstance(tool, str)
                and tool in known_tools
                and isinstance(kind, str)
                and kind in known_kinds
            ):
                pairs.add((tool, Kind.SKILLS.value if kind == Kind.SKILL_SWITCHES.value else kind))
            else:
                unknown = True
    return pairs, unknown or not pairs


def _unfinished_operations(ctx: CommandContext, known_tools: set[str]) -> list[dict]:
    state_dir = ctx.env.state_dir
    unfinished = []
    for op_id in journal.find_unfinished(state_dir):
        op = journal.load(state_dir, op_id)
        target = journal.load(state_dir, op.undoes) if op.kind == "undo" and op.undoes else op
        entries = target.data.get("entries")
        if not isinstance(entries, list) or not all(isinstance(e, dict) for e in entries):
            raise journal.JournalError("journal.json has invalid operation entries")
        pending = [entry for entry in entries if not entry.get("reverted")]
        # what only changes the ledger has no entry: the operation itself says what it affects
        if target.data.get("affected"):
            pending.append({"affected": target.data["affected"]})
        pairs = set()
        unknown_scope = not pending
        for entry in pending:
            known, unknown = _affected_pairs(entry, known_tools)
            pairs.update(known)
            unknown_scope |= unknown
        unfinished.append(
            {
                "id": op_id,
                "state": "needs_inspection",
                "affected": [{"tool": tool, "kind": kind} for tool, kind in sorted(pairs)],
                "unknown_scope": unknown_scope,
            }
        )
    return unfinished


def _overlay_unfinished(tools_data: list[dict], unfinished: list[dict]) -> None:
    affected: dict[str, set[str]] = {}
    for op in unfinished:
        for pair in op["affected"]:
            affected.setdefault(pair["tool"], set()).add(pair["kind"])
    for tool in tools_data:
        kinds = affected.get(tool["id"], set())
        if kinds:
            tool["previous_state"] = tool["state"]
            tool["state"] = "needs_inspection"
        for kind in tool["kinds"].keys() & kinds:
            info = tool["kinds"][kind]
            info["previous_state"] = info["state"]
            info["state"] = "needs_inspection"


def _warn_quietly(ctx: CommandContext, records: Sequence[Record]) -> None:
    """The one line of `--quiet`. It names `sync` only when nothing else is in the way."""

    def tools(rows: Sequence[Record]) -> str:
        return ", ".join(sorted({row.tool for row in rows}))

    pending = [r for r in records if r.needs_attention and not r.shared_skill_readers]
    unreadable = [r for r in pending if r.state is State.UNREADABLE]
    blocked = [r for r in pending if r.blockers]
    look = "run `all-agents status --details`"
    if unreadable:
        warn(ctx, f"configuration that cannot be read ({tools(unreadable)}): {look}")
    elif blocked:
        warn(ctx, f"items that need your decision ({tools(blocked)}): {look}")
    elif pending:
        warn(ctx, f"drift detected ({tools(pending)}): run `all-agents sync`")


def _checked(record: Record, world: World, plan: Plan, seen_in: dict[str, World]) -> Record:
    """`resolve` is recommended for instructions and skills only when it has an action that
    works there, so each one is tried as `resolve` tries it. `seen_in` keeps the look at each
    tool."""
    if record.kind is Kind.MCP or record.recommendation is not Recommendation.RESOLVE:
        return record
    try:
        if record.tool not in seen_in:
            seen_in[record.tool] = world.look_at(record.tool, plan)
        return seen_in[record.tool].finding(record).record
    except StaleError:
        raise
    except (EngineError, SourceError, ConfigUnreadable, OSError, UnicodeError, RecursionError):
        return replace(record, recommendation=Recommendation.INSPECT)  # `resolve` would stop too


def _render_rows(rows: Sequence[Row]) -> list[str]:
    """The rows of one tool and kind: each in full with details, else in a few lines."""
    lines = report.summary_lines([record for record, shown in rows if shown is None])
    for record, shown in rows:
        if shown is not None:
            lines += report.detail_lines(record, shown)
    return [f"    {line}" for line in lines]


def _render_human_status(tools_data: list[dict], undoable_count: int, rows: Sequence[Row]) -> str:
    lines = []
    for t in tools_data:
        ver_str = f" ({t['version']})" if t.get("version") else ""
        state = t["state"]
        if t.get("previous_state"):
            state += f" (detected state: {t['previous_state']})"
        lines.append(f"{t['label']} ({t['id']}){ver_str}: {state}")
        if t.get("binary"):
            lines.append(f"  binary: {t['binary']}")
        for w in t.get("warnings", ()):
            lines.append(f"  warning: {w}")
        for k_name in ("instructions", "mcp", "skills"):
            k_info = t["kinds"].get(k_name)
            if not k_info:
                continue
            k_state = k_info["state"]
            details = []
            if k_info.get("previous_state"):
                details.append(f"detected state: {k_info['previous_state']}")
            if k_info.get("items"):
                details.append(f"items: {', '.join(k_info['items'])}")
            if k_info.get("reasons"):
                details.append(f"reasons: {'; '.join(k_info['reasons'])}")
            suffix = f" ({'; '.join(details)})" if details else ""
            lines.append(f"  {k_name}: {k_state}{suffix}")
            lines += _render_rows(
                [row for row in rows if (row[0].tool, row[0].kind.value) == (t["id"], k_name)]
            )
    lines.append(f"Undoable operations: {undoable_count}")
    return "\n".join(lines)


def _global_effects(view: ToolView, observed: Observed, plan: Plan) -> list[str]:
    """Describe global off from finalized work and evidence, independent of summary priority."""
    if view.adapter.mcp_disable_supported:
        return []
    tool = view.adapter.id
    items = {i.ref: i for i in observed.items if i.ref.tool == tool}
    effects = []
    for name, server in sorted(view.wanted(Kind.MCP).items()):
        if server.enabled or name in view.desired.mcp_disabled_here:
            continue
        ref = ItemRef(tool, Kind.MCP, name)
        item = items.get(ref)
        if item is None or item.member is UNKNOWN:
            effect = "unverified"
        elif any(conflict_ref(c) == ref for c in plan.conflicts):
            effect = "blocked and kept" if item.member is not None else "blocked, absent"
        elif any(ref in op.claims for op in plan.executable):
            effect = "disabled entry planned"
        elif item.member is None:
            effect = "absent, not installed"
        elif any(ref in op.releases for op in plan.executable):
            effect = "removal planned"
        elif item.view.agrees and item.view.desired is not None:
            effect = "stored disabled"
        else:
            effect = "foreign entry kept" if not item.owned else "owned entry kept"
        effects.append(f"{mask_name(name)}: {effect}")
    if not effects:
        return []
    reasons = []
    for op in plan.ops:
        if isinstance(op, Unsupported) and op.tool == tool and op.kind is Kind.MCP:
            reasons.extend(op.other_gaps if op.global_gaps else [op.reason])
    return [*reasons, "Capability gap (global disable): " + "; ".join(effects)]


def run(args: argparse.Namespace, ctx: CommandContext) -> int:
    """Run the status command: inspect whether tools match shared source config."""
    versions = bool(getattr(args, "versions", False))
    is_json = bool(getattr(args, "json", False))
    quiet = bool(getattr(args, "quiet", False))
    with_details = bool(getattr(args, "details", False))
    only_tools = getattr(args, "tool", None)

    adapters_by_id = {a.id: a for a in all_adapters()}
    try:
        unfinished = _unfinished_operations(ctx, {*adapters_by_id, SOURCE_SCOPE})
    except journal.JournalError as exc:
        if is_json:
            say_json(ctx, {"schema": 1, "error": str(exc), "changes": []})
        else:
            warn(ctx, str(exc))
        return 1

    def report_error(exc: Exception | str) -> int:
        if is_json:
            say_json(
                ctx,
                {
                    "schema": 1,
                    "error": str(exc),
                    "changes": [],
                    "unfinished_operations": unfinished,
                },
            )
        else:
            warn(ctx, str(exc))
            if unfinished:
                if quiet:
                    _warn_unfinished(ctx, unfinished)
                else:
                    warn(ctx, _render_unfinished(ctx, unfinished))
        return 1

    for tool_id in only_tools or ():
        if tool_id not in adapters_by_id:
            valid = ", ".join(sorted(adapters_by_id))
            return report_error(f"unknown tool '{tool_id}'; valid tools: {valid}")

    config_file = ctx.env.config_dir / SOURCE_CONFIG_NAME
    if not config_file.is_file():
        if is_json:
            say_json(
                ctx,
                {
                    "schema": 1,
                    "initialised": False,
                    "tools": [],
                    "changes": [],
                    "undoable_operations": 0,
                    "unfinished_operations": unfinished,
                },
            )
        elif quiet:
            if unfinished:
                _warn_unfinished(ctx, unfinished)
            else:
                warn(ctx, "not initialised: run `all-agents init`")
        else:
            detections = detect_all(ctx.env, versions=versions, probe=ctx.probe)
            say(ctx, render_detections(detections, ctx.env))
            say(ctx, "not initialised: run `all-agents init`")
            if unfinished:
                say(ctx, _render_unfinished(ctx, unfinished))
        return 1

    try:
        source_config = load_source(ctx.env.config_dir, list(adapters_by_id))
    except SourceError as exc:
        return report_error(exc)

    # 3. Detect tools and read configurations
    detections = detect_all(ctx.env, versions=versions, probe=ctx.probe)
    detections_by_tool = {d.tool: d for d in detections}

    readings = read_all(ctx.env, all_adapters(), detections)
    readings_by_tool = {r.tool: r for r in readings}

    # 4. Active adapters, exactly as a plain `sync` chooses and orders them: installed, and enabled
    # in the source config. The plan is always the full one, because one tool's change can reach
    # another's (a shared skills folder); `--tool` only limits what is shown.
    enabled_ids = {tool_id for tool_id, s in source_config.tools.items() if s.enabled}
    active_ids = sorted(d.tool for d in detections if d.installed and d.tool in enabled_ids)
    active_adapters = [adapters_by_id[tool_id] for tool_id in active_ids]

    desired = desired_all(source_config, active_ids)
    try:
        plan = build_plan(ctx.env, active_adapters, desired) if active_adapters else Plan()
        plan = show_refusals(ctx.env, plan)
        ledger = journal.owned(ctx.env.state_dir)
    except (journal.JournalError, PlanError, StaleError) as exc:
        return report_error(exc)

    views = tool_views(source_config, active_adapters, readings, desired, ledger)
    shown_ids = set(only_tools or adapters_by_id)
    world = World(ctx.env, adapters_by_id, detections, source_config, desired, views, "", {})
    seen_in: dict[str, World] = {}
    try:
        observed = observe(ctx.env, list(views.values()), plan, unfinished=bool(unfinished))
        records = [
            _checked(record, world, plan, seen_in)
            for record in observed.records(plan, unfinished=bool(unfinished))
            if record.tool in shown_ids
        ]
    except StaleError as exc:
        return report_error(exc)

    tools_data: list[dict] = []
    supported_kinds = (Kind.INSTRUCTIONS, Kind.MCP, Kind.SKILLS)

    for a in all_adapters():
        if a.id not in shown_ids:
            continue
        d = detections_by_tool.get(a.id)
        is_installed = d.installed if d else False
        is_enabled = a.id in enabled_ids

        kinds_data: dict[str, dict] = {}

        if not is_installed:
            tool_state = "not installed"
            for k in supported_kinds:
                kinds_data[k.value] = {
                    "state": "not installed",
                    "items": [],
                    "reasons": [],
                }
        elif not is_enabled:
            tool_state = "disabled"
            for k in supported_kinds:
                kinds_data[k.value] = {
                    "state": "disabled",
                    "items": [],
                    "reasons": [],
                }
        else:
            reading = readings_by_tool.get(a.id)
            for k in supported_kinds:
                # 1. Problem reported by reader
                problems = [p for p in (reading.problems if reading else ()) if p.kind == k]
                if problems:
                    kinds_data[k.value] = {
                        "state": "unreadable",
                        "items": [],
                        "reasons": [mask_text(mask_home(p.message, ctx.env)) for p in problems],
                    }
                    continue

                # 2. Conflict in plan
                conflicts = [c for c in plan.conflicts if c.tool == a.id and c.kind == k]
                if conflicts:
                    conflicts.sort(key=lambda c: mask_name(mask_text(mask_home(c.key, ctx.env))))
                    kinds_data[k.value] = {
                        "state": "conflict",
                        # one item per conflict: two names that mask alike stay two items
                        "items": [
                            mask_name(mask_text(mask_home(c.key, ctx.env))) for c in conflicts
                        ],
                        "reasons": [mask_text(mask_home(c.reason, ctx.env)) for c in conflicts],
                    }
                    continue

                # 3. Executable ops in plan
                exec_ops = [
                    op
                    for op in plan.work
                    if not isinstance(op, RecordBaseline)  # equal on both sides
                    and any(
                        r.tool == a.id and r.kind == k
                        for r in (*getattr(op, "claims", ()), *getattr(op, "releases", ()))
                    )
                ]
                if exec_ops:
                    keys = {  # by the original name: two names that mask alike stay two items
                        r.key
                        for op in exec_ops
                        for r in (*getattr(op, "claims", ()), *getattr(op, "releases", ()))
                        if r.tool == a.id and r.kind == k
                    }
                    items = sorted(mask_name(mask_text(mask_home(key, ctx.env))) for key in keys)
                    kinds_data[k.value] = {
                        "state": "differs",
                        "items": items,
                        "reasons": [],
                    }
                    continue

                # 4. Unsupported op in plan
                unsupported_ops = [
                    op
                    for op in plan.ops
                    if isinstance(op, Unsupported) and op.tool == a.id and op.kind == k
                ]
                if unsupported_ops:
                    kinds_data[k.value] = {
                        "state": "unsupported",
                        "items": [],
                        "reasons": [
                            mask_text(mask_home(op.reason, ctx.env)) for op in unsupported_ops
                        ],
                    }
                    continue

                # 5. In sync
                kinds_data[k.value] = {
                    "state": "in sync",
                    "items": [],
                    "reasons": [],
                }

            if with_details:
                summary = kinds_data[Kind.MCP.value]
                if summary["state"] == "unreadable":
                    extra = [
                        c.reason for c in plan.conflicts if c.tool == a.id and c.disable_blocked
                    ]
                else:
                    extra = []
                effects = _global_effects(views[a.id], observed, plan)
                if effects and summary["state"] == "unsupported":
                    summary["reasons"] = []
                summary["reasons"].extend(mask_text(mask_home(r, ctx.env)) for r in extra + effects)

            # Overall tool state
            kind_states = {kd["state"] for kd in kinds_data.values()}
            if "unreadable" in kind_states:
                tool_state = "unreadable"
            elif "conflict" in kind_states:
                tool_state = "conflict"
            elif "differs" in kind_states:
                tool_state = "differs"
            else:
                tool_state = "in sync"

        binary_str = (
            mask_text(mask_home(str(d.binary), ctx.env)) if d and d.binary is not None else None
        )
        warnings = (
            [mask_text(mask_home(w, ctx.env)) for w in d.warnings] if d and d.warnings else []
        )
        if is_installed and a.id not in source_config.tools:
            warnings.append(
                f"installed but not listed in {SOURCE_CONFIG_NAME}, so `sync` skips it; "
                f"to include it, add [tools.{a.id}] with enabled = true"
            )

        tools_data.append(
            {
                "id": a.id,
                "label": a.label,
                "state": tool_state,
                "version": d.version if d else None,
                "binary": binary_str,
                "warnings": warnings,
                "kinds": kinds_data,
            }
        )

    undoable_count = 0
    if ctx.env.state_dir.is_dir():
        try:
            undoable_count = len(journal.list_undoable(ctx.env.state_dir))
        except journal.JournalError as exc:
            return report_error(exc)

    if quiet:
        if unfinished:
            _warn_unfinished(ctx, unfinished)
        else:
            _warn_quietly(ctx, records)
        return 0

    rows: list[Row] = [
        (r, details(ctx.env, views[r.tool], plan, r) if with_details else None) for r in records
    ]
    _overlay_unfinished(tools_data, unfinished)
    if is_json:
        data = {
            "schema": 1,
            "initialised": True,
            "tools": tools_data,
            "changes": [report.to_json(record, shown) for record, shown in rows],
            "undoable_operations": undoable_count,
            "unfinished_operations": unfinished,
        }
        say_json(ctx, data)
    else:
        say(ctx, _render_human_status(tools_data, undoable_count, rows))
        if unfinished:
            say(ctx, _render_unfinished(ctx, unfinished))

    return 2 if unfinished or any(r.needs_attention for r in records) else 0
