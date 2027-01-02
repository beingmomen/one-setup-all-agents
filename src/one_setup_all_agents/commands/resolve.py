"""Implementation of the `all-agents resolve` command (docs/decisions/0026).

It shows the items in which one tool differs from the shared config, lets a person choose an action
for each, shows exactly what would be written, and writes it after one confirmation. Without a
terminal, and with `--preview`, it only shows what it found.
"""

from __future__ import annotations

import argparse
import json
import os
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace

from .._core.mask import mask_name, mask_text, printable
from .._core.named import Apart
from ..adapters import ToolAdapter, all_adapters
from ..adapters.base import ConfigUnreadable
from ..config_source import (
    INSTRUCTIONS_NAME,
    SOURCE_CONFIG_NAME,
    ServerEntry,
    SourceConfig,
    SourceError,
    desired_all,
    entry_fields,
    load_source,
)
from ..context import CommandContext
from ..detect import detect_all, mask_home
from ..drift import preview, report, resolve
from ..drift.model import Action, Record, State, item_id
from ..drift.resolve import (
    TAKES_LOCAL,
    WRITES_SOURCE,
    Choice,
    Decision,
    Finding,
    SelectorError,
    common_choices,
    select,
)
from ..drift.stored import entry_diff, known_values
from ..engine import fsops, journal
from ..engine.apply import apply_plan
from ..engine.errors import (
    ApplyError,
    EngineError,
    JournalError,
    OpenOperationError,
    PlaceError,
    PlanError,
    StaleError,
    recovery_command,
    undo_command,
)
from ..engine.plan import build_plan, link_consumers, work_lines
from ..engine.preflight import show_refusals
from ..model import Detection, EditFile, ItemRef, Kind, Link, Plan, Transfer, Unsupported
from ..paths import config_dir_option, state_dir_option
from ..reader import read_all
from ..ui import choose, choose_many, confirm, say, say_json, warn
from . import _policy
from ._cli import cli_observer
from ._decide import Batch, Spread, World
from ._drift import ToolView, details, observe, tool_views
from .sync import active_tools, check_source

OK, ERROR, USAGE, BLOCKED, STALE, UNFINISHED = 0, 1, 2, 3, 4, 5

NOTHING_WRITTEN = "Nothing was written."


class _Stop(Exception):
    """The command ends here, with this exit code and state."""

    def __init__(self, code: int, state: str, reason: str, *, op_id: str | None = None) -> None:
        self.code, self.state, self.op_id = code, state, op_id
        super().__init__(reason)


@dataclass(frozen=True)
class _Look:
    """What was found, before anything is chosen."""

    world: World
    plan: Plan  # the plan of a plain `sync`, for the details of a row
    findings: Sequence[Finding]  # the items to show: all that differ, or the selected ones
    is_selected: bool  # the person named the items with `--item`
    settled: Sequence[ItemRef] = ()  # the named items for which there is nothing to decide

    @property
    def view(self) -> ToolView:
        return self.world.views[self.world.tool]

    @property
    def label(self) -> str:
        return self.view.adapter.label

    @property
    def open(self) -> list[Finding]:
        """The items for which something can be chosen."""
        return [finding for finding in self.findings if finding.choices]

    @property
    def stuck(self) -> list[Finding]:
        """The named items for which nothing can be chosen."""
        return [f for f in self.findings if not f.choices] if self.is_selected else []

    def details(self, record: Record) -> report.Details:
        return details(self.world.env, self.view, self.plan, record)


def run(args: argparse.Namespace, ctx: CommandContext) -> int:
    """Run the resolve command: settle the differences between one tool and the shared config."""
    as_json = bool(args.json)
    try:
        look = _look(args, ctx)
        if getattr(args, "defer", False):
            return _defer(args, ctx, look)
        if args.preview or not ctx.is_interactive:
            return _inspect(ctx, look, as_json=as_json)
        return _interactive(ctx, look)
    except (EOFError, KeyboardInterrupt):  # only before the apply, which handles its own
        if as_json:
            _report_stop(ctx, _Stop(ERROR, "error", "interrupted"), as_json=True)
            return ERROR
        say(ctx, f"\nCancelled. {NOTHING_WRITTEN}")
        return OK
    except (_Stop, SourceError, EngineError, OSError, ConfigUnreadable) as exc:
        stop = _stop_for(ctx, exc)
        _report_stop(ctx, stop, as_json=as_json)
        return stop.code
    except (UnicodeError, RecursionError) as exc:  # a value that this program cannot handle
        reason = f"a config holds a value that cannot be processed ({type(exc).__name__})"
        _report_stop(ctx, _Stop(ERROR, "error", reason), as_json=as_json)
        return ERROR


