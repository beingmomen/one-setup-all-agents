"""What a person can decide about one item, and what a decision means (docs/decisions/0026). Pure.

`choices_for` is the action matrix. `select` finds the items that `--item` names. `promoted` takes
the version of one tool into a server of the shared config, field by field. Texts are for a person
who does not know the words of this program; the output functions of `ui` mask them again.
"""

from __future__ import annotations

import codecs
import enum
import re
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace

from .._core.mask import mask_name
from ..model import ItemRef, Kind, McpServer
from .model import Record, State, item_id


class Choice(enum.Enum):
    INSTALL = "install"
    IMPORT = "import"
    APPLY_SHARED = "apply-shared"
    PROMOTE = "promote"
    DELETE_LOCAL = "delete-local"
    REMOVE_SHARED = "remove-shared"
    SKIP = "skip"


#: These take the version of a tool into the shared config.
TAKES_LOCAL = (Choice.IMPORT, Choice.PROMOTE)
#: These write the shared config.
WRITES_SOURCE = (*TAKES_LOCAL, Choice.REMOVE_SHARED)

UNREADABLE = "it cannot be read, so nothing can be decided about it here"

# Instructions. `{file}` is the masked path of the file of a tool, `{label}` the name of the tool.
NO_DELETE = (
    "`resolve` does not delete instructions or remove them from the shared config; change the file "
    "by hand, then run `all-agents sync`"
)
NOT_UTF8 = (
    "{file} is not UTF-8 text, so it cannot be put into the shared config; save it as UTF-8, then "
    "try again"
)
LONE_CR = (
    "{file} has a line break of an old kind (a carriage return alone); save it with normal line "
    "breaks, then try again"
)
EMPTY = "{file} is empty, so there is nothing to put into the shared config"
APPENDIX_MISMATCH = (
    "the end of {file} is not exactly the text of {appendix} (the part that the shared config adds "
    "for {label} only), so it cannot be told which part is shared; make the end of the file equal "
    "to {appendix}, or change {appendix}, then try again"
)
ONLY_APPENDIX = (
    "{file} holds only the part for {label} ({appendix}), so there is nothing to share"
)
SECRET = (
    "line {n} of {file} looks like it holds a real secret ({what}); remove it or put it in an "
    "environment variable, then try again"
)
SECRET_KINDS = {
    "token": "a key or token",
    "private key": "a private key",
    "url password": "a password in a web address",
    "assignment": "a value given to a name like token or password",
}
TOO_LONG = "{label} could not hold the shared instructions any more: {reason}"
VARIANT_NOT_EXACT = (
    "its file differs from the shared form in line endings, a byte order mark or the line breaks "
    "at the end; to take it from there, run `all-agents resolve --tool {tool}`"
)
APPENDIX_CUT = (
    "the last {count} line(s) of {file} are the part for {label} ({appendix}) and are not copied "
    "into the shared instructions"
)
CRLF = "the line endings of {file} change from Windows (CRLF) to LF"
BOM = "the byte order mark at the start of {file} is removed"
ADD_NEWLINE = "one line break is added at the end of {file}"
DROP_NEWLINES = "the empty lines at the end of {file} are removed"
SECRET_WARNING = (
    "These lines look a little like secrets. They are copied as they are; check them before you "
    "confirm:"
)

_LONE_CR = re.compile(r"\r(?!\n)")
_TEXT_CHOICES = {
    State.LOCAL_ONLY: (Choice.IMPORT,),
    State.SHARED_ONLY: (Choice.APPLY_SHARED,),
    State.DIFFERENT: (Choice.APPLY_SHARED, Choice.PROMOTE),
}


def choices_for(record: Record) -> tuple[Choice, ...]:
    """The actions that the state of an item allows, without `skip`, which is always there."""
    if record.ref is None:
        return ()
    if record.kind is Kind.INSTRUCTIONS:  # never deleted, also not when all-agents wrote them
        return _TEXT_CHOICES.get(record.state, ())
    if record.kind is not Kind.MCP:
        return ()
    if record.state is State.LOCAL_ONLY:
        first = Choice.APPLY_SHARED if record.owned else Choice.DELETE_LOCAL
        return (first, Choice.IMPORT)
    if record.state is State.SHARED_ONLY:
        return (Choice.INSTALL, Choice.REMOVE_SHARED)
    if record.state is State.DIFFERENT:
        return (Choice.APPLY_SHARED, Choice.PROMOTE, Choice.REMOVE_SHARED)
    return ()


