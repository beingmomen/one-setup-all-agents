"""Values that are secret by the name in front of them: `DB_PASS=x`, `"pat": "x"`, `--pat x`.

The one place that finds them. It is a weak sign, so it only keeps a value from being copied
(`drift/taken.py`) and from being shown. It refuses nothing that a person wrote, and it changes
nothing that is written.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterator, Sequence
from urllib.parse import unquote

from .mask import MASK, is_env_ref, name_says_secret

#: The keys under which a stored or shared entry holds variables by their names.
ENV_MAPS = ("env", "environment")
#: Words that say how to sign in, or nothing at all.
_PLAIN = ("true", "false", "none", "basic", "bearer", "oauth", "oauth2")
#: The value that follows, not taken into the match: a value such as `https:...` holds more pairs.
_VALUE = r"""(?=(?:"(?P<double>[^"\r\n]*)"|'(?P<single>[^'\r\n]*)'|["']?(?P<bare>[^\s"'&;,#]+)))"""
#: `name=value`, `name = "value"`, and `name: value` or `"name": "value"`, but not a path such as
#: `/key:/x`. A name in a URL can have percent escapes.
_PAIR = re.compile(
    r"""(?:(?<![\w.%-])(?P<a>[\w.%-]+)["']?[ \t]*=(?!=)[ \t]*"""
    r"""|(?<![\w./\\%-])(?P<b>[\w.%-]+)["']?\s*:\s*)""" + _VALUE
)
_FLAG = re.compile(r"-[A-Za-z]|--?[A-Za-z][\w.-]+")
_NEGATED = re.compile(r"--?no-")
#: What follows the colon in `host:8080`.
_PORT = re.compile(r"[0-9]{1,5}[)\]}]*(?:/.*)?")
#: A flag and its value inside one text, such as a command line or a comment.
_IN_TEXT = re.compile(
    rf"(?<![\w.-])(?P<flag>{_FLAG.pattern})" + r"""(?:["'][ \t]*,[ \t]*|[ \t]+)""" + _VALUE
)


def hides(name: str, value: object) -> bool:
    """Whether `value`, under this name, is one to keep back: the name says secret, and the value
    is neither a reference to a variable nor a word that holds nothing."""
    text = str(value)
    if not text or is_env_ref(text) or text.rstrip(")]}").casefold() in _PLAIN:
        return False
    return name_says_secret(name)


def named_spans(text: str) -> Iterator[tuple[str, int, int]]:
    """`(name, start, end)` of each value in `text` that its name makes one to keep back."""
    for match in _PAIR.finditer(text):
        name, group = match["a"] or match["b"], _group(match)
        if not name_says_secret(name):
            name = unquote(name)
        # `host:8080`, written as one word, is a port whatever the host is called
        is_port = (
            match["b"]
            and text[match.end("b") : match.start(group)] == ":"
            and _PORT.fullmatch(match[group])
        )
        if not is_port and hides(name, match[group]):
            yield name, *match.span(group)
    for match in _IN_TEXT.finditer(text):
        group = _group(match)
        if _is_flag_value(match["flag"], match[group]):
            yield match["flag"], *match.span(group)


def flag_values(words: Sequence[object]) -> Iterator[tuple[int, str]]:
    """`(index, flag)` of each word that is the value of a flag whose name says secret."""
    for index, (flag, value) in enumerate(zip(words, words[1:], strict=False), 1):
        if isinstance(flag, str) and isinstance(value, str) and _is_flag_value(flag, value):
            yield index, flag


def _group(match: re.Match) -> str:
    return next(name for name in ("double", "single", "bare") if match[name] is not None)


def _is_flag_value(flag: str, value: str) -> bool:
    if not _FLAG.fullmatch(flag) or _NEGATED.match(flag) or _FLAG.fullmatch(value):
        return False
    return hides(flag, value)


# -- hiding --------------------------------------------------------------------------------------


class Apart:
    """Keeps two hidden values that look the same apart: the second one gets ` (2)`."""

    def __init__(self) -> None:
        self._seen: dict[str, dict[str, int]] = {}

    def __call__(self, raw: object, shown: object) -> object:
        same = self._seen.setdefault(str(shown), {})
        number = same.setdefault(json.dumps(raw), len(same) + 1)
        return shown if number == 1 else f"{shown} ({number})"


def mask_named(text: str) -> str:
    """`text` with each value that its name makes one to keep back hidden."""
    pieces, pos = [], 0
    for _name, start, end in sorted(named_spans(text), key=lambda span: span[1]):
        if start >= pos:
            pieces += [text[pos:start], MASK]
        pos = max(pos, end)
    return "".join(pieces) + text[pos:]


def mask_deep(value: object, apart: Apart, name: str = "", parent: str = "") -> object:
    """A parsed JSON value with those values hidden: variables by their names, the values of flags
    in a list, and what a text holds."""
    if isinstance(value, dict):
        return {key: mask_deep(item, apart, key, name) for key, item in value.items()}
    if isinstance(value, list):
        flagged = {index for index, _flag in flag_values(value)}
        return [
            apart(item, MASK) if index in flagged else mask_deep(item, apart, name, parent)
            for index, item in enumerate(value)
        ]
    if value is None or isinstance(value, bool) or value == MASK:
        return value
    if parent in ENV_MAPS and hides(name, value):
        return apart(value, MASK)
    if not isinstance(value, str):
        return value
    shown = mask_named(value)
    return value if shown == value else apart(value, shown)


def mask_command(argv: Sequence[str], apart: Apart) -> list[str]:
    """A command line, masked by the form of its values already, with the named ones hidden too. An
    argument that is a JSON document is looked into."""
    flagged = {index for index, _flag in flag_values(argv)}
    shown = []
    for index, arg in enumerate(argv):
        if index in flagged and arg != MASK:
            shown.append(apart(arg, MASK))
            continue
        document = _document(arg)
        if document is None:
            shown.append(mask_deep(arg, apart))
        else:
            hidden = mask_deep(document, apart)
            shown.append(arg if hidden == document else json.dumps(hidden, sort_keys=True))
    return shown


def _document(text: str) -> object:
    """`text` as parsed JSON when it is an object or a list, else None."""
    if not text.startswith(("{", "[")):
        return None
    try:
        return json.loads(text)
    except (ValueError, RecursionError):
        return None
