"""Show how a stored entry changes, with every value named (docs/decisions/0026). Pure.

A person confirms what the screen says, so a step may not add, change or delete anything that is not
on it. That is why the diff is made of the whole stored entry and not of the fields all-agents
knows. A value that may be private is masked, and still two different values never look the same.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Collection, Iterable
from difflib import unified_diff

from .._core.mask import MASK, is_env_ref, mask_json, mask_name
from .._core.named import ENV_MAPS, Apart, flag_values, hides, mask_named
from ..model import McpServer

#: Values of a `type` field. They name a transport and hold nothing private.
_TRANSPORTS = ("stdio", "http", "sse", "ws", "streamable-http", "local", "remote")


def known_values(servers: Iterable[McpServer | None]) -> frozenset[str]:
    """The texts of `servers`. What the neutral model holds is no secret, except where
    `mask_json` says so."""
    found: set[str] = set()
    for server in servers:
        if server is None:
            continue
        found.update(text for text in (server.url, server.command, server.cwd) if text)
        found.add(f"{server.command}.cmd")  # how some tools store a launcher on Windows
        found.update(server.args)
        found.update(server.env_vars)
        found.update(value for _name, value in server.env)
        found.update(header.env_var for header in server.headers)
    return frozenset(found)


def entry_diff(
    before: bytes | None,
    after: bytes | None,
    sides: tuple[str, str],
    clean: Callable[[str], str],
    known: Collection[str] | None = None,
) -> list[str]:
    """The whole entry as JSON lines, with what goes away and what comes. `None`: no entry.

    `clean` shortens the home folder. A text that is not in `known` is masked (`None`: only what
    looks like a secret). Empty when both sides are the same.
    """
    painter = _Painter(clean, known)
    old, new = (
        [] if entry is None else painter.lines(json.loads(entry)) for entry in (before, after)
    )
    context = len(old) + len(new)  # all of it: a line without its parents names nothing
    return list(unified_diff(old, new, *sides, lineterm="", n=context))


class _Painter:
    """Masks the values of both sides of one diff."""

    def __init__(self, clean: Callable[[str], str], known: Collection[str] | None) -> None:
        self._clean, self._known = clean, known
        self._apart = Apart()

    def lines(self, entry: object) -> list[str]:
        shown = self._paint(entry, mask_json(entry), ())
        return json.dumps(shown, indent=2, ensure_ascii=False).splitlines()

    def _paint(self, value: object, masked: object, path: tuple[str, ...]) -> object:
        """`masked` is what `mask_json` made of `value`; below something it hid, all is hidden."""
        hidden = masked == MASK
        if isinstance(value, dict):
            inside = {}
            for key, item in value.items():
                field = MASK if hidden else mask_json(item, key, parent=path[-1] if path else None)
                inside[self._tell_apart(key, mask_name(key))] = self._paint(
                    item, field, (*path, key)
                )
            return inside
        if isinstance(value, list):
            items = [MASK] * len(value) if hidden else masked
            flagged = {index for index, _flag in flag_values(value)}
            return [
                self._paint(v, MASK if index in flagged else m, path)
                for index, (v, m) in enumerate(zip(value, items, strict=True))
            ]
        if value is None or isinstance(value, bool):
            return value
        by_name = path[-2:-1] and path[-2] in ENV_MAPS and hides(path[-1], value)
        if by_name or not self._is_public(value, path):
            masked = MASK
        elif isinstance(masked, str):
            masked = mask_named(masked)
        return self._tell_apart(value, masked)

    def _is_public(self, value: object, path: tuple[str, ...]) -> bool:
        if self._known is None:
            return True
        if not isinstance(value, str):  # a number, such as a timeout; in `env` it can be a secret
            return not any("env" in key.lower() or "header" in key.lower() for key in path)
        if path[-1:] == ("type",) and value in _TRANSPORTS:
            return True
        return not value or value in self._known or _is_reference(value)

    def _tell_apart(self, raw: object, shown: object) -> object:
        """`shown`, with a number when another value already looks like that."""
        text = self._clean(shown) if isinstance(shown, str) else shown
        if text == raw and not isinstance(text, str):
            return text
        return self._apart(raw, text)


def _is_reference(value: str) -> bool:
    """Is it only the name of a variable, or a scheme such as `Bearer` and that?"""
    scheme, _space, name = value.rpartition(" ")
    return is_env_ref(name) and " " not in scheme
