"""Shared data types.

These are the only objects that cross the adapter/engine boundary
(see docs/decisions/0008-adapter-engine-boundary.md):

- Adapters receive an `Env` and a `Scope`, and return `Detection`, `Paths`, read
  results and lists of `Op`.
- The engine consumes `Op` objects and is the only code that touches the disk.

The shapes follow docs/decisions/0008 (boundary) and 0009 (interface v1: item keys,
ownership claims, conflicts, neutral MCP fields). Still pre-alpha: porting the first real
adapter may refine them, through a new ADR.
"""

from __future__ import annotations

import enum
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path

from ._core.mask import env_value_looks_secret, mask_name


class Scope(enum.Enum):
    """Where a setting applies. v0.1 supports GLOBAL only; PROJECT arrives in v0.2."""

    GLOBAL = "global"
    PROJECT = "project"


class Kind(enum.Enum):
    """The kinds of configuration the tool manages."""

    INSTRUCTIONS = "instructions"
    MCP = "mcp"
    SKILLS = "skills"
    SKILL_SWITCHES = "skill_switches"  # internal ownership of native per-skill settings
    # Later releases (not in v0.1):
    HOOKS = "hooks"
    PERMISSIONS = "permissions"
    MEMORY = "memory"


#: The item key of a tool's instructions. The instructions file is owned as one item.
#: The item keys of the other kinds are the MCP server name and the skill name.
INSTRUCTIONS_KEY = "instructions"

#: What an adapter receives as `owned`: the item keys of ONE kind that the ledger records as
#: created by this tool's adapter (docs/decisions/0005, 0009). Anything else is the user's.
Owned = frozenset[str]


class Unknown(enum.Enum):
    """The type of `UNKNOWN`: something could not be observed or compared (docs/decisions/0024).

    It is not absence. `None` stands for absence, and only when absence is proven.
    """

    UNKNOWN = "unknown"


UNKNOWN = Unknown.UNKNOWN


@dataclass(frozen=True)
class OwnedView:
    """One item on both sides, projected on the fields its adapter owns (docs/decisions/0024).

    `ToolAdapter.owned_view` makes it. The bytes are private to the adapter: they are compared and
    digested (the baseline of docs/decisions/0027), never shown. Each side is `None` when it is
    absent and `UNKNOWN` when it cannot be observed or projected.
    """

    basis: str  # id of the projection rule; it changes when the rule or its set of fields changes
    local: bytes | None | Unknown
    desired: bytes | None | Unknown

    @property
    def agrees(self) -> bool:
        """Both sides are known and equal (absent on both sides included)."""
        return self.local is not UNKNOWN and self.local == self.desired


@dataclass(frozen=True)
class ItemRef:
    """One managed item: a tool, a kind and the item key (see `INSTRUCTIONS_KEY`).

    Ops carry these in `claims` and `releases`, so the engine can update the ledger's
    `owned` table without knowing anything about the tool.
    """

    tool: str
    kind: Kind
    key: str


@dataclass(frozen=True)
class Env:
    """Everything an adapter may know about the machine. No adapter reads the OS directly.

    Making this explicit lets tests run against a temporary home and lets the same
    code run on Windows, Linux and macOS.
    """

    home: Path
    platform: str  # "windows" | "linux" | "macos"
    environ: Mapping[str, str]
    config_dir: Path  # the user's source of truth (see docs/decisions/0002)
    state_dir: Path  # journal, backups, lock (see docs/decisions/0002)


#: Where a tool's binary was found (`Detection.binary_source`): the tool's own override variable,
#: the `PATH` of `Env.environ`, or a known per-OS install folder that is not on `PATH`.
SOURCE_OVERRIDE = "env-override"
SOURCE_PATH = "path"
SOURCE_KNOWN_LOCATION = "known-location"

#: `Detection.status` values.
STATUS_INSTALLED = "installed"  # a binary was found
STATUS_CONFIG_ONLY = "config-only"  # no binary, but the tool's config is there
STATUS_ABSENT = "absent"  # neither


