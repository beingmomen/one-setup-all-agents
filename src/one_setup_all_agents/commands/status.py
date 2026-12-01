"""Implementation of the `all-agents status` command."""

from __future__ import annotations

import argparse

from .._core.mask import mask_name, mask_text
from ..adapters import all_adapters
from ..config_source import (
    SOURCE_CONFIG_NAME,
    SourceError,
    ToolSettings,
    desired_all,
    load_source,
)
from ..context import CommandContext
from ..detect import detect_all, mask_home, render_detections
from ..engine import journal
from ..engine.errors import recovery_command
from ..engine.plan import build_plan
from ..model import Kind, Plan, Unsupported
from ..reader import read_all
from ..ui import say, say_json, warn


def _render_unfinished(unfinished: list[dict]) -> str:
    lines = []
    for op in unfinished:
        affected = [f"{pair['tool']}/{pair['kind']}" for pair in op["affected"]]
        if op["unknown_scope"]:
            affected.append("global/unknown")
        op_id = op["id"]
        lines.append(
            f"Unfinished operation {op_id}: needs_inspection ({', '.join(affected)}). "
            f"Run `{recovery_command(op_id)}` to recover it."
        )
    return "\n".join(lines)


def _warn_unfinished(ctx: CommandContext, unfinished: list[dict]) -> None:
    commands = ", ".join(f"`{recovery_command(op['id'])}`" for op in reversed(unfinished))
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
                pairs.add((tool, kind))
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


def _render_human_status(tools_data: list[dict], undoable_count: int) -> str:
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
    lines.append(f"Undoable operations: {undoable_count}")
    return "\n".join(lines)


def run(args: argparse.Namespace, ctx: CommandContext) -> int:
    """Run the status command: inspect whether tools match shared source config."""
    versions = bool(getattr(args, "versions", False))
    is_json = bool(getattr(args, "json", False))
    quiet = bool(getattr(args, "quiet", False))

    adapters_by_id = {a.id: a for a in all_adapters()}
    try:
        unfinished = _unfinished_operations(ctx, set(adapters_by_id))
    except journal.JournalError as exc:
        if is_json:
            say_json(ctx, {"schema": 1, "error": str(exc)})
        else:
            warn(ctx, str(exc))
        return 1

    def report_error(exc: Exception) -> int:
        if is_json:
            say_json(ctx, {"schema": 1, "error": str(exc), "unfinished_operations": unfinished})
        else:
            warn(ctx, str(exc))
            if unfinished:
                if quiet:
                    _warn_unfinished(ctx, unfinished)
                else:
                    warn(ctx, _render_unfinished(unfinished))
        return 1

    config_file = ctx.env.config_dir / SOURCE_CONFIG_NAME
    if not config_file.is_file():
        if is_json:
            say_json(
                ctx,
                {
                    "schema": 1,
                    "initialised": False,
                    "tools": [],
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
                say(ctx, _render_unfinished(unfinished))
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

    # 4. Active adapters: installed and enabled in source config
    active_adapters = [
        adapters_by_id[d.tool]
        for d in detections
        if d.installed
        and d.tool in adapters_by_id
        and source_config.tools.get(d.tool, ToolSettings()).enabled
    ]
    active_ids = {a.id for a in active_adapters}

    desired = desired_all(source_config, sorted(active_ids)) if active_ids else {}
    try:
        plan = build_plan(ctx.env, active_adapters, desired) if active_adapters else Plan()
    except journal.JournalError as exc:
        return report_error(exc)

    tools_data: list[dict] = []
    supported_kinds = (Kind.INSTRUCTIONS, Kind.MCP, Kind.SKILLS)

    for a in all_adapters():
        d = detections_by_tool.get(a.id)
        is_installed = d.installed if d else False
        is_enabled = source_config.tools.get(a.id, ToolSettings()).enabled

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
                    kinds_data[k.value] = {
                        "state": "conflict",
                        # one item per conflict: two names that mask alike stay two items
                        "items": sorted(
                            mask_name(mask_text(mask_home(c.key, ctx.env))) for c in conflicts
                        ),
                        "reasons": [mask_text(mask_home(c.reason, ctx.env)) for c in conflicts],
                    }
                    continue

                # 3. Executable ops in plan
                exec_ops = [
                    op
                    for op in plan.executable
                    if any(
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

    has_issues = any(
        kd["state"] in ("differs", "conflict", "unreadable")
        for td in tools_data
        for kd in td["kinds"].values()
    )

    if quiet:
        if unfinished:
            _warn_unfinished(ctx, unfinished)
        elif has_issues:
            drifting = [
                td["id"]
                for td in tools_data
                if any(
                    kd["state"] in ("differs", "conflict", "unreadable")
                    for kd in td["kinds"].values()
                )
            ]
            warn(
                ctx,
                f"drift detected ({', '.join(drifting)}): run `all-agents sync`",
            )
        return 0

    _overlay_unfinished(tools_data, unfinished)
    if is_json:
        data = {
            "schema": 1,
            "initialised": True,
            "tools": tools_data,
            "undoable_operations": undoable_count,
            "unfinished_operations": unfinished,
        }
        say_json(ctx, data)
    else:
        say(ctx, _render_human_status(tools_data, undoable_count))
        if unfinished:
            say(ctx, _render_unfinished(unfinished))

    return 2 if has_issues or unfinished else 0
