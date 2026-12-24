"""Detect and mask credentials in structured configuration and free text.

A reference to an environment-variable name may be displayed. Its fallback, or a literal
credential supplied instead of the name, is sensitive.
"""

import json
import re
from dataclasses import dataclass
from typing import Generic, TypeVar

from . import _masklex as lex

MASK = "***"
_T = TypeVar("_T")


@dataclass(frozen=True)
class _Analysis(Generic[_T]):
    shown: _T
    sensitive: bool = False


_FALLBACK_START = re.compile(r"\$\{[A-Za-z_]\w*:?-|\{env:[A-Za-z_]\w*:")
_TOKEN_SHAPES = re.compile(
    r"(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{16,}"
    r"|github_pat_[A-Za-z0-9_]{16,}"
    r"|nfp_[A-Za-z0-9]{16,}"
    r"|glpat-[A-Za-z0-9_-]{16,}"
    r"|(?<![A-Za-z0-9])(?:AKIA|ASIA)[A-Z0-9]{16}(?![A-Za-z0-9])"
    r"|sk-[A-Za-z0-9_-]{16,}"
    r"|xox[abprs]-[A-Za-z0-9-]{10,}"
    r"|AIza[0-9A-Za-z_-]{20,}"
    r"|eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}"
)
_LONG_TOKEN = re.compile(r"^[A-Za-z0-9_+=.-]{32,}$")
_SIMPLE_NAME = re.compile(r"[\w.()+-]+")
_QUERY = re.compile(r"(?<=[?&#])([\w.-]+)=([\w+=.~%/-]{16,})")
_HEX = re.compile(r"[0-9A-Fa-f-]+")
_URL_USERINFO = re.compile(r"(://[^/\s:@]+):([^@/\s]+)@")
_ASSIGNMENT = re.compile(r"(?<![\w.-])(?P<name>[\w.-]+)=")
_BEARER = re.compile(r"(?i)\b(?:bearer|basic)\s+")
_HEADER = re.compile(
    r"(?i)\b(?:authorization|proxy-authorization|x-api-key|api-key|x-auth-token|x-auth-key"
    r"|auth-key|cookie)\s*:[ \t]*"
)
_SCHEME_REF = re.compile(r"\A([A-Za-z][\w.-]{0,30})[ \t]+(\S+)\Z")
_SECRET_ASSIGNMENT = re.compile(
    r"(?i)(token|secret|passw(?:or)?d|pwd|api[_.-]?key|credential|private[_.-]?key"
    r"|access[_.-]?key|authorization|auth[_.-]?key|signature|sig|cookie)"
)
_SECRET_FLAG = re.compile(
    r"(?i)--?[\w.-]*(token|secret|passw(?:or)?d|pwd|api[_.-]?key|credential"
    r"|private[_.-]?key|access[_.-]?key|auth[_.-]?key|cookie|authorization)[\w.-]*"
)
SECRET_NAME = re.compile(
    r"(?i)(token|secret|passw(or)?d|api[_.-]?key|credential|private[_.-]?key|access[_.-]?key"
    r"|auth[_.-]?key)"
)
_HEADER_KEY = re.compile(r"(?i)authorization|cookie")
_NAME_WORD = re.compile(r"[A-Z]+(?![a-z])|[A-Z]?[a-z]+")
_SECRET_WORD = re.compile(r"(?!bypass|compass)[a-z]*pass|passphrase|pat|auth|(?:app|ssh)?key")
_PWD_KEY = re.compile(r"(?i)pwd")

ENV_REF = re.compile(
    r"^(\$\{[A-Za-z_]\w*\}|\{env:[A-Za-z_]\w*\}|\{\{\$?[A-Za-z_]\w*\}\}|\$[A-Za-z_]\w*"
    r"|%[A-Za-z_][\w()]*%)\Z"
)
_REF_NAME = re.compile(
    r"(\$\{)([A-Za-z_]\w*)(?=\}|:?-)"
    r"|(\{env:)([A-Za-z_]\w*)(?=\}|:)"
    r"|(\{\{\$?)([A-Za-z_]\w*)(?=\})"
    r"|(\$)([A-Za-z_]\w*)"
    r"|(%)([A-Za-z_][\w()]*)(?=%)"
)
_BRACED_REF = re.compile(r"\{env:[A-Za-z_]\w*\}|\{\{\$?[A-Za-z_]\w*\}\}")