@dataclass(frozen=True)
class Detection:
    """Result of `ToolAdapter.detect`: is the tool present, and where.

    An adapter fills `installed`, `binary`, `binary_source`, `config_roots` and `warnings`; it never
    starts a program, so `version` stays None there. `detect.detect_all` (docs/decisions/0014)
    adds `tool`, `label`, `config_found` and, when the binary answers, `version`.

    `installed` means "there is something of this tool to manage" (a binary or its config), as it
    always did. `status` is the honest label: a tool with config but no binary is `config-only`.
    """

    installed: bool
    binary: Path | None = None
    version: str | None = None
    config_roots: tuple[Path, ...] = ()
    warnings: tuple[str, ...] = ()
    binary_source: str | None = None  # SOURCE_* of `binary`; None when there is no binary
    tool: str = ""  # adapter id, filled by detect_all
    label: str = ""  # adapter label, filled by detect_all
    config_found: tuple[Path, ...] = ()  # the entries of `config_roots` that exist, by detect_all

    @property
    def status(self) -> str:
        if self.binary is not None:
            return STATUS_INSTALLED
        return STATUS_CONFIG_ONLY if self.installed else STATUS_ABSENT


@dataclass(frozen=True)
class VersionProbe:
    """How to read a tool's version: the command to run and how to read its output.

    An adapter only DECLARES this (docs/decisions/0014); `detect.py` is the one place that runs
    `argv`. `argv[0]` is the full path of the binary that was found. `parse` gets the captured
    output (stdout, then stderr if stdout had no version) and returns the version, or None.
    """

    argv: tuple[str, ...]
    parse: Callable[[str], str | None]


@dataclass(frozen=True)
class Paths:
    """Where one tool keeps each kind of config for a given scope and OS."""

    instructions: Path | None = None
    mcp: Path | None = None
    skills_dir: Path | None = None
    settings: Path | None = None


@dataclass(frozen=True)
class LeftOut:
    """The stored values of an MCP entry that `read_mcp` does not carry over, as dotted names with
    credentials masked. Never a value."""

    #: In a field that the shared config has too: what was read is not the whole version.
    unread: tuple[str, ...] = ()
    #: In a field that only this tool knows.
    tool_only: tuple[str, ...] = ()
    #: Those of `tool_only` that are `false`: a limit such as `disabled` is then not in force.
    off: tuple[str, ...] = ()
    #: Those of `tool_only` that are `[]`: a list of what is forbidden then forbids nothing.
    empty: tuple[str, ...] = ()


@dataclass(frozen=True)
class ImportNote:
    """A skipped secret-looking environment variable or header during import.

    Carries names only, never secret values (ADR 0004, 0017).
    """

    tool: str
    server: str
    field: str  # "env" | "header" | "arg"
    name: str
    #: the server's NAME is a credential: the server is never imported and the note never shown
    #: (set from the raw name, so a server really named `***` is not taken for a hidden one)
    server_hidden: bool = field(default=False, compare=False)
    #: the value is a reference to a variable of another name, which cannot be written down
    renamed: bool = field(default=False, compare=False)

    def __post_init__(self) -> None:
        # a server or field name may itself be a misfiled credential: a note never carries it raw
        if mask_name(self.server) != self.server:
            object.__setattr__(self, "server_hidden", True)
        object.__setattr__(self, "server", mask_name(self.server))
        object.__setattr__(self, "name", mask_name(self.name))


@dataclass(frozen=True)
class Instructions:
    """A tool's current global instructions file."""

    path: Path
    text: str


#: Shared rule for an HTTP header scheme (for example `Bearer`, `OAuth2.0`).
#: Starts with an ASCII letter and continues with ASCII letters, digits, `.`, `_` or `-`.
HEADER_SCHEME_PATTERN = r"[A-Za-z][A-Za-z0-9._-]*"
HEADER_SCHEME_RE = re.compile(rf"\A{HEADER_SCHEME_PATTERN}\Z")  # \Z: no trailing newline


@dataclass(frozen=True)
class HeaderRef:
    """An HTTP header whose value comes from an environment variable (`Bearer ${TOKEN}`).

    Only the variable NAME is stored. A literal header value is not representable.
    """

    name: str  # header name, for example "Authorization"
    env_var: str  # name of the environment variable that holds the value
    scheme: str | None = None  # word before the value, for example "Bearer"


