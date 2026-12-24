"""What must not go from a tool into the shared config, although a person may write it there. Pure.

The loader of the shared config refuses only what is a secret by its form, because a person wrote
that file. `import` and `promote` copy a value that perhaps nobody looked at, so they also refuse a
literal whose name says that it is a secret, and a random value in a URL.
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass, field
from urllib.parse import unquote

from .._core.mask import has_random_parameter, has_secret_text, mask_name
from .._core.named import flag_values, hides, named_spans
from ..model import McpServer


@dataclass(frozen=True)
class Suspect:
    """A value that looks like a secret. `name` is the name that says so; None: its form does."""

    field: str  # "command", "args", "url", "cwd" or "env"
    name: str | None
    value: str = field(repr=False)

    @property
    def shown(self) -> str:
        return self.field if self.name is None else f"{self.field} '{mask_name(self.name)}'"


def suspects(new: McpServer, old: McpServer | None = None) -> list[Suspect]:
    """The values of `new` that must not be copied, without those that `old`, the shared server so
    far, holds too."""
    known = set() if old is None else set(_suspects(old))
    return [found for found in dict.fromkeys(_suspects(new)) if found not in known]


def _suspects(server: McpServer) -> Iterator[Suspect]:
    for where, text in _texts(server):
        if has_random_parameter(text) or has_secret_text(text):
            yield Suspect(where, None, text)
        for name, start, end in named_spans(text):
            yield Suspect(where, name, text[start:end])
    for name, value in server.env:
        if hides(name, value):
            yield Suspect("env", name, value)
    words = [word for text in (server.command or "", *server.args) for word in text.split()]
    for index, flag in flag_values(words):
        yield Suspect("args", flag, words[index])


def _texts(server: McpServer) -> Iterator[tuple[str, str]]:
    """Every value with its field, as it is and without its percent encoding."""
    values = [("command", server.command), ("url", server.url), ("cwd", server.cwd)]
    values += [("args", arg) for arg in server.args]
    values += [("env", value) for _name, value in server.env]
    for where, value in values:
        text = value or ""
        yield where, text
        while (plain := unquote(text)) != text:  # it gets shorter each time
            text = plain
            yield where, text
