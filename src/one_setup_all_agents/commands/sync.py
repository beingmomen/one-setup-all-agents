"""Implementation of the `all-agents sync` command."""

from __future__ import annotations

import argparse
from collections.abc import Mapping, Sequence

from ..adapters import ToolAdapter, all_adapters
from ..config_source import (
    SOURCE_CONFIG_NAME,
    SourceConfig,
    SourceError,
    desired_all,
    load_source,
)
from ..context import CommandContext
from ..detect import detect_all
from ..engine import journal
from ..engine.apply import apply_plan
from ..engine.errors import (
    ApplyError,
    EngineLockedError,
    JournalError,
    OpenOperationError,
    PlanError,
    StateDirError,
)
from ..engine.plan import DesiredState, build_plan, link_consumers, render_plan
from ..engine.preflight import AGAIN, finalize
from ..model import Conflict, Detection, Env, Kind, Plan
from ..ui import confirm, say, warn
from ._cli import cli_observer
from ._state import is_real_run, protect_existing_state


def _active_ids(source: SourceConfig, detections: Sequence[Detection]) -> list[str]:
    """The tools that are both installed and enabled in the shared config, in plan order."""
    installed = {d.tool for d in detections if d.installed}
    return sorted(tool for tool, s in source.tools.items() if s.enabled and tool in installed)


def _check_source(
    env: Env,
    adapters_by_id: Mapping[str, ToolAdapter],
    desired: Mapping[str, DesiredState],
) -> None:
    """Refuse when the shared config, or the set of active tools, is not what the plan came from.

    The engine calls it while it holds the lock.
    """
    try:
        source = load_source(env.config_dir, list(adapters_by_id))
    except SourceError as exc:
        raise PlanError(f"the shared config changed: {exc}; nothing was written") from exc
    active = _active_ids(source, detect_all(env, versions=False))
    if desired_all(source, active) != desired:  # it has one key per active tool
        raise PlanError(f"the shared config or the set of tools changed; {AGAIN}")


def run(args: argparse.Namespace, ctx: CommandContext) -> int:
    """Run the sync command: reconcile shared source config with detected tools."""
    try:
        unfinished = journal.find_unfinished(ctx.env.state_dir)
    except JournalError as exc:
        warn(ctx, exc.advice())
        return 1
    if unfinished:
        warn(ctx, OpenOperationError(unfinished).recovery_hint())
        return 1

    # (1) Check if initialised
    config_file = ctx.env.config_dir / SOURCE_CONFIG_NAME
    if not config_file.is_file():
        warn(ctx, f"Missing {SOURCE_CONFIG_NAME}. To initialise, run `all-agents init`.")
        return 1

    # (2) Load source
    adapters_by_id = {a.id: a for a in all_adapters()}
    try:
        source_config = load_source(ctx.env.config_dir, list(adapters_by_id.keys()))
    except SourceError as exc:
        warn(ctx, str(exc))
        return 1

    # (3) Detections and tool filtering
    detections = detect_all(ctx.env, versions=False)
    active_ids = _active_ids(source_config, detections)
    candidate_ids = set(active_ids)

    if getattr(args, "tool", None):
        for t in args.tool:
            if t not in adapters_by_id:
                warn(
                    ctx,
                    f"unknown tool '{t}'; valid tools: {', '.join(sorted(adapters_by_id.keys()))}",
                )
                return 1
        candidate_ids &= set(args.tool)

    if not candidate_ids:
        if is_real_run(args, ctx) and not protect_existing_state(ctx):
            return 1
        say(ctx, "nothing to sync")
        return 0

    # (4) Print detection warnings of chosen tools
    for d in detections:
        if d.tool in candidate_ids:
            for w in d.warnings:
                warn(ctx, w)

    # (5) Kinds filter
    if getattr(args, "only", None):
        kinds = frozenset(k if isinstance(k, Kind) else Kind(k) for k in args.only)
    else:
        kinds = None

    # (6) Desired state and plan generation
    # Selected tools and kinds decide what is written. Every active tool protects the shared skill
    # links it still wants (docs/decisions/0027).
    chosen_ids = sorted(candidate_ids)
    desired = desired_all(source_config, active_ids)
    active_adapters = [adapters_by_id[tid] for tid in chosen_ids]
    consumers = [adapters_by_id[tid] for tid in active_ids]

    def make_plan() -> Plan:
        plan = build_plan(ctx.env, active_adapters, desired, kinds=kinds, consumers=consumers)
        return finalize(ctx.env, plan)

    try:
        plan = make_plan()
    except JournalError as exc:
        warn(ctx, exc.advice())
        return 1
    except PlanError as exc:
        warn(ctx, str(exc))
        return 1

    # (7) Print plan
    say(ctx, render_plan(plan))

    # (8) Has conflicts
    has_conflicts = any(
        isinstance(op, Conflict) for op in (getattr(plan, "items", None) or plan.ops)
    )

    # (9) Executable check
    if not plan.executable:
        if is_real_run(args, ctx) and not protect_existing_state(ctx):
            return 1
        if has_conflicts:
            say(ctx, "Nothing to apply; conflicts exist.")
            return 3
        say(ctx, "Nothing to do: all tools are in sync.")
        return 0

    # (10) Dry-run check
    if getattr(args, "dry_run", False):
        say(ctx, "Dry run: nothing was written.")
        return 3 if has_conflicts else 0

    # (11) Confirmation
    if not getattr(args, "yes", False):
        if not ctx.is_interactive:
            say(ctx, "Dry run only: not interactive; pass --yes to apply")
            return 0
        if not confirm(ctx, f"Apply {len(plan.executable)} change(s)?"):
            return 0

    # (12) Apply plan
    try:
        op_id = apply_plan(
            ctx.env,
            plan,
            label="sync",
            run_cli=ctx.run_cli,
            warn=lambda m: warn(ctx, m),
            observer=cli_observer(ctx.env),
            check_source=lambda: _check_source(ctx.env, adapters_by_id, desired),
            wanted_links=lambda: link_consumers(ctx.env, consumers, desired),
        )
    except EngineLockedError as exc:
        warn(ctx, str(exc))
        return 1
    except OpenOperationError as exc:
        warn(ctx, exc.recovery_hint())
        return 1
    except (PlanError, ApplyError, StateDirError) as exc:
        warn(ctx, str(exc))
        return 1
    except JournalError as exc:
        warn(ctx, exc.advice())
        return 1

    if op_id:
        say(ctx, f"applied operation {op_id}")

    # (13) Re-plan verification
    try:
        re_plan = make_plan()
    except JournalError as exc:
        warn(ctx, exc.advice())
        return 1
    except PlanError as exc:
        warn(ctx, str(exc))
        return 1
    if re_plan.executable:
        warn(ctx, f"warning: {len(re_plan.executable)} change(s) still pending after apply")

    re_has_conflicts = has_conflicts or any(
        isinstance(op, Conflict) for op in (getattr(re_plan, "items", None) or re_plan.ops)
    )
    if re_has_conflicts:
        return 3
    return 0