def why_no_choice(record: Record) -> tuple[str, ...]:
    """The reasons for a person when `choices_for` has nothing for an item."""
    if record.kind not in (Kind.MCP, Kind.INSTRUCTIONS):
        return (
            f"`resolve` cannot change {record.kind.value} yet, only MCP servers and instructions; "
            "change it by hand, then run `all-agents sync`",
        )
    if record.state is State.UNREADABLE:
        return (*record.blockers, UNREADABLE)
    return record.blockers


class Shared(enum.Enum):
    """What the shared config has for an item that the tool should not have."""

    NO = "no"
    NOT_HERE = "not here"  # it has the item, but not for this tool, or it is turned off there
    NOT_STORABLE = "not storable"  # it has the item for this tool, and the tool cannot hold it


@dataclass(frozen=True)
class SecretWarning:
    """A line that goes into the shared config and looks a little like a secret. Both texts are
    masked."""

    file: str
    line: int
    text: str


#: Why nothing can be chosen for an instructions file.
INTO_SHARED = (
    "{file} leads into the shared config folder, so writing it would change the shared config; "
    "make it a file of its own, or point the link elsewhere"
)
SHARED_FILE = (
    "{label} reads the same file and needs other instructions ({appendices}), so both cannot "
    "match; split the files or remove the appendix"
)
#: Said of an instructions file that is not simply the file of one tool.
LINKED = "{file} is reached through a link: what is written there changes {real}."
SAME_FILE = "The same file holds the instructions of {tools}, so they change too."


@dataclass(frozen=True)
class Link:
    """What a write to the instructions file of a tool also reaches. Both paths are masked."""

    file: str
    real: str | None  # the file that changes, when `file` is reached through a link
    readers: tuple[tuple[str, str], ...]  # `(tool, label)` of the other tools with the same file


@dataclass(frozen=True)
class Finding:
    """One item that differs, with the actions that can be chosen and why others cannot."""

    record: Record
    choices: tuple[Choice, ...] = ()
    refused: Mapping[Choice, tuple[str, ...]] = field(default_factory=dict)
    blockers: tuple[str, ...] = ()  # why nothing at all can be chosen, beside `refused`
    stays_behind: tuple[str, ...] = ()  # what an action in `TAKES_LOCAL` does not take over
    shared: Shared = Shared.NO  # for a `local_only` item
    secret_warnings: tuple[SecretWarning, ...] = ()  # of what an action in `TAKES_LOCAL` copies
    link: Link | None = None  # of the file, for instructions


@dataclass(frozen=True)
class Decision:
    """What the person chose for one item. `origin` is the tool whose version the shared config
    gets, for an action in `TAKES_LOCAL`."""

    choice: Choice
    origin: str | None = None


# -- selectors -----------------------------------------------------------------------------------


class SelectorError(ValueError):
    """An `--item` that names no item, or more than one."""


def _id(ref: ItemRef) -> str | None:
    try:
        return item_id(ref)
    except ValueError:  # its name cannot be part of an id
        return None


def select(selectors: Iterable[str], refs: Collection[ItemRef]) -> list[ItemRef]:
    """The items that `selectors` name, each by its id or its exact name, without repeats."""
    found: dict[ItemRef, None] = {}
    for text in selectors:
        hits = [ref for ref in refs if text in (_id(ref), ref.key)]
        if not hits:
            raise SelectorError(f"unknown item '{mask_name(text)}'")
        if len(hits) > 1:
            ids = ", ".join(f"{_id(ref)} ({ref.kind.value})" for ref in hits)
            raise SelectorError(
                f"'{mask_name(text)}' fits more than one item; use an id instead: {ids}"
            )
        found[hits[0]] = None
    return list(found)


# -- the version of a tool for the shared config --------------------------------------------------


class Refused(ValueError):
    """The version of the tool cannot go into the shared config. The message says why."""


def normalized(raw: bytes, file: str) -> tuple[str, tuple[str, ...]]:
    """The file of a tool in the form of the shared config (UTF-8, LF, one final line break), and
    what that changes, in words."""
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise Refused(NOT_UTF8.format(file=file)) from exc
    if _LONE_CR.search(text):
        raise Refused(LONE_CR.format(file=file))
    body = text.replace("\r\n", "\n").rstrip("\n")
    if not body.strip():
        raise Refused(EMPTY.format(file=file))
    text = f"{body}\n"
    return text, form_changes(raw, text.encode("utf-8"), file)


