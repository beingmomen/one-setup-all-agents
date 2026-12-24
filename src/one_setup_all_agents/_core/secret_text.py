"""Find secrets in a whole text, such as an instructions file. Pure.

A text is prose, so the greedy rules of `mask` would refuse ordinary sentences. Two tiers instead: a
*certain* hit looks like a real secret and keeps the text out of the shared config; a line that
`mask` changes and that is not certain is only a warning for the person. Both are heuristics.
"""

from __future__ import annotations

import math
import re
from bisect import bisect_right
from collections import Counter
from collections.abc import Iterator, Sequence
from dataclasses import dataclass

from . import _masklex as lex
from .mask import _FALLBACK_START, _TOKEN_SHAPES, MASK, mask_name, mask_text
from .named import JUDGED, mask_named

TOKEN = "token"
PRIVATE_KEY = "private key"
URL_PASSWORD = "url password"
ASSIGNMENT = "assignment"
MAYBE = "maybe"

#: Shapes that only the scan of a text knows: a webhook address of Slack, a live key of Stripe and a
#: token of npm.
_TEXT_SHAPES = (
    r"https://hooks\.slack\.com/services/T[A-Z0-9]+/B[A-Z0-9]+/[A-Za-z0-9]+"
    r"|(?:sk|rk)_live_[A-Za-z0-9]{16,}"
    r"|npm_[A-Za-z0-9]{36}(?![A-Za-z0-9])"
)
#: A token shape that starts inside a word, such as the `sk-` of `task-manager-...`, proves nothing.
_TOKENS = re.compile(rf"(?<![^\W_])(?:{_TOKEN_SHAPES.pattern}|{_TEXT_SHAPES})")
#: A long opaque word, masked on screen inside a line too.
_WORD = re.compile(r"[\w+=.-]{32,}")
#: Too short and plain to warn about: `max_tokens: 4096`, `Key: value`. Such a value is shown.
_SMALL = r"(?:\d{1,6}|[a-z]{1,8})"
_SMALL_NAMED = re.compile(rf"[`*]*{_SMALL}[`*.)\]}}]*")
#: The same behind `=`, where `mask` would hide it.
_SMALL_ASSIGNED = re.compile(
    rf"""(?<![\w.-])(?P<name>[\w.-]++)(?P<before>["']?[ \t]*=[ \t]*["']?){_SMALL}"""
    r"""(?=["']?(?:[\s,;]|$))"""
)
#: What follows the name of a password is warned about, however short it is. These words make one
#: wherever they stand in a name,
_PASSWORD_WORDS = re.compile(r"password|passwd|passphrase|passcode|pwd")
#: these only as a part of it (`db_pass_prod`, `pinCode`), and `pass` and `secret` also at its end.
_PASSWORD_PARTS = ("pass", "pin", "secret")
_NAME_PARTS = re.compile(r"[^A-Za-z0-9]+|(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])")
#: The marks of Markdown around a name or a value.
_MARKUP = str.maketrans("`*", "  ")
_ONE_WORD = re.compile(r"[\w.-]+")
#: What stands for such a value while `mask` reads the line: a reference, which it leaves alone.
_KEPT = re.compile(r"\$_kept(\d+)_")
_KEY_START = re.compile(r"-----BEGIN (?:[A-Z0-9]+ )*PRIVATE KEY(?: BLOCK)?-----")
_KEY_END = re.compile(r"-----END (?:[A-Z0-9]+ )*PRIVATE KEY(?: BLOCK)?-----")
# no scheme in front of `://` in the pattern: a long word would be scanned once for each letter
_USERINFO = re.compile(r"://[^\s/:@]+:(?P<value>[^\s/@]+)@")
_SCHEME = re.compile(r"(?i)\b(?:bearer|basic|token)\s+(?P<value>[A-Za-z0-9._~+/=-]{12,})")

