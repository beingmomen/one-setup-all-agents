"""User interaction helpers for command outputs, prompts, and selections.

Masks sensitive strings and home paths, and respects interactivity flags.
"""

from __future__ import annotations

import json
from collections.abc import Sequence

from ._core.mask import mask_fallbacks, mask_text
from .context import CommandContext
from .detect import mask_home
from .drift.model import ItemId


def _mask_multiline(text: str, ctx: CommandContext) -> str:
    """Mask secrets and home paths line by line to handle anchored tokens."""
    text = mask_fallbacks(text)  # a fallback may run across lines
    return "\n".join(mask_home(mask_text(line), ctx.env) for line in text.split("\n"))


def say(ctx: CommandContext, text: str) -> None:
    """Print an informational line to ctx.out with secrets and home paths masked."""
    masked = _mask_multiline(text, ctx)
    if not masked.endswith("\n"):
        masked += "\n"
    ctx.out.write(masked)
    ctx.out.flush()


def _mask_strings(value, ctx: CommandContext):
    if isinstance(value, ItemId):  # a digest made by `item_id`, not text from a config
        return value
    if isinstance(value, str):
        return _mask_multiline(value, ctx)
    if isinstance(value, dict):
        return {_mask_strings(k, ctx): _mask_strings(v, ctx) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_mask_strings(v, ctx) for v in value]
    return value


def say_json(ctx: CommandContext, data) -> None:
    """Print `data` as JSON with every string masked BEFORE serialising, so masking can never
    cut into the JSON syntax (a mask that runs to the end of a line would eat a closing quote)."""
    ctx.out.write(json.dumps(_mask_strings(data, ctx), indent=2) + "\n")
    ctx.out.flush()


def warn(ctx: CommandContext, text: str) -> None:
    """Print a warning line to ctx.err with secrets and home paths masked."""
    masked = _mask_multiline(text, ctx)
    if not masked.endswith("\n"):
        masked += "\n"
    ctx.err.write(masked)
    ctx.err.flush()


def confirm(ctx: CommandContext, question: str) -> bool:
    """Ask a yes/no question. Returns False when non-interactive."""
    if not ctx.is_interactive:
        say(ctx, "not asked: not interactive; pass --yes")
        return False
    ans = ctx.read_line(f"{question} [y/N]: ").strip().lower()
    return ans in ("y", "yes")


def choose_many(
    ctx: CommandContext, question: str, options: Sequence[str]
) -> list[int] | None:
    """Ask the user to choose any number of options from a 1-based numbered list.

    Accepts numbers and ranges (`1,3` or `2-4`) and `all`. Returns None when nothing was chosen, or
    when a part of the answer is not understood: a half-read answer must not decide anything.
    """
    if not ctx.is_interactive or not options:
        return None
    say(ctx, question)
    for i, opt in enumerate(options, 1):
        say(ctx, f"  {i}. {opt}")
    answer = ctx.read_line("Numbers (for example 1,3 or 2-4), or all; Enter for none: ").strip()
    if answer.lower() == "all":
        return list(range(1, len(options) + 1))
    chosen: set[int] = set()
    for part in answer.replace(",", " ").split():
        first, dash, last = part.partition("-")
        ends = (first, last) if dash else (first, first)
        if not all(end.isascii() and end.isdigit() for end in ends):
            return None
        low, high = (int(end) for end in ends)
        if not 1 <= low <= high <= len(options):
            return None
        chosen.update(range(low, high + 1))
    return sorted(chosen) or None


def choose(ctx: CommandContext, question: str, options: Sequence[str]) -> int | None:
    """Ask the user to choose from a 1-based numbered list of options."""
    if not ctx.is_interactive or not options:
        return None
    say(ctx, question)
    for i, opt in enumerate(options, 1):
        say(ctx, f"  {i}. {opt}")
    ans = ctx.read_line("Choose an option: ").strip()
    try:
        choice = int(ans)
        if 1 <= choice <= len(options):
            return choice
    except ValueError:
        pass
    return None