def _defer(args, ctx: CommandContext, look: _Look) -> int:
    """A separately confirmed batch never authorizes a tool or source edit."""
    from ..drift.defer import signature

    def selected(current):
        rows = {}
        for finding in current.findings:
            record = finding.record
            item = current.world.items.get(record.ref)
            row = signature(item) if item else None
            if row is None or record.state in (None, State.UNREADABLE):
                raise _Stop(BLOCKED, "blocked", "Only confirmed differences can be deferred.")
            rows[item.ref] = row
        if current.settled or not rows:
            raise _Stop(BLOCKED, "blocked", "Select only items that differ.")
        return rows

    rows = selected(look)
    if args.json:
        changes = [{"id": item_id(r), "tool": r.tool, "kind": r.kind.value,
                    "name": mask_name(r.key), "action": "defer"} for r in rows]
        say_json(ctx, {"schema": 1, "state": "preview", "changes": changes, "blockers": []})
        return OK
    for finding in look.findings:
        say(ctx, f"Defer: {preview.title(finding.record)}")
    say(ctx, "Only session notices change, until either side changes. Status stays visible.")
    if args.preview or not ctx.is_interactive or not confirm(ctx, "Record these deferrals?"):
        say(ctx, NOTHING_WRITTEN)
        return OK

    def check():
        if selected(_look(args, ctx)) != rows:
            raise PlanError("The selected differences changed. Preview again.")

    op_id = apply_plan(ctx.env, Plan(), label="resolve", defer=rows, check_source=check)
    if op_id:
        say(ctx, f"applied operation {op_id}")
        say(ctx, f"To reverse it, run `{undo_command(ctx.env)}`.")
    else:
        say(ctx, "Already deferred.")
    return OK


def _stop_for(ctx: CommandContext, exc: Exception) -> _Stop:
    """How the command ends after `exc`: the exit codes of docs/decisions/0026."""
    if isinstance(exc, _Stop):
        return exc
    if isinstance(exc, OpenOperationError):
        return _unfinished(ctx, exc.op_ids)
    if isinstance(exc, ApplyError):
        if exc.reverted:
            return _Stop(STALE if exc.stale else ERROR, "error", str(exc))
        command = recovery_command(ctx.env, exc.op_id)
        reason = f"{exc}\nThis run is not finished. Run `{command}`"
        return _Stop(UNFINISHED, "needs_inspection", reason, op_id=exc.op_id)
    if isinstance(exc, PlaceError):
        return _Stop(BLOCKED, "blocked", str(exc))
    if isinstance(exc, (PlanError, StaleError)):
        return _Stop(STALE, "error", str(exc))
    if isinstance(exc, JournalError):
        return _Stop(ERROR, "error", exc.advice())
    if isinstance(exc, OSError):
        where = exc.filename or "unknown file"
        return _Stop(ERROR, "error", f"a file cannot be read ({type(exc).__name__}): {where}")
    return _Stop(ERROR, "error", str(exc))


def _report_stop(ctx: CommandContext, stop: _Stop, *, as_json: bool) -> None:
    if not as_json:
        (say if stop.code == OK else warn)(ctx, str(stop))
        return
    blockers = [] if stop.state == "noop" else [preview.blocker_json(str(stop))]
    document = {"schema": 1, "state": stop.state, "changes": [], "blockers": blockers}
    if stop.op_id is not None:
        document["operation_id"] = stop.op_id
    say_json(ctx, document)


def _unfinished(ctx: CommandContext, op_ids: Sequence[str]) -> _Stop:
    hint = OpenOperationError(op_ids).recovery_hint(ctx.env)
    return _Stop(UNFINISHED, "needs_inspection", hint, op_id=op_ids[-1])  # the newest goes first


# -- looking -------------------------------------------------------------------------------------


def _look(args: argparse.Namespace, ctx: CommandContext) -> _Look:
    env = ctx.env
    adapters = {a.id: a for a in all_adapters()}
    if args.tool not in adapters:
        valid = ", ".join(sorted(adapters))
        raise _Stop(USAGE, "error", f"unknown tool '{args.tool}'; valid tools: {valid}")
    unfinished = journal.find_unfinished(env.state_dir)
    if unfinished:
        raise _unfinished(ctx, unfinished)
    if not (env.config_dir / SOURCE_CONFIG_NAME).is_file():
        reason = f"Missing {SOURCE_CONFIG_NAME}. To initialise, run `all-agents init`."
        raise _Stop(ERROR, "error", reason)
    source = load_source(env.config_dir, list(adapters))
    detections = detect_all(env, versions=False)
    if args.tool not in active_tools(source, detections):
        raise _inactive(args, adapters[args.tool], detections)
    return _survey(args, ctx, adapters, source, detections)


def _inactive(
    args: argparse.Namespace, adapter: ToolAdapter, detections: Sequence[Detection]
) -> _Stop:
    is_installed = any(d.tool == adapter.id and d.installed for d in detections)
    why = "is turned off in the shared config" if is_installed else "was not found on this machine"
    reason = f"{adapter.label} {why}, so `resolve` does not change it"
    if args.item:
        return _Stop(BLOCKED, "blocked", reason)
    return _Stop(OK, "noop", reason)