# The same scheme syntax as model.HEADER_SCHEME_PATTERN (model imports this module).
_SCHEME = re.compile(r"\A[A-Za-z][A-Za-z0-9._-]*\Z")
_FLAG = re.compile(r"(?:-[A-Za-z]|--[A-Za-z][A-Za-z0-9_.-]*)")
_ATTACHED_FLAG = re.compile(r"(-{1,2}[A-Za-z][\w.-]*)=")
_JSON_PREFIX = re.compile(r'\A(?:\[\s*)*(?:\{\s*["}]|\[\s*")')


def _opaque_token(value: str) -> bool:
    return bool(_LONG_TOKEN.fullmatch(value) and re.search(r"[A-Za-z]", value) and re.search(r"\d", value))


def _token_like(value: str) -> bool:
    return bool(_TOKEN_SHAPES.search(value) or _opaque_token(value))


def is_env_ref(value):
    """Whether the whole value names an environment variable."""
    return _plain_env_ref(value.strip())


def _plain_env_ref(value: str) -> bool:
    if not ENV_REF.fullmatch(value):
        return False
    reference = _REF_NAME.match(value)
    return not _token_like(reference[reference.lastindex])


def _credential_value(value: str) -> _Analysis[str]:
    if not value or is_env_ref(value):
        return _Analysis(value)
    return _Analysis(MASK, True)


def _header_value(value: str) -> _Analysis[str]:
    trimmed = value.strip(lex.HEADER_SPACING)
    if not trimmed or _plain_env_ref(trimmed):
        return _Analysis(value)
    scheme_ref = _SCHEME_REF.fullmatch(trimmed)
    if scheme_ref and not looks_like_credential(scheme_ref[1]) and _plain_env_ref(scheme_ref[2]):
        return _Analysis(value)
    return _Analysis(MASK, True)


def _whole_header_value(value: str) -> _Analysis[str]:
    if value and value[0] in lex.QUOTES and lex.closing_quote(value, 0) == len(value) - 1:
        inside = _header_value(value[1:-1])
        return _Analysis(value[0] + inside.shown + value[-1], inside.sensitive)
    return _header_value(value)


def _fallbacks(text: str) -> _Analysis[str]:
    pieces = []
    pos = 0
    while (match := _FALLBACK_START.search(text, pos)) is not None:
        pieces.append(text[pos : match.end()] + MASK + "}")
        pos = lex.fallback_end(text, match.end())
    return _Analysis("".join(pieces) + text[pos:], bool(pieces))


def mask_fallbacks(text):
    """Mask complete fallbacks before a caller separates text into lines."""
    return _fallbacks(text).shown


def _reference_names(text: str) -> _Analysis[str]:
    pieces = []
    pos = 0
    for match in _REF_NAME.finditer(text):
        name = match.lastindex
        if _token_like(match[name]):
            pieces.append(text[pos : match.start(name)] + MASK)
            pos = match.end(name)
    return _Analysis("".join(pieces) + text[pos:], bool(pieces))


def _credential_span(
    text: str, start: int, outer: str | None, separators: str,
) -> tuple[int, int, str]:
    """Indices of the sensitive payload, excluding an opening or closing quote."""
    if start == len(text) or text[start] in lex.LINE_BREAK:
        return start, start, ""
    value_start = text[start]
    if outer:
        end, close_outer = lex.enclosed_end(text, start, outer, separators)
        if close_outer and value_start == outer:
            # The opening and enclosing quotes can have the same character in prose. If
            # a later quote closes the value, keep its spaces inside the sensitive span.
            close = lex.closing_quote(text, start, at_boundary=True)
            if close >= 0:
                return start, close, ""
        if not close_outer and start < end and value_start in lex.QUOTES and value_start != outer:
            if lex.closing_quote(text, start) == end - 1:
                return start + 1, end - 1, ""
        return start, end, close_outer
    if value_start in lex.QUOTES:
        close = lex.closing_quote(text, start, at_boundary=True)
        return start + 1, close if close >= 0 else lex.line_end(text, start), ""
    if separators and value_start in "[{" and not _BRACED_REF.match(text, start):
        return start, lex.line_end(text, start), ""
    return start, lex.bare_end(text, start, separators), ""


