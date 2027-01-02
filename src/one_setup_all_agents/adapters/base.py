"""The interface every tool adapter implements.

The rule that defines this project's architecture (docs/decisions/0008):

    Adapters detect, read and plan. They never write.

An adapter returns `Op` objects and the engine executes them with backup, journal,
verification and undo. Because of that, a new tool is one module plus a fixture, and every
tool gets the same safety behavior for free. The details of the interface are settled in
docs/decisions/0009-adapter-interface-v1.md:

- `desired` is the neutral state for ONE kind: a `str` for instructions, `{name: McpServer}`
  for MCP, a sequence of `SkillRef` (source folders) for skills.
- `owned` is a `frozenset` of the item keys of that kind which the ledger says this adapter
  created: the MCP server names, the skill names, or `{INSTRUCTIONS_KEY}`. An adapter touches
  only those, plus creates what is missing. An existing item that is not owned and differs
  from `desired` is reported as a `Conflict` and left alone; it is never overwritten.
- Every executable op (`EditFile`, `RunCli`, `Link`) lists the items it creates or updates in
  `claims` and the items it removes in `releases`. This is how the ledger learns what is owned.
  Ops that create nothing new and remove nothing carry neither.
- A file transform depends only on its input bytes (None for absence) and fixed planning
  inputs. No reads of files, environment, processes or mutable state. Return bytes. To opt
  into composition (0041), parse both sides, verify the intended changes and preserve
  everything outside the declared items on each step. Supply a pure `postcondition` that
  checks the complete native values and actual removals on the final bytes of the chain.
- Ops that are never executed: `Unsupported` (the tool cannot express the kind) and
  `Conflict` (the item is in the way or cannot be written). They keep the plan honest.
- `read_*` return what is configured now, including entries the user made. Reading what a
  plan produces gives back `desired` after `normalize_*`, because a tool may legitimately lose
  information (for example, a field its config format has no place for).

Required: `detect`, `paths`, `read_*`, `plan_instructions`, `plan_mcp`, `plan_skills`.
Optional, for a `status` per item: `raw_member` and `owned_view` (docs/decisions/0024), and
`raw_keys` (docs/decisions/0037).
Optional, for `resolve`: `planned_member`, `mcp_stored_fields`, `mcp_left_out` and
`instructions_refusal` (docs/decisions/0026).
Optional (hooks, permissions, memory): the defaults below return an `Unsupported`
op so the plan shows the gap as lossy instead of silently skipping it.

The reusable contract test is `tests/adapter_contract.py` (CONTRIBUTING.md). It applies and
undoes the ops with the real engine (`engine/`), so a passing adapter has shown, in a temporary
home, that its ops are undone to the exact bytes, modes, links and ownership. What that does and
does not prove is in docs/decisions/0010-engine-v1.md.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import ClassVar

from ..model import (
    UNKNOWN,
    Detection,
    Env,
    ImportNote,
    Instructions,
    ItemRef,
    Kind,
    LeftOut,
    McpServer,
    Op,
    Owned,
    OwnedView,
    Paths,
    Scope,
    SkillRef,
    Unknown,
    Unsupported,
    VersionProbe,
    WantedLink,
)
from ._common import followed_skill_side, parse_version, whole_file_view


class ConfigUnreadable(ValueError):
    """A tool's config exists but cannot be understood; never overwritten."""