@dataclass(frozen=True)
class McpServer:
    """A tool-neutral MCP server definition. A secret is referenced by env-var NAME, never stored.

    - `env_vars`: names of variables the tool passes on from its own environment.
    - `env`: literal NON-secret values to set (for example `MODE=test`), as `(name, value)`
      pairs sorted by name. A value that looks like a secret raises `ValueError` here, so no
      adapter can carry one; a name may not be in both `env` and `env_vars`.
    - `headers`: http header values always come from a variable (`HeaderRef`); literal header
      values are not representable.

    A server is stdio (`command`, `args`, `cwd`) or http (`url`, `headers`); `transport` follows
    from which one is set. A tool that cannot express a field loses it; the adapter's
    `normalize_mcp` says how (docs/decisions/0009).
    """

    name: str
    command: str | None = None
    args: tuple[str, ...] = ()
    url: str | None = None
    env_vars: tuple[str, ...] = ()  # names of environment variables, never values
    env: tuple[tuple[str, str], ...] = ()  # literal non-secret values, sorted by name
    headers: tuple[HeaderRef, ...] = ()  # http only; values come from environment variables
    cwd: str | None = None  # stdio only
    auth: str | None = None  # None, "oauth" or "none"; documentation, no tool needs a key for it
    enabled: bool = True
    startup_timeout_sec: int | None = None  # only some tools can express it

    def __post_init__(self) -> None:
        pairs = self.env.items() if isinstance(self.env, Mapping) else self.env
        env = tuple(sorted((str(k), str(v)) for k, v in pairs))
        names = [k for k, _ in env]
        if len(names) != len(set(names)):
            raise ValueError(f"{mask_name(self.name)}: a name appears twice in env")
        both = sorted(set(names) & set(self.env_vars))
        if both:
            shown = [mask_name(n) for n in both]
            raise ValueError(f"{mask_name(self.name)}: {shown} is in both env and env_vars")
        for key, value in env:
            if env_value_looks_secret(key, value):
                raise ValueError(
                    f"{mask_name(self.name)}: env {mask_name(key)} looks like a secret; "
                    "pass it by name in env_vars"
                )
        object.__setattr__(self, "env", env)

    @property
    def transport(self) -> str:
        return "http" if self.url else "stdio"


@dataclass(frozen=True)
class SkillRef:
    """A skill folder (a directory containing SKILL.md) as seen on disk."""

    name: str
    path: Path
    is_link: bool = False


@dataclass(frozen=True)
class WantedLink:
    """A skill link an adapter wants to exist after a sync, whether or not it plans any op for it.

    Adapters plan nothing for a link that is already as wanted, so the plan alone cannot tell the
    engine that a path is still in use. `ToolAdapter.wanted_links` returns these so that the
    engine can keep a link that one tool withdraws while another still wants it
    (docs/decisions/0012).
    """

    link: Path  # where the link lives
    target: Path  # the source folder it must point at
    ref: ItemRef  # the item the wanting tool would own
    allow_copy_fallback: bool = True


# ---------------------------------------------------------------------------
# Operations. The engine executes EditFile, RunCli and Link and nothing else. Unsupported and
# Conflict are plan entries that are never executed: they make a gap or a refusal visible.
# ---------------------------------------------------------------------------


#: The "tool" of what changes in the shared config itself, for `affected`.
SOURCE_SCOPE = "source"

#: The `(tool, kind)` pairs that an op changes without claiming or releasing an item. `status` shows
#: them for an unfinished operation.
Affected = tuple[tuple[str, Kind], ...]


@dataclass(frozen=True)
class EditFile:
    """Replace a file's bytes. `transform` is pure: old bytes (or None if absent) -> new bytes.

    The engine applies it atomically (docs/decisions/0006), verifies `expect_sha256`
    before writing (None means "the file must not exist"), and journals the change.

    To share a file (0041), also supply a pure `postcondition` proving every claim and
    removal on the final bytes. The transform must check its own edit against its immediate
    input, including that nothing outside the declared items changed. Neither callback may
    depend on anything but the supplied bytes and immutable inputs captured at planning.
    """

    path: Path
    transform: Callable[[bytes | None], bytes] = field(repr=False)
    expect_sha256: str | None
    description: str
    sensitive: bool = False  # new file gets mode 0600 instead of the umask default
    mode: int | None = None
    claims: tuple[ItemRef, ...] = ()  # items this op creates or updates: they become `owned`
    releases: tuple[ItemRef, ...] = ()  # items this op removes: they leave `owned`
    affected: Affected = ()
    postcondition: Callable[[bytes], bool] | None = field(default=None, repr=False, compare=False)
    #: Retire a complete, owned TUI plugin file with exact byte verification.
    retire_plugin: bool = False


