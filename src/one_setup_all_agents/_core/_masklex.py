"""Scan value boundaries in mixed shell-style text without interpreting the command."""

from collections.abc import Callable

QUOTES = "\"'`"
LINE_BREAK = "\r\n"
VALUE_END = ",;&)}]"
_HEADER_JOINERS = ",&;"
HEADER_SPACING = " \t"
_BRACKET_ENDS = {"[": "]", "{": "}"}


def _ends_value(text: str, pos: int, whitespace: Callable[[str], bool] = str.isspace) -> bool:
    return pos == len(text) or whitespace(text[pos]) or text[pos] in VALUE_END


def _header_whitespace(char: str) -> bool:
    return char in (HEADER_SPACING + LINE_BREAK)


class QuoteCursor:
    """Track the nearest open quote while moving forward through mixed text."""

    def __init__(self, text: str):
        self.text = text
        self.pos = 0
        self.open_quotes: dict[str, None] = {}

    def before(self, target: int) -> str | None:
        while self.pos < target:
            char = self.text[self.pos]
            self.pos += 1
            if char in LINE_BREAK:
                self.open_quotes.clear()
            elif char == "\\" and self.pos < len(self.text):
                if self.text[self.pos] not in LINE_BREAK:
                    self.pos += 1
            elif char in self.open_quotes:
                del self.open_quotes[char]
            elif char in QUOTES and not _in_word_apostrophe(self.text, self.pos - 1):
                self.open_quotes[char] = None
        return next(reversed(self.open_quotes), None)


def _in_word_apostrophe(text: str, pos: int) -> bool:
    """A contraction can precede a shell assignment in the same diagnostic."""
    return (
        text[pos] == "'"
        and 0 < pos < len(text) - 1
        and text[pos - 1].isalnum()
        and text[pos + 1].isalnum()
    )


def line_end(text: str, start: int) -> int:
    while start < len(text) and text[start] not in LINE_BREAK:
        start += 1
    return start


def closing_quote(
    text: str, start: int, *, at_boundary: bool = False, across_lines: bool = False,
) -> int:
    """Find the matching unescaped quote, optionally one that ends a whole value."""
    quote = text[start]
    pos = start + 1
    while pos < len(text) and (across_lines or text[pos] not in LINE_BREAK):
        char = text[pos]
        if char == quote and (not at_boundary or _ends_value(text, pos + 1)):
            return pos
        if char == "\\" and pos + 1 < len(text) and (across_lines or text[pos + 1] not in LINE_BREAK):
            pos += 1
        pos += 1
    return -1


def _header_suffix(text: str, close: int, *, in_argument: bool) -> tuple[int, str]:
    pos = close + 1
    while pos < len(text) and text[pos] in _HEADER_JOINERS:
        pos += 1
    if pos == len(text) or _header_whitespace(text[pos]):
        return close, ""
    if in_argument:
        # Whitespace inside an argv item does not delimit a new shell argument.
        return line_end(text, pos), ""
    end = bare_end(text, pos, "", whitespace=_header_whitespace)
    if end < len(text) and text[end] in QUOTES:
        end = line_end(text, end)
    return end, text[close] if end < len(text) and text[end] not in LINE_BREAK else ""


def header_end(text: str, start: int, quote: str, *, in_argument: bool) -> tuple[int, str]:
    """Scan a quoted header, treating punctuation glued to a payload as part of its value."""
    pos = start
    while pos < len(text) and text[pos] not in LINE_BREAK:
        char = text[pos]
        if char == quote:
            after = text[pos + 1 : pos + 2]
            if after and (after in _HEADER_JOINERS or after.isspace() and not _header_whitespace(after)):
                return _header_suffix(text, pos, in_argument=in_argument)
            if _ends_value(text, pos + 1, _header_whitespace):
                break
        if char == "\\" and pos + 1 < len(text) and text[pos + 1] not in LINE_BREAK:
            pos += 1
        pos += 1
    return pos, ""


def enclosed_end(text: str, start: int, quote: str, separators: str) -> tuple[int, str]:
    """Find the end of a value in an enclosing quote, including any glued suffix."""
    pos = start
    inner = None
    while pos < len(text) and text[pos] not in LINE_BREAK:
        char = text[pos]
        if char == "\\" and pos + 1 < len(text) and text[pos + 1] not in LINE_BREAK:
            pos += 2
            continue
        if char == quote:
            if _ends_value(text, pos + 1):
                break
            # The closing quote is part of the masked span. Put it back so rescanning
            # does not see an unterminated enclosing quote and swallow a later argument.
            return bare_end(text, pos + 1, separators), quote
        if char == inner:
            inner = None
        elif separators and inner is None:
            if char in separators:
                break
            if char in QUOTES:
                inner = char
        pos += 1
    return pos, ""


def bare_end(
    text: str, start: int, separators: str, *, whitespace: Callable[[str], bool] = str.isspace,
) -> int:
    """Scan a bare value, including escaped characters and adjacent quoted parts."""
    pos = start
    while pos < len(text):
        char = text[pos]
        if whitespace(char) or char in separators:
            break
        if char == "\\" and pos + 1 < len(text) and text[pos + 1] not in LINE_BREAK:
            pos += 2
            continue
        if char in QUOTES:
            end = closing_quote(text, pos)
            if end >= 0:
                pos = end + 1
                continue
            if not _ends_value(text, pos + 1, whitespace):
                return line_end(text, pos)
            break
        pos += 1
    return pos


def bracket_end(text: str, start: int) -> int | None:
    """End of a bracketed value, which can contain query separators itself."""
    closes = [_BRACKET_ENDS[text[start]]]
    pos = start + 1
    while pos < len(text) and text[pos] not in LINE_BREAK:
        char = text[pos]
        if char == "\\" and pos + 1 < len(text) and text[pos + 1] not in LINE_BREAK:
            pos += 2
            continue
        if char in QUOTES:
            end = closing_quote(text, pos)
            if end < 0:
                return None
            pos = end + 1
            continue
        if char in _BRACKET_ENDS:
            closes.append(_BRACKET_ENDS[char])
        elif char in "]}":
            if char != closes.pop():
                return None
            if not closes:
                return pos + 1
        pos += 1
    return None


def fallback_end(text: str, start: int) -> int:
    """Find the closing brace of a fallback, or consume through EOF when unclosed."""
    end = _scan_braces(text, start, cross_line_quotes=True)
    return end if end is not None else _scan_braces(text, start, cross_line_quotes=False)


def _scan_braces(text: str, pos: int, *, cross_line_quotes: bool) -> int | None:
    depth = 1
    while pos < len(text):
        char = text[pos]
        if char == "\\":
            pos += 2
            continue
        if char in "'\"":
            closing = closing_quote(text, pos, across_lines=cross_line_quotes)
            if closing >= 0:
                pos = closing + 1
                continue
        if char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                return pos + 1
        pos += 1
    return None if cross_line_quotes else len(text)