class ToolAdapter(ABC):
    """Base class for one AI coding tool."""

    #: Short stable id used on the command line and in the journal.
    mcp_atomic_replace: ClassVar[bool] = False
    mcp_disable_supported: ClassVar[bool] = False
    skill_disable_supported: ClassVar[bool] = False
    id: ClassVar[str]
    #: Human-readable name.
    label: ClassVar[str]
    #: Kinds this adapter can express. Everything else is planned as `Unsupported`.
    capabilities: ClassVar[frozenset[Kind]]

    override_env_names: ClassVar[tuple[str, ...]] = ()

    def session_context(self, event: Mapping[str, object], environ: Mapping[str, str]) -> bool:
        """Check a host event after the launcher established an interactive root terminal."""
        return False

    def render_notice(self, message: str) -> str:
        """Encode a single display-only message. Unverified adapters stay silent."""
        return ""

    # -- discovery ---------------------------------------------------------

    @abstractmethod
    def detect(self, env: Env) -> Detection:
        """Is the tool installed? Return its binary (and where it was found), config roots and
        warnings, per OS. Read-only: it never starts a program, so `version` stays None here;
        `detect.detect_all` reads it through `version_probe`."""

    def version_probe(self, env: Env, binary: Path) -> VersionProbe | None:
        """How to read this tool's version, given the binary `detect` found. Pure: it only
        DECLARES the command; it never runs it. `detect.detect_all` is the one place that does
        (docs/decisions/0014).

        Default: `<binary> --version`, read with the tolerant `parse_version`. An adapter
        overrides it when its tool prints more than a bare version (to say which number is the
        version), or returns None when reading the version would have a side effect.
        """
        return VersionProbe((str(binary), "--version"), parse_version)

    @abstractmethod
    def paths(self, env: Env, scope: Scope) -> Paths:
        """Where this tool keeps instructions, MCP, skills and settings for `scope`.

        Every path is derived from `env` (home, platform, environ); never from the real OS.
        """

    # -- reading (used by init, status and verification) -------------------

    @abstractmethod
    def read_instructions(self, env: Env, scope: Scope) -> Instructions | None:
        """The tool's current instructions file, or None."""

    @abstractmethod
    def read_mcp(self, env: Env, scope: Scope) -> dict[str, McpServer]:
        """The MCP servers currently configured in the tool, by name (the user's included)."""

    @abstractmethod
    def read_skills(self, env: Env, scope: Scope) -> list[SkillRef]:
        """The skills currently visible to the tool (the user's included)."""

    def snapshot_files(self, env: Env, scope: Scope = Scope.GLOBAL) -> tuple[Path, ...]:
        """Existing files of this tool to preserve in the safety snapshot before writes."""
        p = self.paths(env, scope)
        return tuple(path for path in (p.instructions, p.mcp, p.settings) if path is not None)

    def import_notes(self, env: Env, scope: Scope = Scope.GLOBAL) -> list[ImportNote]:
        """Notes about unimported secrets or settings in this tool's configuration."""
        return []

    def raw_member(
        self, env: Env, scope: Scope, kind: Kind, key: str
    ) -> bytes | None | Unknown:
        """One stored item exactly as the tool holds it, also one that `read_*` skips. Read-only.

        `None` only when the item is proven absent; `UNKNOWN` when it cannot be inspected (a file
        that does not parse, no permission). The bytes are private to the adapter and never shown.
        For a skill they are a cheap descriptor of the entry, not its content.

        Default: `UNKNOWN`. `status` then reports the tool per kind, from its plan and its reader
        problems, instead of per item (docs/decisions/0024).
        """
        return UNKNOWN

    def policy_structure(self, raw: bytes | None, name: str, *, writing: bool) -> bool:
        """Extra checks on the exact MCP storage snapshot, beyond raw_keys and raw_member."""
        return True

    def switch_only(self, env: Env, before: bytes, after: bytes, enabled: bool) -> bool:
        """Can this adapter prove that only its effective switch changes?"""
        return False

    def planned_member(
        self, env: Env, scope: Scope, name: str, ops: Sequence[Op]
    ) -> bytes | None | Unknown:
        """What `raw_member` returns for the MCP server `name` once `ops` have run. This adapter
        planned them from the files as they are now. Read-only, and nothing is run.

        `resolve` compares it with the present member to show every value that a step adds, changes
        or deletes, also those that `read_mcp` skips (docs/decisions/0026).

        Default: `UNKNOWN`. `resolve` then refuses the action, because it cannot be shown.
        """
        return UNKNOWN

    def raw_keys(self, env: Env, scope: Scope, kind: Kind) -> frozenset[str] | Unknown:
        """The keys of all stored items of one kind, also of those that `read_*` skips. Read-only.

        It holds every key that `read_*` returns, and `raw_member` never returns `None` for a key
        in it. What the tool itself would not take for an item (a plain file in the skills folder)
        is not in it. `UNKNOWN` when the place that holds the items cannot be inspected.

        Default: `UNKNOWN`. `status` then knows only the items that the readers, the shared config,
        the ledger or the plan name (docs/decisions/0037).
        """
        return UNKNOWN

    def owned_view(
        self,
        env: Env,
        scope: Scope,
        kind: Kind,
        key: str,
        *,
        member: bytes | None | Unknown,
        desired: str | McpServer | SkillRef | None,
    ) -> OwnedView:
        """Both sides of one item, projected on the fields this adapter owns. Read-only.

        `member` is what `raw_member` returned and `desired` the neutral value of this one item
        (`None`: not wanted here). Equal sides promise that the plan holds no op that changes the
        item's content, so an override uses the adapter's own planning rules. A value the tool
        cannot store at all projects to `None`.

        Default: instructions by their exact bytes. For the other kinds it can tell presence, but
        a wanted value stays `UNKNOWN`: it never claims that bytes it cannot read are equal.
        """
        if kind is Kind.INSTRUCTIONS:
            return whole_file_view(member, desired)
        wanted = None if desired is None else UNKNOWN
        return OwnedView(f"{self.id}/{kind.value}/presence/1", member, wanted)

    def local_view(
        self,
        env: Env,
        scope: Scope,
        kind: Kind,
        key: str,
        *,
        member: bytes | None | Unknown,
        basis: str,
    ) -> bytes | None | Unknown:
        """The local side of `member` by an earlier rule, named by its `basis`. Read-only.

        The engine asks when the rule that `owned_view` uses now is another one, to see whether the
        item is still as it was recorded (docs/decisions/0027). `UNKNOWN` for a rule this adapter
        does not know, and also when the item holds a value that only the present rule covers: that
        value was never recorded, so somebody else set it.

        Default: only a rule that `owned_view` uses for an item that nobody wants, and the first
        rules for linked skills. An adapter whose set of fields depends on the wanted value
        overrides it.
        """
        if member is None:
            return None  # absent is absent by every rule
        view = self.owned_view(env, scope, kind, key, member=member, desired=None)
        if view.basis == basis:
            return view.local
        folder = self.paths(env, scope).skills_dir if kind is Kind.SKILLS else None
        return UNKNOWN if folder is None else followed_skill_side(member, basis, folder / key)

    # -- planning (pure: no writes) ----------------------------------------

    @abstractmethod
    def plan_instructions(self, env: Env, scope: Scope, desired: str, owned: Owned) -> list[Op]:
        """Ops that make the tool's instructions match `desired`.

        `owned` is `frozenset({INSTRUCTIONS_KEY})` when the ledger says the file is ours, else
        empty. A file that exists, is not owned and differs from `desired` is a `Conflict`; so
        is a `desired` text over the tool's size limit (ADR 0003).
        """

    def instructions_refusal(self, text: str) -> str | None:
        """Why the tool cannot hold `text` as its instructions; None: it can. Pure.

        `resolve` asks every enabled tool, installed or not, before it changes the shared
        instructions (docs/decisions/0026). An adapter with a limit refuses the same text in
        `plan_instructions`.
        """
        return None

    @abstractmethod
    def plan_mcp(
        self, env: Env, scope: Scope, desired: Mapping[str, McpServer], owned: Owned
    ) -> list[Op]:
        """Ops that make the tool's MCP servers match `desired`, touching only `owned` entries.

        Owned names missing from `desired` are removed (`releases`). A desired name that exists,
        is not owned and differs is a `Conflict`.
        """

    @abstractmethod
    def plan_skills(
        self, env: Env, scope: Scope, desired: Sequence[SkillRef], owned: Owned
    ) -> list[Op]:
        """Ops that make the skills visible to the tool match `desired`.

        Owned skills missing from `desired` are withdrawn with `Link(target=None)`. A destination
        that exists and is not owned is a `Conflict` (ADR 0007).
        """

    def plan_skill_switches(
        self, env: Env, scope: Scope, disabled: Sequence[SkillRef], active: Sequence[SkillRef],
        owned: Owned, *, planned_targets: Mapping[str, Path], visibility: Mapping[str, bool],
    ) -> list[Op]:
        """Plan native settings. `visibility` includes linked skills outside the write scope."""
        return []

    def wanted_links(self, env: Env, scope: Scope, desired: Sequence[SkillRef]) -> list[WantedLink]:
        """The skill links this adapter wants to exist for `desired`, op or no op. Read-only.

        The engine uses it to keep a link that one tool withdraws while another tool still wants
        it, in a folder two tools share (docs/decisions/0012, 0027). A skill whose source folder is
        missing is listed too: the engine must not remove its link either. The default fits every
        adapter that links one folder per skill into `paths().skills_dir` (`plan_skill_links`); an
        adapter that places skills another way overrides it, or returns `[]` to say it shares
        nothing.
        """
        directory = self.paths(env, scope).skills_dir
        if Kind.SKILLS not in self.capabilities or directory is None:
            return []
        return [
            WantedLink(
                link=directory / skill.name,
                target=skill.path,
                ref=ItemRef(self.id, Kind.SKILLS, skill.name),
            )
            for skill in desired
            if skill.name
            and skill.name not in (".", "..")
            and not any(sep in skill.name for sep in "/\\")
        ]

    # -- optional kinds (later releases) -----------------------------------

    def plan_hooks(self, env: Env, scope: Scope, desired: object, owned: Owned) -> list[Op]:
        return [Unsupported(self.id, Kind.HOOKS, "hooks are not supported by this adapter yet")]

    def plan_permissions(self, env: Env, scope: Scope, desired: object, owned: Owned) -> list[Op]:
        return [
            Unsupported(
                self.id, Kind.PERMISSIONS, "permissions are not supported by this adapter yet"
            )
        ]

    def plan_memory(self, env: Env, scope: Scope, desired: object, owned: Owned) -> list[Op]:
        return [Unsupported(self.id, Kind.MEMORY, "memory is not supported by this adapter yet")]

    # -- round-trip normalization (used by the contract test and by `status`) ---

    def normalize_instructions(self, text: str) -> str:
        """What `read_instructions` returns after `desired` was written. Default: unchanged."""
        return text

    def normalize_mcp(
        self, servers: Mapping[str, McpServer], env: Env | None = None
    ) -> dict[str, McpServer]:
        """What `read_mcp` returns for these servers after they were written. A server that this
        tool cannot hold at all is not in the result.

        Default: unchanged. Override it for exactly the fields this tool cannot store (for
        example reset `startup_timeout_sec` to None). Anything the override does not list must
        survive a round trip. `env`, when given, lets a tool whose format depends on its
        existing global config file (for example an older layout) answer for that file.
        """
        return dict(servers)

    def mcp_stored_fields(self, server: McpServer, env: Env) -> frozenset[str]:
        """The `McpServer` fields this tool keeps for a server like `server` (http or stdio).

        `resolve` asks when a person takes the tool's version of a server into the shared config: a
        field that is not listed keeps its shared value, because the tool cannot say anything about
        it (docs/decisions/0026). It must fit `normalize_mcp`: a listed field survives a round trip.
        `env` is for a tool whose format depends on its existing config file.

        Default: empty, which means not known. That action is then not offered for the tool.
        """
        return frozenset()

    def mcp_left_out(self, env: Env, scope: Scope, name: str) -> LeftOut | None:
        """What the stored entry `name` holds and `read_mcp` does not carry over. Read-only.

        `resolve` asks when a person takes the tool's version into the shared config. It refuses a
        version that was not read whole (`unread`), and it names the settings that stay behind
        because only this tool knows them (`tool_only`) (docs/decisions/0026).

        Default: `None`, which means not known. That action is then not offered for the tool.
        """
        return None

    # -- documentation -----------------------------------------------------

    def notes(self) -> list[str]:
        """Known limits of this tool, shown by `status` (for example, no memory key)."""
        return []