def _query_span(text: str, start: int, outer: str | None) -> tuple[int, int, str]:
    if text[start:start + 1] not in ("[", "{") or _BRACED_REF.match(text, start):
        return _credential_span(text, start, outer, "&;")
    close = lex.bracket_end(text, start)
    if close is None:
        # With unbalanced brackets, a separator could still belong to the credential.
        return start, lex.line_end(text, start), ""
    if outer:
        end, close_outer = lex.enclosed_end(text, close, outer, "&;")
        return start, end, close_outer
    return start, lex.bare_end(text, close, "&;"), ""


def _pairs(text: str, pattern: re.Pattern) -> _Analysis[str]:
    pieces = []
    quotes = lex.QuoteCursor(text)
    pos = 0
    assignment = pattern is _ASSIGNMENT
    for match in pattern.finditer(text):
        if match.start() < pos or (assignment and not _SECRET_ASSIGNMENT.search(match["name"])):
            continue
        outer = quotes.before(match.start())
        # An enclosing shell quote can contain a literal value with spaces. Query parameters
        # have their own delimiters even when a URL is quoted as one shell argument.
        in_query = match.start() > 0 and text[match.start() - 1] in "?&"
        if assignment and in_query:
            start, end, close_outer = _query_span(text, match.end(), outer)
        else:
            separators = "&;" if assignment and not outer else ""
            start, end, close_outer = _credential_span(text, match.end(), outer, separators)
        if _credential_value(text[start:end]).sensitive:
            pieces.append(text[pos:start] + MASK + close_outer)
            pos = end
    return _Analysis("".join(pieces) + text[pos:], bool(pieces))


def _headers(text: str, *, in_argument: bool) -> _Analysis[str]:
    pieces = []
    pos = 0
    for match in _HEADER.finditer(text):
        if match.start() < pos:
            continue
        quote = text[match.start() - 1] if match.start() else ""
        start = match.end()
        if quote and quote in lex.QUOTES:
            end, close_outer = lex.header_end(text, start, quote, in_argument=in_argument)
        else:
            end, close_outer = lex.line_end(text, start), ""
        value = text[start:end].rstrip(lex.HEADER_SPACING)
        analyzed = _whole_header_value(value)
        if analyzed.sensitive:
            pieces.append(text[pos:start] + analyzed.shown + close_outer)
            pos = start + len(value)
    return _Analysis("".join(pieces) + text[pos:], bool(pieces))


def _userinfo(text: str) -> _Analysis[str]:
    sensitive = False

    def replace_userinfo(match):
        nonlocal sensitive
        password = _credential_value(match[2])
        sensitive |= password.sensitive
        return f"{match[1]}:{password.shown}@"

    shown = _URL_USERINFO.sub(replace_userinfo, text)
    return _Analysis(shown, sensitive)


def _random_parameter(name: str, value: str) -> bool:
    """A long value of a URL parameter that is random, not words, a version or an id. Under a name
    such as `key` it need not be that long, and there it can be an id by its form."""
    joined = value.replace("-", "") if _HEX.fullmatch(value) else value  # a UUID is one run
    runs = [run for run in re.findall(r"[A-Za-z0-9]+", joined) if re.search(r"\d", run)]
    longest = max(runs, key=len, default="")
    if name_says_secret(name):
        return len(longest) >= 16
    # hexadecimal alone is the id of an account or a commit
    return len(value) >= 32 and len(longest) >= 20 and not _HEX.fullmatch(longest)


def _queries(text: str) -> _Analysis[str]:
    sensitive = False

    def replace_value(match):
        nonlocal sensitive
        if not _random_parameter(match[1], match[2]):
            return match[0]
        sensitive = True
        return f"{match[1]}={MASK}"

    shown = _QUERY.sub(replace_value, text)
    return _Analysis(shown, sensitive)