def form_changes(old: bytes, new: bytes, file: str) -> tuple[str, ...]:
    """What changes between two contents of a file beside its lines: nothing that a diff of the
    lines would show."""

    def final_breaks(data: bytes) -> int:
        data = data.replace(b"\r\n", b"\n")
        return len(data) - len(data.rstrip(b"\n"))

    was, now = final_breaks(old), final_breaks(new)
    found = [
        (b"\r\n" in old and b"\r\n" not in new, CRLF),
        (old.startswith(codecs.BOM_UTF8) and not new.startswith(codecs.BOM_UTF8), BOM),
        (was == 0 < now, ADD_NEWLINE),
        (was > now, DROP_NEWLINES),
    ]
    return tuple(words.format(file=file) for is_so, words in found if is_so)


def appendix_name(tool: str) -> str:
    """The file of the shared config with the part for `tool` alone."""
    return f"instructions.{tool}.md"


def appendix_part(appendix: str | None) -> str:
    """What `desired_for` adds behind the shared text for a tool with this appendix."""
    if not appendix or not appendix.strip():
        return ""
    return "\n" + appendix.rstrip("\n") + "\n"


def shared_core(text: str, appendix: str | None, *, file: str, tool: str, label: str) -> str:
    """The part of `text`, a normalized file of `tool`, that all tools get. The part for this tool
    alone is cut off only when the end of the file is exactly what the shared config would add."""
    part = appendix_part(appendix)
    names = {"file": file, "label": label, "appendix": appendix_name(tool)}
    if part and text == part[1:]:
        raise Refused(ONLY_APPENDIX.format(**names))
    if not text.endswith(part):
        raise Refused(APPENDIX_MISMATCH.format(**names))
    core = text[: len(text) - len(part)]
    if not core.strip():
        raise Refused(ONLY_APPENDIX.format(**names))
    if core != core.rstrip("\n") + "\n":  # the blank line before the part belongs to the part
        raise Refused(APPENDIX_MISMATCH.format(**names))
    return core


#: The fields of one transport, which a server of the other one may not have.
STDIO_ONLY = ("command", "args", "cwd", "env", "env_vars")
HTTP_ONLY = ("url", "headers")
_EMPTY = McpServer(name="")

#: How tools write a reference inside a value: `${NAME}`, `{env:NAME}`, `{file:PATH}`.
_REFERENCE = re.compile(r"\$\{|\{(?:env|file):")
#: Names of settings that limit what a server may do. `tool_timeout` is none.
_NOUNS = r"(?:tools?|lists?|commands?|paths?|hosts?|domains?|servers?|resources?|prompts?)"
#: `block` and `exclude` as words of their own, also inside camelCase: not `unblock` or
#: `blocks_per_page`
_BLOCKS = rf"(?:block(?:ed)?|exclude[ds]?|exclusions?)(?:_?{_NOUNS})*(?-i:(?![a-z]))"
_LIMITS = re.compile(
    r"(?i)tools|allow|deny|denied|approv|permission|sandbox|restrict|scope|disabled|read_?only"
    r"|(?:black|white)_?list"
    rf"|(?:(?<![a-z])|(?-i:(?<=[a-z])(?=[A-Z]))){_BLOCKS}"
)
#: Names that say the opposite: they give a right, and without them the server has fewer.
_GRANTS = re.compile(
    r"(?i)(?:auto|always)_?(?:approv|allow)\w*|(?:skip|bypass)_?(?:approv|permission|sandbox)\w*"
)
#: Limits that a `false` turns off. `tools.demo` is none: there, `false` is the limit.
_SWITCHES = re.compile(
    r"(?i)disabled|deny|denied|restrict(?:ed)?|sandbox(?:ed)?|read_?only"
    r"|block(?:ed)?|exclude[ds]?|black_?list(?:ed)?"
)
#: Lists of what is forbidden: an empty one forbids nothing (an empty list of allowed ones does).
#: Each name that this accepts must be one that `_LIMITS` finds.
_FORBIDS = re.compile(
    rf"(?i)(?:{_NOUNS}(?:_|(?-i:(?<=[a-z])(?=[A-Z]))))*"
    r"(?:disabled|deny|denied|disallow(?:ed)?|block(?:ed)?|exclude[ds]?|exclusions?"
    r"|black_?list(?:ed)?)"
    rf"(?:_?{_NOUNS})*"
)

ON_OFF = (
    "it is turned off on one side only, and `resolve` cannot turn a server on or off for all tools "
    "yet"
)
NOT_KNOWN = "all-agents does not know which fields this tool keeps"


def in_source_form(server: McpServer) -> McpServer:
    """`server` as the loader of the shared config would return it."""
    headers = tuple(sorted(server.headers, key=lambda h: h.name))
    return replace(server, headers=headers, cwd=server.cwd or None)


