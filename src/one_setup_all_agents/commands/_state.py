"""The state directory in a run that ends with nothing to do (docs/decisions/0036)."""

from __future__ import annotations

import argparse

from ..context import CommandContext
from ..engine import journal
from ..engine.errors import StateDirError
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