def _analyze_text(text: str, *, in_argument: bool = False) -> _Analysis[str]:
    fallback = _fallbacks(text)
    references = _reference_names(fallback.shown)
    shown, tokens = _TOKEN_SHAPES.subn(MASK, references.shown)
    queries = _queries(shown)
    schemes = _pairs(queries.shown, _BEARER)
    url = _userinfo(schemes.shown)
    assignments = _pairs(url.shown, _ASSIGNMENT)
    headers = _headers(assignments.shown, in_argument=in_argument)
    opaque = _opaque_token(headers.shown)
    # `queries` is a guess, so it only masks: a config that holds such a value is not refused
    return _Analysis(
        MASK if opaque else headers.shown,
        bool(opaque or tokens or any(
            part.sensitive
            for part in (fallback, references, schemes, url, assignments, headers)
        )),
    )


def mask_text(text):
    """Mask credentials in prose, where the original structure is unavailable."""
    return _analyze_text(text).shown if isinstance(text, str) else text


def has_secret_text(text: str) -> bool:
    return _analyze_text(text).sensitive


def has_random_parameter(text: str) -> bool:
    """Whether a URL in `text` has a parameter with a random value, which `has_secret_text` does
    not count: it could be harmless."""
    return _queries(text).sensitive


def looks_like_credential(name):
    """Detect a literal credential misfiled as an env key, header name, or similar name."""
    name = str(name).strip()
    if _SIMPLE_NAME.fullmatch(name):
        return _token_like(name)
    # Names supplied by adapters and config readers are untrusted free text until validated.
    return has_secret_text(name)


def mask_name(name):
    return MASK if looks_like_credential(name) else str(name)


def printable(text: str) -> str:
    """Escape control characters, so a shown name cannot start a new line or drive a terminal."""
    return "".join(
        c if c.isprintable() or c == "\t" else c.encode("unicode_escape").decode("ascii") for c in text
    )


def is_header_credential_key(name: str) -> bool:
    """Whether a key names an authorization or cookie field."""
    return bool(_HEADER_KEY.search(name))


def is_secret_key(name: str) -> bool:
    return bool(SECRET_NAME.search(name)) or is_header_credential_key(name)


def name_says_secret(name: str) -> bool:
    """Whether a name is one of a credential, also by its last word alone (`DB_PASS`, `--pat`,
    `sortKey`). That is a weak sign, so it is no reason to refuse what a person wrote."""
    words = _NAME_WORD.findall(name)
    return is_secret_key(name) or bool(words and _SECRET_WORD.fullmatch(words[-1].lower()))


def _reference_value(value: str, *, allow_scheme: bool) -> bool:
    if "\r" in value or "\n" in value:
        return False
    if allow_scheme:
        parts = value.split(" ")
        if len(parts) == 2 and _SCHEME.fullmatch(parts[0]) and not looks_like_credential(parts[0]):
            return is_env_ref(parts[1])
    return is_env_ref(value)


def is_secret_flag(value) -> bool:
    return isinstance(value, str) and bool(_SECRET_FLAG.fullmatch(value))


def _exempt_flag_value(value) -> bool:
    return isinstance(value, str) and (_FLAG.fullmatch(value) or is_env_ref(value))


def _flag_values(values):
    """Yield each item with whether it is a literal value following a credential flag."""
    after_secret_flag = False
    for value in values:
        sensitive = after_secret_flag and value is not None and not _exempt_flag_value(value)
        yield value, sensitive
        after_secret_flag = not sensitive and is_secret_flag(value)


def env_value_looks_secret(name, value):
    """Check an env literal, allowing a plain reference even under a credential key."""
    value = "" if value is None else str(value)
    return (
        looks_like_credential(name)
        or is_secret_key(str(name)) and bool(value) and not is_env_ref(value)
        or _analyze_argument(value).sensitive
    )


def _analyze_json(value, key=None, *, parent=None):
    secret_key = key is not None and (is_secret_key(key) or (parent != "env" and _PWD_KEY.search(key)))
    if secret_key and value is not None:
        if not isinstance(value, str) or (
            value and not _reference_value(value, allow_scheme=parent == "headers")
        ):
            return _Analysis(MASK, True)
    if isinstance(value, str):
        return _analyze_argument(value)
    if isinstance(value, list):
        entries = [
            _Analysis(MASK, True) if masked else _analyze_json(item)
            for item, masked in _flag_values(value)
        ]
        return _Analysis([entry.shown for entry in entries], any(entry.sensitive for entry in entries))
    if isinstance(value, dict):
        return _analyze_object(value, key)
    return _Analysis(value)