def limits_of(
    settings: Iterable[str], off: Collection[str] = (), empty: Collection[str] = ()
) -> list[str]:
    """Those of `settings` that could limit the server. Without them, another tool would get the
    server with more rights than it has here. `off` are those that are `false`, and `empty` those
    that are an empty list."""
    return [
        name for name in settings if _may_limit(name, is_off=name in off, is_empty=name in empty)
    ]


def _may_limit(name: str, *, is_off: bool, is_empty: bool) -> bool:
    rest = _GRANTS.sub("", name)
    parent, _dot, last = rest.rpartition(".")
    if is_off and _SWITCHES.fullmatch(last) or is_empty and _FORBIDS.fullmatch(last):
        rest = parent
    return bool(_LIMITS.search(rest))


def with_references(new: McpServer, old: McpServer | None) -> list[str]:
    """The fields of `new` with a reference in the syntax of a tool, which the shared config would
    hold as plain text. What `old`, the shared server so far, has there too is not meant."""
    old = old or _EMPTY
    found = [
        name
        for name in ("command", "url", "cwd")
        if (value := getattr(new, name)) and value != getattr(old, name)
        if _REFERENCE.search(value)
    ]
    found += ["args"] * any(_REFERENCE.search(arg) for arg in new.args if arg not in old.args)
    found += [
        f"env.{mask_name(name)}"
        for name, value in new.env
        if (name, value) not in old.env and _REFERENCE.search(value)
    ]
    return found


def _equal(one: object, other: object, *, order: bool) -> bool:
    if one == other or order or not isinstance(one, tuple) or not isinstance(other, tuple):
        return one == other
    return sorted(one, key=repr) == sorted(other, key=repr)


def _changed(
    fields: Collection[str], shared: McpServer, local: McpServer, *, order: bool
) -> list[str]:
    """The `fields` in which two servers differ. `args` always have an order; for variables and
    headers it says nothing in most tools."""
    return [
        name
        for name in sorted(fields)
        if not _equal(getattr(shared, name), getattr(local, name), order=order or name == "args")
    ]


def promoted(
    shared: McpServer,
    local: McpServer,
    stored: Callable[[McpServer], frozenset[str]],
    normalize: Callable[[McpServer], McpServer | None],
) -> McpServer:
    """`shared` with what the tool holds in `local`, and nothing lost that the tool cannot hold.

    `stored` are the fields the tool keeps for such a server, and `normalize` is a server as the
    tool gives it back. A field that is equal for the tool keeps its exact shared value: the tool
    could have stored less of it. `Refused` when that is not possible.
    """
    kept, was = stored(local), normalize(shared)
    now = normalize(local)
    if not kept:
        raise Refused(NOT_KNOWN)
    if was is None or now is None:
        raise Refused("this tool cannot hold the whole server, so its version is not complete")
    if "enabled" in kept and was.enabled != now.enabled:
        raise Refused(ON_OFF)
    # First without regard to an order that rarely matters. Only when nothing else differs, the
    # order is the difference.
    names = _changed(kept, was, now, order=False) or _changed(kept, was, now, order=True)
    values = {name: getattr(local, name) for name in names}
    if shared.transport != local.transport:
        gone = [f for f in (STDIO_ONLY if local.url else HTTP_ONLY) if getattr(shared, f)]
        left = set(gone) - stored(shared)  # the tool never had these: nobody decided about them
        if shared.auth is not None and not local.url:
            left.add("auth")
        if left:
            raise Refused(
                f"the tool has {_transport(local)} here and the shared config has "
                f"{_transport(shared)} with {', '.join(sorted(left))}, which this tool does not "
                "store and which would not fit any more; change the shared config by hand"
            )
        values = {**{f: getattr(_EMPTY, f) for f in gone}, **values}
    try:
        return in_source_form(replace(shared, **values))
    except ValueError as exc:  # the same variable by value and by name, or a value like a secret
        raise Refused(str(exc)) from exc


def _transport(server: McpServer) -> str:
    return "a remote server (url)" if server.url else "a local server (command)"


def differs(one: McpServer | None, other: McpServer) -> bool:
    """Whether a tool that holds `other` has something else than `one`. Both as that tool gives them
    back; `None`: it cannot hold that version at all."""
    if one is None:
        return True
    names = [name for name in McpServer.__dataclass_fields__ if name != "name"]
    return bool(_changed(names, one, other, order=False))


def common_choices(findings: Sequence[Finding]) -> list[Choice]:
    """The actions that can be chosen for every one of `findings`, in the order of the first."""
    first, *rest = findings
    return [c for c in first.choices if all(c in other.choices for other in rest)]