def _survey(
    args: argparse.Namespace,
    ctx: CommandContext,
    adapters: Mapping[str, ToolAdapter],
    source: SourceConfig,
    detections: Sequence[Detection],
) -> _Look:
    env, active = ctx.env, active_tools(source, detections)
    chosen = [adapters[tool] for tool in active]
    desired = desired_all(source, active)
    plan = show_refusals(env, build_plan(env, chosen, desired))
    ledger = journal.owned(env.state_dir)
    views = tool_views(source, chosen, read_all(env, chosen, detections), desired, ledger)
    view = views[args.tool]
    seen = observe(env, [view], plan, unfinished=False)
    records = seen.records(plan, unfinished=False)
    items = {item.ref: item for item in seen.items}
    world = World(
        env, adapters, detections, source, desired, views, args.tool, items,
        notify=lambda line: say(ctx, line),
    )
    settled: list[ItemRef] = []
    if args.item:
        inventory = dict.fromkeys(world.items)
        for conflict in plan.conflicts:
            ref = conflict.subject
            if (
                not conflict.disable_blocked
                or ref is None
                or ref.tool != args.tool
                or ref in inventory
            ):
                continue
            inventory[ref] = None
            general = next((r for r in records if r.ref is None and r.kind is ref.kind), None)
            if general:
                reasons = (*view.reader_errors(ref.kind), conflict.reason)
                records.append(
                    replace(
                        general, ref=ref, disable_blocked=True, blockers=reasons, action=Action.NONE
                    )
                )
        recorded = {row.ref for row in records}
        for ref, item in world.items.items():
            if (
                ref.kind is Kind.MCP
                and ref not in recorded
                and ref.key in desired[args.tool].mcp
                and Kind.MCP in world.adapter.capabilities
            ):
                records.append(
                    Record(ref.tool, ref.kind, ref, owned=item.owned, origin=item.origin)
                )
        records, settled = _selected(args.item, view, records, list(inventory))
    findings = [
        world.finding(record, named=bool(args.item)) for record in sorted(records, key=_order)
    ]
    return _Look(world, plan, findings, bool(args.item), settled)


def _order(record: Record) -> tuple[str, str]:
    return record.kind.value, record.ref.key if record.ref else ""


def _selected(
    selectors: Sequence[str], view: ToolView, records: Sequence[Record], items: Sequence[ItemRef]
) -> tuple[list[Record], list[ItemRef]]:
    """The records of the named items, and those of them that have none, because nothing about them
    is to be decided."""
    tool, hidden = view.adapter.id, []
    for row in records:  # a kind that cannot be read: its items are known only by name
        if row.ref is None and row.state is State.UNREADABLE:
            keys = {*view.wanted(row.kind), *view.owned.get(row.kind.value, ())}
            refs = [ItemRef(tool, row.kind, key) for key in sorted(keys)]
            hidden += [
                Record(tool, row.kind, ref, State.UNREADABLE, blockers=view.reader_errors(row.kind))
                for ref in refs
                if ref not in items
            ]
    known = [*items, *(row.ref for row in hidden)]
    try:
        refs = select(selectors, known)
    except SelectorError as exc:
        unread = sorted({row.kind.value for row in records if row.ref is None})
        note = f"; the {', '.join(unread)} of this tool cannot be read" if unread else ""
        raise _Stop(USAGE, "error", f"{exc}{note}") from exc
    rows = [row for row in [*records, *hidden] if row.ref in refs]
    seen = {row.ref for row in rows}
    return rows, [ref for ref in refs if ref not in seen]


# -- showing without writing ---------------------------------------------------------------------


def _inspect(ctx: CommandContext, look: _Look, *, as_json: bool) -> int:
    """`--preview`, and every run without a terminal."""
    code = BLOCKED if look.stuck else OK
    if as_json:
        state = "blocked" if look.findings else "noop"
        if look.open and not look.stuck:
            state = "selection_required"
        document = {
            "schema": 1,
            "state": state,
            "changes": [],  # nothing is chosen yet, so nothing is planned
            "blockers": [b for f in look.findings for b in preview.blockers_json(f)],
            "choices": [preview.choice_json(f, look.details(f.record)) for f in look.findings],
        }
        say_json(ctx, document)
        return code
    _show_findings(ctx, look, with_choices=True)
    if look.open and not look.stuck:
        say(ctx, "To choose, run this in a terminal:")
        say(ctx, f"  {_command(ctx, look)}")
    say(ctx, NOTHING_WRITTEN)
    return code


def _command(ctx: CommandContext, look: _Look) -> str:
    """The command that opens the choice: ids only, because a name may hold anything."""
    options = config_dir_option(ctx.env) + state_dir_option(ctx.env)
    command = f"all-agents{options} resolve --tool {look.world.tool}"
    if look.is_selected:
        command += "".join(f" --item {item_id(f.record.ref)}" for f in look.open)
    return command