#: A name that says its value is a secret, with anything around the word (`DB_PASSWORD_PROD`).
_SECRET_NAME = re.compile(
    r"(?i)token|secret|passw(?:or)?d|passphrase|pwd|api[_.-]?key|access[_.-]?key"
    r"|private[_.-]?key|auth[_.-]?key|credential|signature"
)
#: A value is a run of these that ends at one of the next. Code such as `Math.floor(` is no value:
#: `(` is none of them.
_RUN = re.compile(r"[A-Za-z0-9_+/=.~:-]+")
_RUN_END = re.compile(r"""(?![^\s"'`,;)}\]*])""")
# The name and what is between it and its value are matched apart, so that each word of a line is
# looked at once, and only the value of a secret name is read.
_ASSIGNED = (
    re.compile(r"""(?<![\w.-])(?P<name>[\w.-]++)(?=["']?\s*[=:])"""),
    re.compile(r"""["']?\s*(?:=>|=|:)\s*(?:\*{1,2}|["'`])?"""),
)
_FLAGGED = (
    re.compile(r"(?<![\w-])--?(?P<name>[\w.-]++)"),
    re.compile(r"""(?:=|\s+)["'`]?"""),
)

_PLACEHOLDER = re.compile(
    r"(?i)your|example|sample|dummy|placeholder|changeme|change_me|redacted|replace|insert|here"
    r"|test|fake|xxx|\.\.\.|\*\*\*|<|>|\{|\}|\$|%|\[|\]"
)
#: The marks between the parts of a path, an address or the name of a model.
_MARKS = re.compile(r"[/:.~_+=-]")


@dataclass(frozen=True)
class Hit:
    line: int  # 1-based
    kind: str
    certain: bool


def scan_text(text: str) -> list[Hit]:
    """The lines of `text` that look like they hold a secret, which are all that `masked_lines`
    changes, and more if a certain hit is not hidden. A line is there once, with the first kind of
    certain hit in it."""
    hits, lines = [], text.split("\n")
    for number, (line, shown) in enumerate(zip(lines, masked_lines(lines), strict=True), 1):
        found = next(_certain(line), None)
        if found is not None:
            hits.append(Hit(number, found[0], True))
        elif shown != line:
            hits.append(Hit(number, MAYBE, False))
    return hits


def masked_lines(lines: Sequence[str]) -> list[str]:
    """`lines` as they are shown, one out for each one in. Hidden are what the scan refuses, what
    `mask` finds, a long opaque word, and a value whose name says secret."""
    return [_masked(line) for line in hide(lines)]


def _masked(line: str) -> str:
    """One line of `masked_lines`, after what the scan refuses is hidden."""
    small: list[str] = []

    def keep(match: re.Match) -> str:
        if _is_password_name(match["name"]):
            return match[0]
        small.append(match[0][match.end("before") - match.start() :])
        return f"{match['name']}{match['before']}$_kept{len(small) - 1}_"

    if not _KEPT.search(line):  # else the text could not be put together again
        line = _SMALL_ASSIGNED.sub(keep, line)
    line = _WORD.sub(_masked_word, mask_text(line))
    line = mask_named(line, _SMALL_NAMED, _is_password_name, _view(line))
    if not small:
        return line
    return _KEPT.sub(lambda found: small[int(found[1])], line)


def _is_password_name(name: str) -> bool:
    plain = re.sub(r"[^a-z0-9]", "", name.casefold())
    if _PASSWORD_WORDS.search(plain):
        return True
    if any(part.casefold().rstrip("0123456789") in _PASSWORD_PARTS for part in _NAME_PARTS.split(name)):
        return True
    return plain.endswith(("pass", "secret")) and not plain.endswith(("bypass", "compass"))


def _view(line: str) -> str:
    """`line` as it reads without the marks of Markdown, of the same length. In a row of a table, a
    cell that is the name of a secret names the cell behind it, if that is one word."""
    view = line.translate(_MARKUP)
    if not view.lstrip().startswith("|"):
        return view
    cells = view.split("|")
    marks = ["|"] * (len(cells) - 1)
    for index in range(1, len(cells) - 1):
        name, value = cells[index].strip(), cells[index + 1].split()
        is_name = _ONE_WORD.fullmatch(name) and (
            _SECRET_NAME.search(name) or _is_password_name(name)
        )
        if is_name and len(value) == 1:
            marks[index] = ":"
    return "".join(cell + mark for cell, mark in zip(cells, [*marks, ""], strict=True))