def _analyze_object(value: dict, parent: str | None) -> _Analysis[dict]:
    shown = {}
    sensitive = False
    for key, field in value.items():
        masked_key = mask_name(key)
        analyzed = _analyze_json(field, key, parent=parent)
        shown[masked_key] = analyzed.shown
        sensitive |= masked_key != key or analyzed.sensitive
    return _Analysis(shown, sensitive)


def mask_json(value, key=None, *, parent=None):
    """Mask credential keys and values in parsed JSON, including embedded argument lists."""
    return _analyze_json(value, key, parent=parent).shown


class DuplicateKeyError(ValueError):
    """A JSON object names the same key twice."""


def _unique_pairs(pairs):
    keys = [key for key, _ in pairs]
    if len(keys) != len(set(keys)):
        raise DuplicateKeyError("a key appears twice")
    return dict(pairs)


def loads_strict(text):
    """Parse JSON without silently discarding duplicate keys."""
    return json.loads(text, object_pairs_hook=_unique_pairs)


def _document_argument(text: str, *, canonical: bool) -> _Analysis[str] | None:
    if text.lstrip()[:1] not in ("{", "["):
        return None
    try:
        document = loads_strict(text)
        analyzed = _analyze_json(document)
        shown = json.dumps(analyzed.shown, sort_keys=True) if canonical or analyzed.shown != document else text
    except json.JSONDecodeError:
        # Leave non-JSON uses of brackets to the text scanner, but do not display a document
        # with JSON string fields if the parser could not inspect those fields.
        return _Analysis(MASK, True) if _JSON_PREFIX.match(text.lstrip()) else None
    except (ValueError, RecursionError):
        return _Analysis(MASK, True)
    return _Analysis(shown, analyzed.sensitive)


def _attached_value(value: str) -> _Analysis[str]:
    if value[:1] and value[0] in lex.QUOTES:
        closing = lex.closing_quote(value, 0, at_boundary=True)
        if closing == len(value) - 1:
            inside = _credential_value(value[1:closing])
            return _Analysis(value[0] + inside.shown + value[closing:], inside.sensitive)
        return _Analysis(value[0] + MASK, True)
    return _credential_value(value)


def _header_argument(text: str) -> _Analysis[str] | None:
    quote = text[0] if text and text[0] in lex.QUOTES else ""
    match = _HEADER.match(text, len(quote))
    if match is None:
        return None
    end = max(match.end(), len(text.rstrip(lex.HEADER_SPACING)))
    closing = end - 1 if quote and lex.closing_quote(text, 0) == end - 1 else end
    analyzed = _whole_header_value(text[match.end():closing])
    return _Analysis(text[:match.end()] + analyzed.shown + text[closing:], analyzed.sensitive)


def _analyze_argument(text: str, *, canonical: bool = False) -> _Analysis[str]:
    header = _header_argument(text)
    if header is not None:
        return header
    pair = _ASSIGNMENT.match(text)
    if pair and _SECRET_ASSIGNMENT.search(pair["name"]):
        name = _analyze_text(pair["name"])
        value = _attached_value(text[pair.end():])
        return _Analysis(name.shown + "=" + value.shown, name.sensitive or value.sensitive)
    flag = _ATTACHED_FLAG.match(text)
    if flag:
        shown_flag = _analyze_text(flag[0])
        raw = text[flag.end():]
        # Attached clean documents retain their bytes in the displayed plan too.
        value = _document_argument(raw, canonical=False)
        if value is not None:
            return _Analysis(shown_flag.shown + value.shown, shown_flag.sensitive or value.sensitive)
    return _document_argument(text, canonical=canonical) or _analyze_text(text, in_argument=True)


def _arguments(args, *, canonical: bool = False):
    for value, masked in _flag_values(map(str, args)):
        yield _Analysis(MASK, True) if masked else _analyze_argument(value, canonical=canonical)


def mask_args(args, *, canonical: bool = False):
    """Mask argv without changing clean JSON unless requested for plan display."""
    return [argument.shown for argument in _arguments(args, canonical=canonical)]


def has_secret_argv(args) -> bool:
    """Test argv sensitivity using the same structured analysis as masking."""
    return any(argument.sensitive for argument in _arguments(args))