def _show_findings(ctx: CommandContext, look: _Look, *, with_choices: bool) -> None:
    for ref in look.settled:
        say(ctx, preview.settled_line(ref, look.label, is_left_out=look.world.items[ref].excluded))
    if not look.findings:
        what = "" if look.is_selected else f"{look.label} and the shared config are equal. "
        say(ctx, f"{what}There is nothing to choose.")
        return
    if all(
        f.policy
        and f.record.state is None
        and not f.record.blockers
        and not f.record.disable_blocked
        for f in look.findings
    ):
        say(ctx, f"{look.label}: named MCP policy choices.")
    elif any(f.record.state is None for f in look.findings):
        say(ctx, f"{look.label}: {len(look.findings)} item(s) need attention.")
    else:
        say(ctx, f"{look.label}: {len(look.findings)} item(s) differ from the shared config.")
    for finding in look.findings:
        lines = preview.finding_lines(
            finding, look.details(finding.record), look.label, with_choices=with_choices
        )
        say(ctx, "\n".join(["", *lines]))
    say(ctx, "")


# -- choosing ------------------------------------------------------------------------------------


def _interactive(ctx: CommandContext, look: _Look) -> int:
    _show_findings(ctx, look, with_choices=False)
    if look.stuck:
        say(ctx, NOTHING_WRITTEN)
        return BLOCKED
    if not look.open:
        say(ctx, NOTHING_WRITTEN)
        return OK
    findings = look.open
    if not look.is_selected and len(findings) > 1:
        titles = [preview.title(finding.record) for finding in findings]
        numbers = choose_many(ctx, "Which items do you want to settle now?", titles)
        findings = [findings[number - 1] for number in numbers or ()]
    while True:
        batch = _choose_batch(ctx, look, findings)
        if batch is None:
            say(ctx, f"Nothing chosen. {NOTHING_WRITTEN}")
            return OK
        if not batch.blockers:
            break
        alone = len(batch.decisions) == 1
        head = "This choice does not work." if alone else "These choices do not work together."
        say(ctx, f"{head} {NOTHING_WRITTEN}")
        for ref, reasons in batch.blockers.items():
            name = preview.title(_record(look, ref)) if ref else "all of them"
            if ref in batch.refused_content:
                name = f"{name}: {Choice.IMPORT.value} is not possible"
            say(ctx, "\n".join(f"  {name}: {reason}" for reason in reasons))
        findings = [
            _without_import(f) if f.record.ref in batch.refused_content else f for f in findings
        ]
        if look.is_selected and not all(f.choices for f in findings):
            return BLOCKED  # as when nothing could be chosen for a named item from the start
        findings = [f for f in findings if f.choices]
        if not findings:
            return OK
        say(ctx, "Choose again, or skip an item.")
    batch = _choose_spread(ctx, look, batch)
    _show_preview(ctx, look, batch)
    if not confirm(ctx, "Do this?"):
        say(ctx, f"Cancelled. {NOTHING_WRITTEN}")
        return OK
    return _apply(ctx, look, batch)


def _without_import(finding: Finding) -> Finding:
    """`finding` once its skill was read for an `import` and refused: it is not offered again."""
    choices = tuple(choice for choice in finding.choices if choice is not Choice.IMPORT)
    return replace(finding, choices=choices)


def _record(look: _Look, ref: ItemRef) -> Record:
    return next(f.record for f in look.findings if f.record.ref == ref)


def _choose_batch(ctx: CommandContext, look: _Look, findings: Sequence[Finding]) -> Batch | None:
    """Ask for one action per item. None when every item is skipped."""
    same = _choose_for_all(ctx, look, findings) if len(findings) > 1 else None
    decisions: dict[ItemRef, Decision] = {}
    for finding in findings:
        choice = same or _choose_one(ctx, look, finding)
        if choice in resolve.POLICY:
            policy = _choose_policy(ctx, look, finding, choice)
            if policy:
                decisions[finding.record.ref] = policy
            continue
        origin = _choose_version(ctx, look, finding, choice) if choice in TAKES_LOCAL else None
        if choice is Choice.SKIP or (choice in TAKES_LOCAL and origin is None):
            continue
        decisions[finding.record.ref] = look.world.decision(choice, origin)
    if not decisions:
        return None
    return look.world.batch(decisions)


def _choose_for_all(ctx: CommandContext, look: _Look, findings: Sequence[Finding]) -> Choice | None:
    """One action for all of `findings`, or None to choose one by one."""
    common = [c for c in common_choices(findings) if c not in resolve.POLICY]
    # the same action must also mean the same: `apply-shared` can write an item or remove it
    alike = {(f.record.kind, f.record.state, f.record.owned, f.shared) for f in findings}
    if not common or len(alike) > 1:
        return None
    options = ["choose for each item on its own"]
    options += [preview.meaning(choice, findings[0], look.label) for choice in common]
    number = choose(ctx, f"One action for all {len(findings)} items?", options)
    return None if number in (None, 1) else common[number - 2]


