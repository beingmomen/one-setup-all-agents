"""Turn drift records into JSON rows and text (docs/decisions/0024). Pure.

Everything here is display only. Names, paths and values are masked before a line is put together;
the output functions of `ui` mask every finished line again and shorten the home folder. The bytes
of `raw_member` and `owned_view` never come here: a diff is made of the neutral values.
"""

from __future__ import annotations

import difflib
import json
import re
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass

from .._core.mask import mask_fallbacks, mask_json, mask_name, mask_text, printable
from .._core.named import Apart, mask_deep
from .._core.secret_text import masked_lines
from ..model import McpServer
from .model import Action, Record, State, item_id

HIDDEN_DIFFERENCE = "(the difference is in a part that is not shown here)"
UNSHOWN_ENTRY = "(an entry that cannot be shown)"
LEDGER_ONLY = "(only the ownership record would change)"

_PATH_PART = re.compile(r"[^\\/]+")


@dataclass(frozen=True)
class Details:
    """The `details` of one row: masked, for people."""

    paths: tuple[str, ...]
    diff: tuple[str, ...]


# -- masked lines of one side --------------------------------------------------------------------


def shown_path(path: object) -> str:
    """A path with each part masked: a folder is often named after an item."""
    return _PATH_PART.sub(lambda part: mask_name(part[0]), str(path))


def text_lines(text: str, apart: Apart | None = None) -> list[str]:
    """The lines of an instructions text, masked. `apart` is shared by the two sides of a diff, so
    that two hidden values do not look equal."""
    # only a line feed ends a line, as for the scan: a value behind U+2028 or a form feed stays on
    # the line of its name, and so it is hidden with it
    body = mask_fallbacks(text).replace("\r\n", "\n").removesuffix("\n")
    apart, lines = apart or Apart(), body.split("\n") if body else []
    return [
        line if shown == line else str(apart(line, shown))
        for line, shown in zip(lines, masked_lines(lines), strict=True)
    ]


def server_lines(
    server: McpServer, clean: Callable[[str], str], apart: Apart | None = None
) -> list[str]:
    """An MCP server as JSON lines, with the field names of the shared config.

    `clean` shortens the home folder inside a value, before JSON escapes its separators.
    `apart` as in `text_lines`."""
    headers = {h.name: f"{h.scheme} ${{{h.env_var}}}" if h.scheme else f"${{{h.env_var}}}"
               for h in server.headers}
    fields = {
        "url": server.url,
        "command": server.command,
        "args": list(server.args),
        "cwd": server.cwd,
        "env": dict(server.env),
        "env_vars": sorted(server.env_vars),
        "headers": headers,
        "startup_timeout_sec": server.startup_timeout_sec,
        "enabled": None if server.enabled else False,
    }
    shown = mask_json({k: v for k, v in fields.items() if v not in (None, [], {})})
    shown = mask_deep(shown, apart or Apart())
    return json.dumps(_clean(shown, clean), indent=2, ensure_ascii=False).splitlines()


def _clean(value: object, clean: Callable[[str], str]) -> object:
    if isinstance(value, str):
        return clean(value)
    if isinstance(value, list):
        return [_clean(v, clean) for v in value]
    if isinstance(value, dict):
        return {k: _clean(v, clean) for k, v in value.items()}
    return value


def diff_lines(
    local: Sequence[str] | None,
    shared: Sequence[str] | None,
    sides: tuple[str, str] = ("this tool", "shared config"),
) -> list[str]:
    """What the tool has against what the shared config wants, or other `sides`. Masked lines;
    `None`: absent."""
    lines = list(difflib.unified_diff(local or [], shared or [], *sides, lineterm=""))
    return lines or [HIDDEN_DIFFERENCE]


# -- rows ----------------------------------------------------------------------------------------


def shown_name(record: Record) -> str | None:
    return None if record.ref is None else mask_name(mask_text(record.ref.key))


def to_json(record: Record, details: Details | None) -> dict:
    """One member of `changes`."""
    return {
        "id": None if record.ref is None else item_id(record.ref),
        "tool": record.tool,
        "kind": record.kind.value,
        "name": shown_name(record),
        "state": None if record.state is None else record.state.value,
        "owned": record.owned,
        "origin": record.origin,
        "sync_action": record.action.value,
        "recommendation": record.recommendation.value,
        "blockers": [mask_text(reason) for reason in record.blockers],
        "details": None
        if details is None
        else {"paths": list(details.paths), "diff": list(details.diff)},
    }


def _names(records: Iterable[Record]) -> str:
    names = sorted(shown_name(r) or "" for r in records)
    return ", ".join(printable(name) for name in names if name)


def summary_lines(records: Sequence[Record]) -> list[str]:
    """The rows of one tool and kind as a few lines: what `sync` would do, and what it would not.

    An unreadable item is only that: without its content the direction would be a guess."""
    readable = [r for r in records if r.state is not State.UNREADABLE]
    groups = [
        (f"sync would {action.value}", [r for r in readable if r.action is action])
        for action in (Action.ADD, Action.UPDATE, Action.REMOVE)
    ]
    quiet = [r for r in readable if r.action is Action.NONE and not r.blockers]
    groups += [
        ("blocked", [r for r in readable if r.blockers]),
        ("unreadable", [r for r in records if r.state is State.UNREADABLE]),
        ("only the ownership record would change", [r for r in quiet if r.is_ledger_only]),
        (
            "only in this tool",
            [r for r in quiet if r.state is State.LOCAL_ONLY and not r.is_ledger_only],
        ),
        (
            "differs, and sync would not change it",
            [r for r in quiet if r.state in (State.DIFFERENT, State.SHARED_ONLY)],
        ),
    ]
    # a kind-wide row has no name: the line of its kind already says it
    return [f"{title}: {_names(rows)}" for title, rows in groups if _names(rows)]


def detail_lines(record: Record, details: Details) -> list[str]:
    """One row in full."""
    name = shown_name(record)
    owner = {True: ", owned by all-agents", False: ", not owned by all-agents", None: ""}
    state = "no difference" if record.state is None else record.state.value.replace("_", " ")
    lines = [
        f"{'(whole kind)' if name is None else printable(name)}: {state}{owner[record.owned]}",
        f"  sync action: {record.action.value}; recommendation: {record.recommendation.value}; "
        f"origin: {record.origin}",
    ]
    lines += [f"  path: {printable(path)}" for path in details.paths]
    lines += [f"  blocked: {printable(mask_text(reason))}" for reason in record.blockers]
    lines += [f"  | {printable(line)}" for line in details.diff]
    return lines
