"""The state directory in a run that ends with nothing to do (docs/decisions/0036)."""

from __future__ import annotations

import argparse
from pathlib import Path

from ..context import CommandContext
from ..engine import journal
from ..engine.errors import StateDirError
from ..model import Kind
from ..ui import warn


def is_real_run(args: argparse.Namespace, ctx: CommandContext) -> bool:
    """False for a dry run, and for a run that could not ask before it changes something."""
    if getattr(args, "dry_run", False):
        return False
    return bool(getattr(args, "yes", False)) or ctx.is_interactive


def protect_existing_state(ctx: CommandContext) -> bool:
    """Correct the permissions of an existing state directory; False if the command must stop."""
    try:
        notice = journal.protect_existing_state_dir(ctx.env.state_dir)
    except StateDirError as exc:
        warn(ctx, str(exc))
        return False
    if notice:
        warn(ctx, notice)
    return True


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


def unfinished_operations(state_dir: Path, known_tools: set[str]) -> list[dict]:
    """Read pending changes without locking or creating state."""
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