def _choose_one(ctx: CommandContext, look: _Look, finding: Finding) -> Choice:
    choices = [*finding.choices, Choice.SKIP]
    options = [preview.meaning(choice, finding, look.label) for choice in choices]
    number = choose(ctx, f"{preview.title(finding.record)}: what do you want to do?", options)
    if number is None:
        say(ctx, "No number from the list, so it is skipped.")
        return Choice.SKIP
    return choices[number - 1]


def _choose_policy(ctx, look, finding, choice):
    scopes = finding.policy["scopes"][choice.value]
    scope = scopes[0]
    if len(scopes) > 1:
        number = choose(
            ctx,
            "Which scope?",
            [f"here ({look.world.tool})" if s == "here" else "global" for s in scopes],
        )
        if not number:
            return None
        scope = scopes[number - 1]
    answers = []
    if scope == "global" and choice is Choice.DISABLE:
        for tool in finding.policy["required_switchless"]:
            ref = replace(finding.record.ref, tool=tool)
            seen = _policy.evidence(look.world, ref)
            say(
                ctx,
                _policy.describe(look.world, ref, seen) + ": no native switch. "
                "Remove prevents installation and allows only safe owned withdrawal "
                "in confirmed scope or on later sync. "
                "Keep allows activation on sync and clears this tool's exclusion.",
            )
            for outcome, description in finding.policy["switchless_effects"].get(tool, {}).items():
                say(ctx, f"  {outcome}, if chosen everywhere: {description}")
            answer = choose(ctx, f"Policy for {tool}?", ["remove", "keep active"])
            if not answer:
                return None
            answers.append((tool, "remove" if answer == 1 else "keep"))
    decision = Decision(choice, scope=scope, answers=tuple(answers))
    if answers and all(value == "keep" for _, value in answers):
        try:
            _policy.candidate(look.world, finding.record.ref, decision)
        except resolve.Refused as exc:
            say(ctx, f"{exc}; skipping this item.")
            return None
    return decision


def _choose_version(
    ctx: CommandContext, look: _Look, finding: Finding, choice: Choice
) -> str | None:
    """The tool whose version the shared config gets. Asked only when other tools hold another one.
    None: the person chose none of them."""
    world, ref = look.world, finding.record.ref
    variants = world.variants(ref)
    if not variants:
        return world.tool
    candidates, blocked = {}, []
    for tool in [world.tool, *variants]:
        batch = world.batch({ref: world.decision(choice, tool)})
        if batch.blockers:
            reasons = [reason for texts in batch.blockers.values() for reason in texts]
            blocked.append(f"  {_label(world, tool)}: {'; '.join(reasons)}")
        else:
            candidates[tool] = batch
    tools = list(candidates)
    if world.tool not in candidates:
        raise PlanError("the selected version changed; run resolve again")
    name = preview.title(finding.record)
    say(ctx, f"Other tools have their own version of {name}:")
    apart = Apart()  # for all versions
    for tool in tools:
        lines = _version_lines(look, ref, tool, candidates[tool], apart)
        say(ctx, "\n".join([f"  {_label(world, tool)}:", *(f"  | {line}" for line in lines)]))
    if blocked:
        say(ctx, "\n".join(["These cannot be used:", *blocked]))
    options = [f"the version of {_label(world, tool)}" for tool in tools]
    number = choose(ctx, "Which version should the shared config get?", options)
    if number is None:
        say(ctx, "No number from the list, so it is skipped.")
        return None
    chosen = tools[number - 1]
    if ref.kind is Kind.MCP:
        world.check_version(candidates[chosen])
    return chosen


def _version_lines(
    look: _Look, ref: ItemRef, tool: str, batch: Batch, apart: Apart
) -> Sequence[str]:
    """The version of `tool` as the shared config would get it, masked."""
    world = look.world
    if ref.kind is not Kind.INSTRUCTIONS:
        server = batch.source.servers[ref.key].server
        return report.server_lines(server, _home(look), apart)
    shared = world.source.instructions_core
    before = None if shared is None else (shared.rstrip("\n") + "\n").encode()
    sides = ("shared instructions now", _label(world, tool))
    after = world.core_of(tool).encode("utf-8")
    file = world.file_of(tool)
    diff, _words = preview.text_change(before, after, sides, _home(look), file, apart)
    return diff or ["the same lines as the shared instructions"]


def _label(world: World, tool: str) -> str:
    return world.adapters[tool].label


# -- the other tools -----------------------------------------------------------------------------