@dataclass(frozen=True)
class RunCli:
    """Run a tool's own CLI because the tool owns the file (for example to edit its MCP list).

    `inverse_argv` is required: undo runs it. An op without an inverse is not allowed.

    The engine also refuses to run an op that does not say which item it changes and what must
    become of it (docs/decisions/0027). It reads the item right before and after the command
    through the adapter's `raw_member` and `owned_view`, and an undo runs the inverse only when the
    item is still as the command left it.
    """

    argv: Sequence[str]
    inverse_argv: Sequence[str]
    description: str
    claims: tuple[ItemRef, ...] = ()
    releases: tuple[ItemRef, ...] = ()
    affected: Affected = ()
    #: The one item this command changes, also when it neither claims nor releases it.
    subject: ItemRef | None = None
    #: The file of the tool that holds the item.
    storage: Path | None = None
    #: `clistep.fingerprint` of the stored item that the plan was made from. For a later step on
    #: the same item the engine uses what the step before it left.
    before: str | None = None
    #: The neutral value the item must have afterwards; None: it must be gone.
    wanted: str | McpServer | SkillRef | None = None
    #: True when the stored item still has the fields that the adapter promised to carry over. Pure.
    keeps: Callable[[bytes], bool] | None = field(default=None, repr=False, compare=False)


@dataclass(frozen=True)
class Link:
    """Make `link` point at `target` (symlink, junction, or copy fallback).

    `target=None` removes the link. It must be a link, junction or marked copy that the ledger
    records as owned; this is how a skill that left the source is withdrawn.

    An adapter leaves `consumers` alone: the engine sets it when it merges the ops of all tools
    (docs/decisions/0027). It is not written to the journal.
    """

    link: Path
    target: Path | None
    description: str
    allow_copy_fallback: bool = False
    claims: tuple[ItemRef, ...] = ()
    releases: tuple[ItemRef, ...] = ()
    affected: Affected = ()
    #: Every wish for this entry when the plan was made. Checked again before anything runs.
    consumers: tuple[WantedLink, ...] = field(default=(), repr=False, compare=False)
    #: Set only by the engine for a repair: the nearest entry on its way that the same plan removes
    #: or relinks. It is not written to the journal.
    through: Path | None = field(default=None, repr=False, compare=False)


@dataclass(frozen=True)
class Unsupported:
    """A kind the tool cannot express. Shown in the plan as lossy instead of silently dropped."""

    tool: str
    kind: Kind
    reason: str
    global_gaps: tuple[tuple[ItemRef, str], ...] = field(default=(), repr=False, compare=False)
    other_gaps: tuple[str, ...] = field(default=(), repr=False, compare=False)


@dataclass(frozen=True)
class Conflict:
    """An item the plan will not touch, with the reason. Never executed.

    Two cases (docs/decisions/0007, 0003): the destination exists and the ledger does not record
    it as owned (the user's own entry is left alone), or the desired content cannot be written
    (for example instructions over a tool's size limit). Different from `Unsupported`, which
    means the tool cannot express the kind at all.
    """

    tool: str
    kind: Kind
    key: str  # the item key (see `INSTRUCTIONS_KEY`)
    reason: str
    path: Path | None = None  # the destination that is in the way, if there is one
    #: The exact item, set when `key` holds a masked name. Never shown.
    subject: ItemRef | None = field(default=None, repr=False, compare=False)
    disable_blocked: bool = False


# ---------------------------------------------------------------------------
# Ledger-only work (docs/decisions/0027). Only the engine makes these: a confirmed run changes the
# records in the ledger and writes nothing in a tool.
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Transfer:
    """The entry at `link` stays for the tools that still want it; only its owners change.

    The entry must lead to `target` as every remaining consumer needs it. It is never written.
    """

    link: Path
    target: Path
    description: str
    claims: tuple[ItemRef, ...] = ()
    releases: tuple[ItemRef, ...] = ()
    #: Every wish for this entry when the plan was made. Checked again before anything changes.
    consumers: tuple[WantedLink, ...] = field(default=(), repr=False, compare=False)


