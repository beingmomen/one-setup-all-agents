"""The comments of a JSONC or TOML text, and which of them an edit loses."""

import re
from collections import Counter

from .toml_edit import BEGIN, END

# A string is matched first, so that what looks like a comment inside it is not taken for one.
_JSONC = re.compile(r'"(?:\\.|[^"\\])*"|(//[^\r\n]*|/\*.*?\*/)', re.DOTALL)
_TOML = re.compile(
    r'"""(?:\\.|[^\\])*?"{3,5}'
    r"|'''.*?'{3,5}"
    r'|"(?:\\.|[^"\\\r\n])*"'
    r"|'[^'\r\n]*'"
    r"|(#[^\r\n]*)",
    re.DOTALL,
)


def lost_comments(before: str, after: str, *, is_toml: bool = False) -> tuple[str, ...]:
    """The comments of `before` that `after` does not have, each as often as it is missing. The
    marks of the managed region do not count: nobody wrote them."""
    pattern = _TOML if is_toml else _JSONC

    def found(text: str) -> Counter[str]:
        comments = (match[1] for match in pattern.finditer(text) if match[1])
        return Counter(text for text in comments if text.strip() not in (BEGIN, END))

    return tuple((found(before) - found(after)).elements())