def _choose_spread(ctx: CommandContext, look: _Look, batch: Batch) -> Batch:
    """Ask which other tools get the chosen items in this run too. `batch` has no blockers, and it
    is what stays when none is chosen (docs/decisions/0039)."""
    world = look.world
    if not world.others:
        return batch
    if any(r.kind is Kind.SKILLS and d.choice is Choice.IMPORT for r, d in batch.decisions.items()):
        say(ctx, resolve.SKILL_IMPORT_LATER)
    offer = world.consumers(batch, look.plan)
    _show_refused(ctx, look, offer)
    options = list(offer.offered)
    if not options:
        return batch
    total = offer.spreadable
    items = "item" if total == 1 else "items"
    while options:
        names = [
            resolve.SPREAD_OPTION.format(
                label=_label(world, tool),
                count=len(offer.offered[tool]),
                total=f"{total} {items}",
            )
            for tool in options
        ]
        numbers = choose_many(ctx, resolve.SPREAD_QUESTION, names)
        if not numbers:
            break
        chosen = [options[number - 1] for number in numbers]
        widened = world.batch(batch.decisions, spread=offer.only(chosen))
        if not widened.blockers:
            return widened
        _show_blocked(ctx, look, widened.blockers)
        # a tool with a blocker of its own goes; a clash leaves the choice open
        blocked = {ref.tool for ref in widened.blockers if ref is not None}
        options = [tool for tool in options if tool not in blocked]
    say(ctx, resolve.SPREAD_NONE.format(label=look.label))
    return batch


def _show_refused(ctx: CommandContext, look: _Look, offer: Spread) -> None:
    if not offer.refused:
        return
    lines = [resolve.SPREAD_REFUSED_HEAD]
    for tool, refused in offer.refused.items():
        label = _label(look.world, tool)
        for ref, reason in refused:
            name = preview.title(_record(look, ref))
            lines.append(f"  {label}, {name}: {printable(mask_text(reason))}")
        if tool in offer.advised:
            lines.append(f"  {resolve.SPREAD_RUN_RESOLVE.format(label=label, tool=tool)}")
    say(ctx, "\n".join(lines))


def _show_blocked(
    ctx: CommandContext, look: _Look, blockers: Mapping[ItemRef | None, Sequence[str]]
) -> None:
    """Why the chosen tools cannot be written. A blocker of the selected tool, or of no tool, is a
    clash with the choice as a whole."""
    theirs, clash = [], []
    for ref, reasons in blockers.items():
        if ref is not None and ref.tool != look.world.tool:
            name = preview.title(_record(look, replace(ref, tool=look.world.tool)))
            theirs += [f"  {_label(look.world, ref.tool)}, {name}: {reason}" for reason in reasons]
        else:
            name = "all of them" if ref is None else preview.title(_record(look, ref))
            clash += [f"  {name}: {reason}" for reason in reasons]
    if theirs:
        say(ctx, "\n".join([resolve.SPREAD_BLOCKED_HEAD, *theirs]))
    if clash:
        say(ctx, "\n".join([resolve.SPREAD_CLASH.format(label=look.label), *clash]))


# -- the exact preview ---------------------------------------------------------------------------


def _show_preview(ctx: CommandContext, look: _Look, batch: Batch) -> None:
    world = look.world
    labels = {tool: adapter.label for tool, adapter in world.adapters.items()}
    later: dict[ItemRef, list[str]] = {}
    for tool, ref, effect in world.later(batch):
        line = f"{labels[tool]} is not changed now. The next `all-agents sync` {effect}."
        later.setdefault(ref, []).append(line)
    effects = []
    for ref, decision in batch.decisions.items():
        lines = list(later.get(ref, ()))
        if decision.choice is Choice.REMOVE_SHARED:
            lines += [f"{labels[tool]}: {what}." for tool, what in world.inactive(ref.key)]
        if decision.choice in resolve.POLICY:
            entry = batch.source.servers[ref.key]
            retained = ", ".join(entry.disabled_for) or "none"
            lines.append(f"Globally enabled: {entry.server.enabled}; disabled_for: {retained}.")
            for other, effect in batch.policy.items():
                if other.key != ref.key:
                    continue
                now = effect.work and (other == ref or other in batch.spread_shown)
                when = (
                    "now"
                    if now
                    else "later only if still safe on sync"
                    if effect.work
                    else "no immediate write"
                )
                lines.append(
                    f"{_policy.describe(world, other, effect.seen)}: {when}: {effect.message}"
                )
        kept_by: tuple[str, ...] = ()
        if ref.kind is Kind.INSTRUCTIONS:
            (in_source, source_words), (in_tool, tool_words) = _text_changes(look, batch, ref)
        elif ref.kind is Kind.SKILLS:
            in_source, in_tool = (), ()
            source_words = _copy_words(look, batch, ref)
            if decision.choice is Choice.EXCLUDE_SKILL_GROUP:
                group = sorted(batch.skill_groups[ref][1])
                changed = [labels[tool] for tool in group
                           if ref.key not in world.source.tools[tool].skills_exclude]
                source_words = (
                    f"Add to skills_exclude for {', '.join(changed)}.",
                    f"Excluded after this run in {', '.join(labels[tool] for tool in group)}.",
                )
            tool_words = _entry_words(look, batch, ref, world.items[ref].member)
            kept_by = tuple(
                labels[claim.tool]
                for op in batch.plan.ops
                if isinstance(op, Transfer) and ref in op.releases
                for claim in op.claims
            )
        else:
            in_source, source_words = _source_diff(look, batch, ref), ()
            in_tool, tool_words = _tool_diff(look, batch, ref), ()
        effects.append(
            preview.ItemEffect(
                next(f for f in look.findings if f.record.ref == ref),
                decision,
                in_source=in_source,
                in_tool=in_tool,
                is_given_up=ref in batch.disown,
                stays_behind=batch.stays_behind.get(ref, ()),
                later=tuple(lines),
                source_words=source_words,
                tool_words=tool_words,
                notes=(
                    world.skill_notes(
                        ref, decision, batch.plan, [one.tool for one in _scope(batch, ref)]
                    )
                    if ref.kind is Kind.SKILLS
                    else _notes(world, ref, decision)
                ),
                kept_by=kept_by,
                also=tuple(_also(look, batch, other) for other in _scope(batch, ref)),
            )
        )
    gaps = [(op.tool, op.reason) for op in batch.plan.ops if isinstance(op, Unsupported)]
    steps = work_lines(batch.plan)
    lines = preview.preview_lines(effects, steps, gaps, labels, look.label)
    lines += preview.comment_lines(batch.lost_comments, "the shared config")
    for tool, comments in batch.lost_in_tool.items():
        lines += preview.comment_lines(comments, f"the file of {labels[tool]}")
    lines += [f"warning: {printable(text)}" for text in batch.source_warnings]
    warnings = [w for found in batch.secret_warnings.values() for w in found]
    lines += preview.warning_lines(warnings)
    say(ctx, "\n".join(lines))


