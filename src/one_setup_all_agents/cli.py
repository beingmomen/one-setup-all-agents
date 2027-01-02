"""Command-line entry point: `all-agents init|sync|status|resolve|undo`.

The five public commands (`init`, `sync`, `status`, `resolve`, `undo`) are implemented.

Exit codes (ADR 0018 §3):

- General (argparse):
  - 2: Usage error (unrecognized command or invalid arguments parsed by argparse).
- all-agents init:
  - 0: Success, dry-run completion, or no supported tools found.
  - 1: Refusal or error (already initialised, unknown tool, declined confirmation,
       engine locked, unfinished operation, or plan/apply failure).
- all-agents sync:
  - 0: Success, no-op (already in sync), dry-run without conflicts, or user-declined confirmation.
  - 1: Refusal, error, lock contention, unfinished operation, invalid flag, or failed apply.
  - 3: Unresolved conflicts remain in the plan (both during dry-run and after apply).
- all-agents status:
  - 0: Nothing to do (items that exist only in a tool and block nothing included), or a
       drift/recovery warning in quiet mode.
  - 1: Error (uninitialised, unknown tool, corrupted source config / syntax error, or
       unreadable ledger / state error).
  - 2: Changes `sync` would make, conflicts, unreadable tool configuration, or unfinished
       operations (ADR 0024).
- all-agents resolve:
  - 0: Applied, nothing to do, cancelled, or only shown (`--preview`, or no terminal).
  - 1: Error (uninitialised, shared config or state that cannot be read, engine locked, or a
       failed apply that was put back).
  - 2: Usage error, an unknown tool or item included.
  - 3: Blocked: nothing can be chosen for an item named with `--item`, or the confirmed changes
       meet in one place.
  - 4: Something changed after it was shown; nothing is left half done.
  - 5: Unfinished operation; the message names the `undo --recover` command.
- all-agents undo:
  - 0: Successful recovery, successful revert, or nothing to undo.
  - 1: Refusal, error, unforced drift detected, or inverse command was skipped
       during `undo --force`.

Behavior of each command (v0.1, global scope only):

    init    Detect installed tools, import what is already configured (instructions,
            MCP servers, skills), take a full safety snapshot first, and create the
            source config. Writes nothing without confirmation.
    sync    Plan, show, and (after confirmation) apply the source config to every
            detected tool. Shows a dry run by default.
    status  Show, per tool, kind and item, whether the tool matches the source config.
            Writes nothing.
    resolve Settle, item by item, where one tool and the shared config differ. Writes
            nothing without a choice and a confirmation in a terminal.
    undo    Recover unfinished work or reverse the last completed operation.
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Callable, Sequence
from typing import TYPE_CHECKING

from . import __version__

if TYPE_CHECKING:
    from .context import CommandContext

PROG = "all-agents"


def _cmd_init(args: argparse.Namespace, ctx: CommandContext) -> int:
    from .commands import init

    return init.run(args, ctx)


def _cmd_sync(args: argparse.Namespace, ctx: CommandContext) -> int:
    from .commands import sync

    return sync.run(args, ctx)


def _cmd_status(args: argparse.Namespace, ctx: CommandContext) -> int:
    from .commands import status

    if args.quiet and (args.json or args.details):
        args.usage_error("--quiet cannot be combined with --json or --details")
    return status.run(args, ctx)


def _cmd_resolve(args: argparse.Namespace, ctx: CommandContext) -> int:
    from .commands import resolve

    if args.defer and not args.item:
        args.usage_error("--defer needs at least one --item")
    if args.json and not args.preview:
        args.usage_error("--json needs --preview")
    return resolve.run(args, ctx)


def _cmd_undo(args: argparse.Namespace, ctx: CommandContext) -> int:
    from .commands import undo

    return undo.run(args, ctx)


def _hidden_run(argv: list[str]) -> int:
    """`all-agents _run ... -- <command>`: the runner that generated MCP entries call."""
    from ._core import runner

    return runner.main(argv)


def default_context(args: argparse.Namespace | None = None) -> CommandContext:
    # The normal command context imports discovery and the adapter registry.
    # Keep them out of the session child until its deadline is armed.
    from . import context

    return context.default_context(args)


def _session_start(argv: list[str]) -> int:
    from .drift.session import main

    return main(argv)


# Internal subcommands: not listed in --help and not part of the public commands.
HIDDEN: dict[str, Callable[[list[str]], int]] = {
    "_run": _hidden_run,
    "_session-start": _session_start,
}


def _tool_names() -> str:
    """The labels of the registered tools, for the help text ("A, B and C").

    Read from the registry, so a new adapter shows up here with no edit to this file. Imported
    on use, so the hidden `_run` command does not load every adapter.
    """
    from .adapters import ADAPTERS

    labels = [cls.label for cls in ADAPTERS]
    return labels[0] if len(labels) < 2 else f"{', '.join(labels[:-1])} and {labels[-1]}"


def _directory(text: str) -> str:
    if not text.strip():  # an empty shell variable must not select the default without a word
        raise argparse.ArgumentTypeError("the directory is empty")
    return text


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog=PROG,
        description=(
            "One setup for all your AI coding agents: a shared agent config for "
            f"{_tool_names()}. Write your config once, "
            "every agent gets the same setup, with journaled recovery and undo."
        ),
        epilog="Status: pre-alpha.",
    )
    parser.add_argument("--version", action="version", version=f"{PROG} {__version__}")
    parser.add_argument(
        "--config-dir",
        metavar="DIR",
        help="use DIR as the source config directory instead of the default",
    )
    parser.add_argument(
        "--state-dir",
        metavar="DIR",
        type=_directory,
        help="use DIR for the journal and the backups instead of the default (it beats "
        "ALL_AGENTS_STATE_DIR); pass the same DIR to `undo`",
    )

    sub = parser.add_subparsers(dest="command", metavar="<command>")

    init = sub.add_parser(
        "init",
        help="detect your tools and create the shared config from what you already have",
        description="Detect installed tools and create the shared config from what exists.",
    )
    init.add_argument("--yes", action="store_true", help="do not ask for confirmation")
    init.add_argument(
        "--dry-run", action="store_true", help="show what would happen, write nothing"
    )
    adv_init = init.add_argument_group("advanced options")
    adv_init.add_argument(
        "--from", dest="from_tool", metavar="TOOL", help="import from this tool first"
    )
    init.set_defaults(func=_cmd_init)

    sync = sub.add_parser(
        "sync",
        help="apply the shared config to every tool (shows a dry run first)",
        description="Plan, show, and apply the shared config to every detected tool.",
    )
    sync.add_argument("--yes", action="store_true", help="apply without asking for confirmation")
    sync.add_argument(
        "--dry-run", action="store_true", help="show what would be done without writing anything"
    )
    adv_sync = sync.add_argument_group("advanced options")
    adv_sync.add_argument(
        "--tool", action="append", metavar="TOOL", help="limit to this tool (repeatable)"
    )
    adv_sync.add_argument(
        "--only",
        action="append",
        choices=["instructions", "mcp", "skills", "hooks"],
        help="limit to this kind of config (repeatable)",
    )
    sync.set_defaults(func=_cmd_sync)

    status = sub.add_parser(
        "status",
        help="show whether each tool matches the shared config",
        description="Show, per tool and per kind, whether the tool matches the shared config.",
    )
    adv_status = status.add_argument_group("advanced options")
    adv_status.add_argument("--json", action="store_true", help="machine-readable output")
    adv_status.add_argument("--versions", action="store_true", help="probe tool versions (slower)")
    adv_status.add_argument(
        "--quiet",
        action="store_true",
        help="print one warning line at most, and do not fail on drift",
    )
    adv_status.add_argument(
        "--tool", action="append", metavar="TOOL", help="show only this tool (repeatable)"
    )
    adv_status.add_argument(
        "--details", action="store_true", help="show each item with its paths and masked diff"
    )
    status.set_defaults(func=_cmd_status, usage_error=status.error)

    resolve = sub.add_parser(
        "resolve",
        help="choose, item by item, what to do where one tool differs from the shared config",
        description="Show where one tool differs from the shared config and settle it item by "
        "item. In a terminal you choose, see exactly what would be written, and confirm. "
        "Supports instructions, MCP servers and skills.",
    )
    resolve.add_argument("--tool", required=True, metavar="TOOL", help="the tool to settle")
    resolve.add_argument(
        "--item",
        action="append",
        metavar="ID|NAME",
        help="only this item, by its id or its exact name (repeatable)",
    )
    resolve.add_argument(
        "--preview", action="store_true", help="only show what was found, write nothing"
    )
    resolve.add_argument(
        "--defer", action="store_true",
        help="silence notices for selected items until either side changes (undoable)",
    )
    adv_resolve = resolve.add_argument_group("advanced options")
    adv_resolve.add_argument(
        "--json", action="store_true", help="machine-readable output; needs --preview"
    )
    resolve.set_defaults(func=_cmd_resolve, usage_error=resolve.error)

    undo = sub.add_parser(
        "undo",
        help="recover unfinished work or undo the last completed operation",
        description="Recover unfinished work or reverse the last completed operation.",
    )
    adv_undo = undo.add_argument_group("advanced options")
    undo_mode = adv_undo.add_mutually_exclusive_group()
    undo_mode.add_argument("--list", action="store_true", help="list operations that can be undone")
    undo_mode.add_argument(
        "--recover", metavar="OP_ID", help="recover only this unfinished operation",
    )
    adv_undo.add_argument(
        "--force",
        action="store_true",
        help="override ordinary drift or acknowledge manual recovery of CLI steps",
    )
    undo.set_defaults(func=_cmd_undo)

    return parser


def main(argv: Sequence[str] | None = None, *, context: CommandContext | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv and argv[0] in HIDDEN:
        return HIDDEN[argv[0]](argv[1:])
    parser = build_parser()
    args = parser.parse_args(argv)
    func: Callable[[argparse.Namespace, CommandContext], int] | None = getattr(args, "func", None)
    if func is None:
        parser.print_help()
        return 0
    ctx = context or default_context(args)
    return func(args, ctx)


if __name__ == "__main__":
    sys.exit(main())