def _masked_word(word: re.Match) -> str:
    # a link or a file name is made of short parts; a generated value has a long one
    is_long = any(len(part) >= 16 for part in re.split(r"[-_./]", word[0]))
    return mask_name(word[0]) if is_long else word[0]


def looks_random(value: str) -> bool:
    """A literal that looks like a generated secret: one part of it, between the marks of a path or
    a name, is long, mixed and random, and nothing in it is a placeholder."""
    is_random = any(
        len(part) >= 16
        and re.search(r"\d", part)
        and re.search(r"[A-Za-z]", part)
        and _entropy(part) >= 3.5
        for part in _MARKS.split(value)
    )
    return is_random and not _PLACEHOLDER.search(value)


def _entropy(value: str) -> float:
    """Shannon entropy in bits per character."""
    total = len(value)
    return -sum(n / total * math.log2(n / total) for n in Counter(value).values())


def _is_token(value: str) -> bool:
    """A value of a known token shape that is more than an example of the shape."""
    return bool(
        re.search(r"\d", value) and not _PLACEHOLDER.search(value) and _entropy(value) >= 3.0
    )


def _certain(line: str) -> Iterator[tuple[str, int, int]]:
    """`(kind, start, end)` of what is a secret in one line."""
    for match in _TOKENS.finditer(line):
        if _is_token(match[0]):
            yield TOKEN, match.start(), match.end()
    for match in _KEY_START.finditer(line):
        yield PRIVATE_KEY, match.end(), len(line)
    for kind, start, end in _values(line):
        # judged by its start, hidden up to its end: a line full of names costs one pass
        if looks_random(line[start : min(end, start + JUDGED)]):
            yield kind, start, end


def _values(line: str) -> Iterator[tuple[str, int, int]]:
    """`(kind, start, end)` of each value that would be a secret if it looked like one."""
    for pattern, kind in ((_USERINFO, URL_PASSWORD), (_SCHEME, ASSIGNMENT)):
        for match in pattern.finditer(line):
            yield kind, *match.span("value")
    yield from _named_values(line)
    view = _view(line)
    if view != line:  # `**token**: x`, `| token | x |`
        yield from _named_values(view)


def _named_values(line: str) -> Iterator[tuple[str, int, int]]:
    """Those of `_values` that stand behind the name of a secret."""
    runs = [run.span() for run in _RUN.finditer(line) if _RUN_END.match(line, run.end())]
    for names, separator in (_ASSIGNED, _FLAGGED):
        for name in names.finditer(line):
            if not _SECRET_NAME.search(name["name"]):
                continue
            gap = separator.match(line, name.end())
            if gap is not None:
                start = gap.end()
                index = bisect_right(runs, (start, len(line))) - 1
                if index >= 0 and start < runs[index][1]:
                    yield ASSIGNMENT, start, runs[index][1]


def hide(lines: Sequence[str]) -> list[str]:
    """`lines` without what this module calls a secret, the lines of a private key and the fallbacks
    that run over several lines. One line out for each line in, so that two texts can be compared."""
    if not lines:
        return []
    out, in_key = [], False
    for line in _hide_fallbacks("\n".join(lines)).split("\n"):
        if in_key:
            end = _KEY_END.search(line)
            if end is None:
                out.append(MASK)
                continue
            line, in_key = MASK + line[end.start() :], False
        start = _KEY_START.search(line)
        in_key = start is not None and _KEY_END.search(line, start.end()) is None
        out.append(_blank(line, [(a, b) for _kind, a, b in _certain(line) if a < b]))
    return out


def _blank(line: str, spans: list[tuple[int, int]]) -> str:
    pieces, done = [], 0
    for start, end in sorted(spans):
        if start >= done:
            pieces += [line[done:start], MASK]
        done = max(done, end)
    return "".join(pieces) + line[done:]


def _hide_fallbacks(text: str) -> str:
    """`mask.mask_fallbacks` that keeps the number of lines."""
    pieces, pos = [], 0
    while (match := _FALLBACK_START.search(text, pos)) is not None:
        end = lex.fallback_end(text, match.end())
        below = text.count("\n", match.end(), end)
        pieces.append(text[pos : match.end()] + MASK + "}" + ("\n" + MASK) * below)
        pos = end
    return "".join(pieces) + text[pos:]