def _scope(batch: Batch, ref: ItemRef) -> list[ItemRef]:
    """The same item in each other tool that the run changes too."""
    return [one for one in batch.spread_shown if (one.kind, one.key) == (ref.kind, ref.key)]


def _also(look: _Look, batch: Batch, ref: ItemRef) -> tuple[str, tuple[str, ...]]:
    """The name of another tool in the scope, and what changes there."""
    world, label = look.world, _label(look.world, ref.tool)
    if ref in batch.disown:
        return label, (preview.GIVEN_UP.format(label=label),)
    lines = []
    if ref.key not in world.views[ref.tool].owned.get(ref.kind.value, ()):
        lines.append(preview.LOOKS_AFTER.format(label=label))
    steps = (*batch.plan.executable, *(op for op in batch.plan.ops if isinstance(op, Transfer)))
    if not any(ref in (*op.claims, *op.releases) for op in steps):
        return label, (*lines, preview.RECORD_ONLY.format(label=label))
    link = None
    if ref.kind is Kind.INSTRUCTIONS:
        diff, words = _file_change(look, batch, ref)
        link = world.link_of_file(ref.tool)  # a file that other tools have too changes for them
    elif ref.kind is Kind.SKILLS:
        diff, words = (), _entry_words(look, batch, ref, batch.spread_shown[ref])
    else:
        diff, words = _tool_diff(look, batch, ref), ()
    lines += preview.link_lines(link, ref.kind, is_effect=True)
    return label, (*lines, *(f"| {line}" for line in diff), *words)