@dataclass(frozen=True)
class RecordBaseline:
    """Owned items of one tool and kind that agree with the shared config, and are not recorded so.

    `records` holds the `(item, basis, state)` to record: `state` is the SHA-256 of the item's owned
    view, or `absent`.
    """

    records: tuple[tuple[ItemRef, str, str], ...]

    @property
    def refs(self) -> tuple[ItemRef, ...]:
        return tuple(ref for ref, _basis, _state in self.records)


Op = EditFile | RunCli | Link | Transfer | RecordBaseline | Unsupported | Conflict

#: The ops that change a file, a link or a tool.
EXECUTABLE_OPS = (EditFile, RunCli, Link)
#: The ops that change only the ledger.
LEDGER_OPS = (Transfer, RecordBaseline)

#: The neutral value of one item: instructions text, MCP server or skill folder.
ItemValue = str | McpServer | SkillRef


@dataclass(frozen=True)
class Observation:
    """One owned item as the plan saw it."""

    member: bytes | None | Unknown  # what `ToolAdapter.raw_member` returned
    view: OwnedView


@dataclass(frozen=True)
class DeleteAuthority:
    """The confirmed permission to delete ONE item that all-agents does not own.

    It is no ownership: the item is not claimed, and an undo brings it back unowned. It gives no
    right to replace or edit an item (docs/decisions/0027).

    A command or a link that uses it claims nothing. An `EditFile` can install another member in the
    same write. The engine cannot look into its transform: that it changes only the members in
    `claims` and `releases` is a duty of the adapter that made it (docs/decisions/0008).
    """

    ref: ItemRef
    member: str  # `clistep.fingerprint` of the stored item that the person saw
    destination: tuple[str, ...]  # `preflight.place` of the op that removes it


@dataclass
class Plan:
    """An ordered list of operations produced by the adapters, ready for review or apply.

    The other fields are what the engine knew when it made the plan. It compares them with the state
    under the lock, before it writes anything (docs/decisions/0027).
    """

    ops: list[Op] = field(default_factory=list)
    #: The `(tool, kind value, key)` triples that the ledger recorded as owned.
    owned: frozenset[tuple[str, str, str]] | None = field(default=None, repr=False, compare=False)
    #: One identity per op of `work` (`preflight.places`).
    places: tuple | None = field(default=None, repr=False, compare=False)
    #: The baselines in the ledger, by the same triples.
    baselines: Mapping[tuple[str, str, str], object] = field(
        default_factory=dict, repr=False, compare=False
    )
    #: The owned items of the selected tools and kinds, each read once.
    observed: Mapping[ItemRef, Observation] = field(default_factory=dict, repr=False, compare=False)
    #: What the shared config wants of each item, for all enabled and installed tools.
    wanted: Mapping[ItemRef, ItemValue] = field(default_factory=dict, repr=False, compare=False)
    #: Even a refused composition must not change ownership via adoption or disowning.
    composed_refs: frozenset[ItemRef] = field(default=frozenset(), repr=False, compare=False)
    #: Excluded skills still read through a folder another tool wants.
    skill_exclusion_gaps: Mapping[ItemRef, tuple[str, ...]] = field(
        default_factory=dict, repr=False, compare=False
    )
    #: The physical entries that require a native switch while other tools use them.
    skill_switch_places: Mapping[ItemRef, str] = field(
        default_factory=dict, repr=False, compare=False
    )

    @property
    def executable(self) -> list[Op]:
        """The ops that change a file, a link or a tool."""
        return [op for op in self.ops if isinstance(op, EXECUTABLE_OPS)]

    @property
    def work(self) -> list[Op]:
        """Everything that a confirmed run does: `executable` and the ledger-only ops."""
        return [op for op in self.ops if isinstance(op, (*EXECUTABLE_OPS, *LEDGER_OPS))]

    @property
    def conflicts(self) -> list[Conflict]:
        return [op for op in self.ops if isinstance(op, Conflict)]

    @property
    def is_empty(self) -> bool:
        """True when there is nothing to run and nothing to report.

        `Unsupported` entries do not count: they are a permanent gap of the tool, not a pending
        change. A `Conflict` does count: the desired state is not reached and the user must be
        told, so a conflict-only plan is not empty (and has no executable ops).
        """
        return not (self.work or self.conflicts)