def _file_change(
    look: _Look, batch: Batch, ref: ItemRef
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """What changes in the instructions file of the tool of `ref`."""
    if ref not in batch.stored:
        return (), ()
    label = _label(look.world, ref.tool)
    sides = (f"{label} now", f"{label} after")
    file = look.world.file_of(ref.tool)
    return preview.text_change(*batch.stored[ref], sides, _home(look), file)


def _text_changes(
    look: _Look, batch: Batch, ref: ItemRef
) -> list[tuple[tuple[str, ...], tuple[str, ...]]]:
    """What changes in the shared instructions, and in the file of the tool."""
    in_source = ((), ())
    if batch.decisions[ref].choice in WRITES_SOURCE and batch.source_text is not None:
        sides = ("shared instructions now", "shared instructions after")
        in_source = preview.text_change(*batch.source_text, sides, _home(look), INSTRUCTIONS_NAME)
    return [in_source, _file_change(look, batch, ref)]


def _copy_words(look: _Look, batch: Batch, ref: ItemRef) -> tuple[str, ...]:
    """The files that an import writes into the shared config."""
    staged = batch.imports.get(ref)
    if staged is None:
        return ()
    place = next(skill.path for skill in batch.source.skills if skill.name == ref.key)
    files = [(report.shown_path(rel), len(data)) for rel, data, _mode in staged.files]
    return tuple(preview.copy_lines(mask_name(ref.key), look.world.shown(place), files))


def _entry_words(
    look: _Look, batch: Batch, ref: ItemRef, member: bytes | None
) -> tuple[str, ...]:
    """What changes at the entry of the tool of `ref`, from the steps of the plan. `member` is
    what that tool stores now."""
    world, lines = look.world, []
    for op in batch.plan.executable:
        if ref not in (*op.claims, *op.releases):
            continue
        if isinstance(op, EditFile):
            lines.append(_manifest_words(world, ref, member, op))
        elif isinstance(op, Link):
            lines += _link_words(world, op)
    return tuple(lines)


def _manifest_words(world: World, ref: ItemRef, member: bytes | None, op: EditFile) -> str:
    """The change of a skills manifest. It can list one name more than once: all of those
    entries go, so all of them are named."""
    listed = [] if member is None else json.loads(member)["entries"]
    name, where = mask_name(ref.key), world.shown(op.path)
    removed = ref in op.releases
    if len(listed) > 1:
        paths = ", ".join(world.shown(entry["path"]) for entry in listed)
        what = "are removed" if removed else "are changed"
        return f"the {len(listed)} entries for {name} in {where} {what} ({paths})"
    verb = "removed" if removed else "changed" if listed else "added"
    return f"the entry for {name} in {where} is {verb}"


def _link_words(world: World, op: Link) -> list[str]:
    path, kind = world.shown(op.link), fsops.link_kind(op.link)
    lines, old = [], None
    if kind == "dir":  # a copy that all-agents made: nothing else is replaced or removed
        count = sum(len(files) for _folder, _dirs, files in os.walk(op.link))
        gone = preview.file_count(count - 1)
        lines.append(f"the copy at {path} ({gone}) is deleted; an undo puts it back")
    elif kind != "absent":
        old = world.shown(fsops.read_link(op.link))
    if op.target is None:
        if old is not None:
            lines.append(
                f"the link {path} is removed; the folder it leads to ({old}) is not touched"
            )
    elif old is None:
        lines.append(f"link {path} -> {world.shown(op.target)} is made")
    else:
        lines.append(f"link {path} is changed from {old} to {world.shown(op.target)}")
    return lines


def _notes(world: World, ref: ItemRef, decision: Decision) -> tuple[str, ...]:
    """What is not copied into the shared instructions: the part of the tool alone."""
    if ref.kind is not Kind.INSTRUCTIONS or decision.choice not in TAKES_LOCAL:
        return ()
    origin = decision.origin
    part = resolve.appendix_part(world.source.appendices.get(origin))
    if not part:
        return ()
    note = resolve.APPENDIX_CUT.format(
        count=part.count("\n") - 1,  # without the blank line that separates it
        file=world.file_of(origin),
        label=_label(world, origin),
        appendix=resolve.appendix_name(origin),
    )
    return (note,)


def _source_diff(look: _Look, batch: Batch, ref: ItemRef) -> tuple[str, ...]:
    if batch.decisions[ref].choice not in WRITES_SOURCE:
        return ()

    def stored(entry: ServerEntry | None) -> bytes | None:
        return None if entry is None else json.dumps(entry_fields(entry), sort_keys=True).encode()

    now, after = (config.servers.get(ref.key) for config in (look.world.source, batch.source))
    sides = ("shared config now", "shared config after")
    return tuple(entry_diff(stored(now), stored(after), sides, _home(look)))


def _home(look: _Look) -> Callable[[str], str]:
    return lambda text: mask_home(text, look.world.env)


def _tool_diff(look: _Look, batch: Batch, ref: ItemRef) -> tuple[str, ...]:
    """The change of the tool's own entry with all that it holds, or nothing when no step touches
    it."""
    if ref not in batch.stored:
        return ()
    shared = batch.source.servers.get(ref.key)
    known = known_values([look.world.server(ref.tool, ref.key), shared and shared.server])
    label = _label(look.world, ref.tool)
    sides = (f"{label} now", f"{label} after")
    return tuple(entry_diff(*batch.stored[ref], sides, _home(look), known))


# -- writing -------------------------------------------------------------------------------------


def _apply(ctx: CommandContext, look: _Look, batch: Batch) -> int:
    world, env = look.world, ctx.env
    observer = cli_observer(env)
    if batch.policy:
        observer = _policy.guard_cli(world, batch.plan, observer)
    active = [view.adapter for view in world.views.values()]
    after = desired_all(batch.source or world.source, list(world.views))

    def check() -> None:
        check_source(env, world.adapters, world.desired)
        world.check_again(batch, observer)

    try:
        op_id = apply_plan(
            env,
            batch.plan,
            label="resolve",
            adopt=batch.adopt,
            disown=batch.disown,
            delete_authority=batch.grants,
            wanted_links=lambda: link_consumers(env, active, after),
            run_cli=ctx.run_cli,
            warn=lambda message: warn(ctx, message),
            observer=observer,
            check_source=check,
            wanted=lambda: world.read_back(batch, observer),
        )
        say(ctx, f"applied operation {op_id}")
        say(ctx, f"To reverse it, run `{undo_command(env)}`.")
    except KeyboardInterrupt:
        unfinished = journal.find_unfinished(env.state_dir)
        if unfinished:
            raise _unfinished(ctx, unfinished) from None
        reason = "interrupted; run `all-agents status` to see how things are now"
        raise _Stop(ERROR, "error", reason) from None
    return OK
