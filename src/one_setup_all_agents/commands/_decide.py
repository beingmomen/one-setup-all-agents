"""Turn the decisions of a person into one plan for `resolve` (docs/decisions/0026). Read-only.

`World` is one look at the shared config and all active tools. `World.batch` makes the plan for a
set of decisions, with a reason for every item that stands in the way. The same function answers
"could this action be chosen at all?" for a single decision, so what is offered and what is applied
cannot disagree. Nothing here writes.
"""

from __future__ import annotations

import json
import os
import unicodedata
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence, Set
from dataclasses import dataclass, field, replace
from functools import cached_property
from pathlib import Path

from .._core.comments import lost_comments
from .._core.mask import looks_like_credential, mask_name, printable
from .._core.secret_text import masked_lines, scan_text
from ..adapters._common import inspect_skill_dest, sha256_hex
from ..adapters.base import ConfigUnreadable, ToolAdapter
from ..config_source import (
    SKILLS_DIRNAME,
    ServerEntry,
    SourceConfig,
    SourceError,
    desired_all,
    desired_for,
    load_source,
    server_secret_problems,
)
from ..detect import mask_home
from ..drift import report, resolve, skill_tree, taken
from ..drift.classify import conflict_ref
from ..drift.model import Item, Recommendation, Record, State
from ..drift.resolve import (
    TAKES_LOCAL,
    Choice,
    Decision,
    Finding,
    Link,
    Refused,
    SecretWarning,
    Shared,
)
from ..drift.source_edit import (
    SourceChangedError,
    SourceEdit,
    SourceEditError,
    plan_skill_exclusions,
    plan_source_edit,
    plan_text_edit,
)
from ..engine import fsops, journal, preflight
from ..engine.clistep import CliObserver, fingerprint
from ..engine.errors import PlaceError, PlanError, StaleError
from ..engine.plan import (
    DISABLE_REASON,
    DesiredState,
    blocked_names,
    build_plan,
    link_consumers,
    merge_links,
    plan_items,
    wanted_items,
)
from ..model import (
    INSTRUCTIONS_KEY,
    UNKNOWN,
    Conflict,
    DeleteAuthority,
    Detection,
    EditFile,
    Env,
    ImportNote,
    ItemRef,
    ItemValue,
    Kind,
    McpServer,
    Observation,
    Op,
    Plan,
    RecordBaseline,
    RunCli,
    Scope,
    SkillRef,
    Transfer,
    Unknown,
    Unsupported,
    WantedLink,
)
from ..model import Link as LinkOp
from ..reader import ToolReading, read_tool
from . import _policy
from ._cli import cli_observer
from ._drift import ToolView, observe

NAME_IS_SECRET = (
    "its name looks like a secret, so it cannot go into the shared config; rename it in the tool"
)
NAME_IN_RECORD = (
    "its name looks like a secret, and the record of this run would keep it; delete the {what} "
    "by hand"
)
TURNED_OFF = (
    "it is turned off in the tool, and `resolve` cannot put a server that is turned off into the "
    "shared config yet"
)
ALREADY_SHARED = (
    "the shared config already has a server with this name, which is turned off there, is not "
    "meant for this tool, or cannot be written to it; change the shared config by hand"
)
NOT_EXACT = "the shared config cannot hold the version of the tool exactly, so nothing would match"
NOT_WRITTEN = "the tool cannot be brought into this state"
NOT_SHOWN = "all-agents cannot show exactly what would change in the tool, so it does not do it"
CANNOT_READ = "the file cannot be read"
_LONG_SCAN = 1024 * 1024  # bytes: a longer scan is announced

#: How a secret can get to a server, by the field that holds it now. A reference to a variable
#: works in `env` and `headers` only, so nowhere else may a text ask for one.
IN_ENV_VARS = (
    "take the value out, let the server read it from an environment variable, and list that "
    "variable in `env_vars` of the shared config"
)
IN_HEADERS = (
    "take the value out, and send it in a header that refers to an environment variable by its name"
)
ADVICE = {"url": IN_HEADERS, "header": IN_HEADERS}


@dataclass(frozen=True)
class Batch:
    """All that one confirmed run does, or what is in the way of it."""

    decisions: Mapping[ItemRef, Decision]
    blockers: Mapping[ItemRef | None, tuple[str, ...]]  # None: the batch as a whole
    plan: Plan = field(default_factory=Plan)
    source: SourceConfig | None = None  # the shared config after the run
    adopt: tuple[ItemRef, ...] = ()
    disown: tuple[ItemRef, ...] = ()
    grants: tuple[DeleteAuthority, ...] = ()
    settled: tuple[ItemRef, ...] = ()  # the items that must be equal on both sides afterwards
    #: The stored entries that a step changes, now and afterwards; for instructions the file of the
    #: tool. Private: only shown masked.
    stored: Mapping[ItemRef, tuple[bytes | None, bytes | None]] = field(
        default_factory=dict, repr=False
    )
    #: The stored entry of each version that goes into the shared config, as it was judged. Private.
    origins: Mapping[ItemRef, bytes | None | Unknown] = field(default_factory=dict, repr=False)
    #: The items of the other tools that this run changes too, each as it was when the tool was
    #: offered. Empty unless the person widened the scope (docs/decisions/0039). Private.
    spread_shown: Mapping[ItemRef, bytes | None] = field(default_factory=dict, repr=False)
    #: The settings of those versions that only their tool knows, so the shared config lacks them.
    stays_behind: Mapping[ItemRef, tuple[str, ...]] = field(default_factory=dict)
    lost_comments: tuple[str, ...] = ()  # of the shared config
    #: By tool: the comments that are lost in its own file.
    lost_in_tool: Mapping[str, tuple[str, ...]] = field(default_factory=dict)
    #: The file with the shared instructions, now and afterwards. Private: only shown masked.
    source_text: tuple[bytes | None, bytes] | None = field(default=None, repr=False)
    source_warnings: tuple[str, ...] = ()  # of the loader, about the new shared instructions
    #: Lines that look a little like secrets, of the text that goes into the shared config.
    secret_warnings: Mapping[ItemRef, tuple[SecretWarning, ...]] = field(default_factory=dict)
    #: The skill folders that go into the shared config, as they were read.
    imports: Mapping[ItemRef, skill_tree.Staged] = field(default_factory=dict, repr=False)
    #: Prospective sync evidence, including consumers outside the write scope.
    policy: Mapping[ItemRef, _policy.Effect] = field(default_factory=dict, repr=False)
    routes: Mapping = field(default_factory=dict, repr=False)
    #: Where the selected skills were shown, and which active tools read the same entry.
    skill_groups: Mapping[ItemRef, tuple[str, frozenset[str]]] = field(
        default_factory=dict, repr=False
    )
    #: The skills whose import failed its content check.
    refused_content: Set[ItemRef] = frozenset()


@dataclass(frozen=True)
class Spread:
    """Which other tools can get the chosen items in the same run as the selected tool
    (docs/decisions/0039). `batch(..., spread=...)` plans for every tool that it offers."""

    #: By tool: the chosen items of the selected tool that it can take.
    offered: Mapping[str, tuple[ItemRef, ...]] = field(default_factory=dict)
    #: By tool: the chosen items that it cannot take now, each with the reason.
    refused: Mapping[str, tuple[tuple[ItemRef, str], ...]] = field(default_factory=dict)
    #: Every item of an offered tool as it was when the tool was offered.
    shown: Mapping[ItemRef, Item] = field(default_factory=dict, repr=False)
    #: How many of the chosen items can reach another tool at all.
    spreadable: int = 0
    #: The tools with a conflict: `resolve` for that tool is the way to settle it.
    advised: frozenset[str] = frozenset()

    def only(self, tools: Collection[str]) -> Spread:
        """The scope that the person chose."""
        return Spread(
            {tool: refs for tool, refs in self.offered.items() if tool in tools},
            shown={ref: item for ref, item in self.shown.items() if ref.tool in tools},
        )


_NO_SPREAD = Spread()  # only the selected tool is written


@dataclass
class _Wishes:
    """What the decisions ask for, gathered kind by kind before anything is planned."""

    blockers: dict[ItemRef | None, list[str]] = field(default_factory=dict)
    entries: dict[str, ServerEntry | None] = field(default_factory=dict)  # for `mcp.jsonc`
    core: str | None = None  # the new shared instructions
    text: str | None = None  # the file they were taken from, in the form of the shared config
    #: The MCP items that may be written, and whether they must be there then.
    approved: dict[ItemRef, bool] = field(default_factory=dict)
    adopt: list[ItemRef] = field(default_factory=list)
    disown: list[ItemRef] = field(default_factory=list)
    grants: list[ItemRef] = field(default_factory=list)
    origins: dict[ItemRef, bytes | None | Unknown] = field(default_factory=dict)
    stays_behind: dict[ItemRef, tuple[str, ...]] = field(default_factory=dict)
    warnings: dict[ItemRef, tuple[SecretWarning, ...]] = field(default_factory=dict)
    #: The skills whose entry in the tool may be written, and whether it must be there then.
    skills: dict[ItemRef, bool] = field(default_factory=dict)
    imports: dict[ItemRef, skill_tree.Staged] = field(default_factory=dict)
    refused_content: set[ItemRef] = field(default_factory=set)


@dataclass(frozen=True)
class _Planned:
    """What one kind brings into the plan."""

    plan: Plan
    blockers: Mapping[ItemRef | None, Sequence[str]]
    adopt: tuple[ItemRef, ...] = ()
    settled: tuple[ItemRef, ...] = ()  # what the plan writes and must be equal afterwards
    stored: Mapping[ItemRef, tuple[bytes | None, bytes | None]] = field(default_factory=dict)
    lost_in_tool: tuple[str, ...] = ()
    deferred: bool = False  # preview MCP members only after their file is composed


@dataclass
class _Widened:
    """What the other tools of the scope bring into the plan."""

    parts: list[_Planned] = field(default_factory=list)
    adopt: list[ItemRef] = field(default_factory=list)
    disown: list[ItemRef] = field(default_factory=list)
    skills: list[tuple[World, Mapping[ItemRef, bool]]] = field(default_factory=list)

    def add(self, part: _Planned, refs: Iterable[ItemRef]) -> None:
        """A blocker of `part` that names no item is one of this tool."""
        blockers = dict(part.blockers)
        if reasons := blockers.pop(None, None):
            for ref in refs:
                blockers[ref] = [*blockers.get(ref, ()), *reasons]
        self.parts.append(replace(part, blockers=blockers))


@dataclass(frozen=True)
class World:
    env: Env
    adapters: Mapping[str, ToolAdapter]  # every known tool
    detections: Sequence[Detection]
    source: SourceConfig
    desired: Mapping[str, DesiredState]  # of every active tool
    views: Mapping[str, ToolView]  # the same tools
    tool: str  # the one tool that may be written
    items: Mapping[ItemRef, Item]  # its items
    notify: Callable[[str], None] | None = None  # says that something takes a while

    # -- small helpers -------------------------------------------------------------------------

    @property
    def adapter(self) -> ToolAdapter:
        return self.adapters[self.tool]

    @property
    def others(self) -> list[str]:
        return [tool for tool in self.views if tool != self.tool]

    @cached_property
    def _notes(self) -> dict[str, list[ImportNote]]:
        return {
            tool: view.adapter.import_notes(self.env, Scope.GLOBAL)
            for tool, view in self.views.items()
        }

    def server(self, tool: str, name: str) -> McpServer | None:
        """The server as `tool` holds it now."""
        return self.views[tool].reading.mcp.get(name)

    def as_held(self, tool: str, server: McpServer) -> McpServer | None:
        """`server` as `tool` would give it back; None when it cannot hold it."""
        return self.adapters[tool].normalize_mcp({server.name: server}, self.env).get(server.name)

    def look_at(self, tool: str, plan: Plan) -> World:
        """The same look with `tool` as the selected tool. `plan` is that of a plain `sync`."""
        seen = observe(self.env, [self.views[tool]], plan, unfinished=False)
        return replace(self, tool=tool, items={item.ref: item for item in seen.items})

    # -- what can be chosen --------------------------------------------------------------------

    def finding(self, record: Record, *, named=False) -> Finding:
        """`record` with the actions that work, each tried on its own."""
        offered = resolve.choices_for(record)
        refused, stays_behind, warnings = {}, (), ()
        for choice in offered:
            # the content of a skill is scanned only once it is chosen
            batch = self.batch({record.ref: self.decision(choice)}, scan=False)
            if batch.blockers:
                refused[choice] = tuple(r for reasons in batch.blockers.values() for r in reasons)
            stays_behind += batch.stays_behind.get(record.ref, ())
            warnings += batch.secret_warnings.get(record.ref, ())
        choices = tuple(choice for choice in offered if choice not in refused)
        policy = {}
        if (
            named
            and record.kind is Kind.MCP
            and record.ref in self.items
            and record.state is not State.UNREADABLE
        ):
            policy = _policy.options(self, record)
            choices += tuple(c for c in resolve.POLICY if c.value in policy.get("scopes", {}))
        is_text = record.kind is Kind.INSTRUCTIONS
        is_tried = record.kind is not Kind.MCP
        if is_tried and not choices and record.recommendation is Recommendation.RESOLVE:
            record = replace(record, recommendation=Recommendation.INSPECT)  # nothing works there
        is_skill = record.kind is Kind.SKILLS and record.ref is not None
        file = self.shown(self.skill_folder(record.tool) / record.ref.key) if is_skill else ""
        link = None
        if is_text:
            link = self.link_of_file(record.tool)
        elif is_skill:
            link = self._skill_link(record.tool, record.ref.key)
        return Finding(
            record,
            choices=choices,
            policy=policy,
            refused=refused,
            blockers=() if offered or choices else resolve.why_no_choice(record, file),
            stays_behind=stays_behind,
            shared=self._shared(record),
            secret_warnings=warnings,
            link=link,
        )

    def _shared(self, record: Record) -> Shared:
        if record.state is not State.LOCAL_ONLY or record.ref is None:
            return Shared.NO
        if record.kind is Kind.SKILLS:
            names = {skill.name for skill in self.source.skills}
            return Shared.NOT_HERE if record.ref.key in names else Shared.NO
        if record.kind is not Kind.MCP:
            return Shared.NO
        name = record.ref.key
        wanted = self.desired[self.tool].mcp.get(name)
        if wanted is not None and wanted.enabled:
            return Shared.NOT_STORABLE
        return Shared.NOT_HERE if name in self.source.servers else Shared.NO

    def decision(self, choice: Choice, origin: str | None = None) -> Decision:
        return Decision(choice, (origin or self.tool) if choice in TAKES_LOCAL else None)

    def variants(self, ref: ItemRef) -> list[str]:
        """The other active tools that hold a version of this item which is neither the one of the
        selected tool nor the shared one."""
        if ref.kind is Kind.INSTRUCTIONS:
            return self._text_variants()
        if ref.kind is Kind.SKILLS:
            return []  # a skill folder is taken from the selected tool
        mine, found = self.server(self.tool, ref.key), []
        for tool in self.others:
            theirs, view = self.server(tool, ref.key), self.views[tool]
            if theirs is None or mine is None or ref.key in view.excluded.get(Kind.MCP, ()):
                continue
            if ref.key in blocked_names(view.adapter, view.desired):
                continue
            shared = view.wanted(Kind.MCP).get(ref.key)
            intended = self.desired[self.tool].mcp.get(ref.key)
            projected = mine
            if shared and intended and mine.enabled == intended.enabled:
                projected = replace(mine, enabled=shared.enabled)
            held = self.as_held(tool, theirs)
            if held is None:  # written by hand in a way that all-agents never writes there
                continue
            if resolve.differs(self.as_held(tool, projected), held) and (
                shared is None or resolve.differs(self.as_held(tool, shared), held)
            ):
                found.append(tool)
        return found

    def _text_variants(self) -> list[str]:
        shared = self.source.instructions_core
        known = (self.core_of(self.tool), shared and shared.rstrip("\n") + "\n")
        found = ((tool, self.core_of(tool)) for tool in self.others)
        return [tool for tool, core in found if core is not None and core not in known]

    def core_of(self, tool: str) -> str | None:
        """What the file of `tool` would give all tools; None: it has none, or it cannot be told."""
        try:
            return self._shared_text(tool, self._member(_instructions(tool)))[1]
        except Refused:
            return None

    # -- the version of a tool as the shared instructions --------------------------------------

    def file_of(self, tool: str) -> str:
        """The instructions file of `tool`, masked, for a person."""
        path = self.adapters[tool].paths(self.env, Scope.GLOBAL).instructions
        return report.shown_path(mask_home(str(path), self.env))

    def link_of_file(self, tool: str) -> Link | None:
        """Which other files a write to the instructions file of `tool` reaches: it can be a link,
        or be in a linked folder, and other tools can have the same file."""
        files = {
            name: adapter.paths(self.env, Scope.GLOBAL).instructions
            for name, adapter in self.adapters.items()
        }
        file = files.pop(tool)
        readers = tuple(
            (name, self.adapters[name].label)
            for name, other in files.items()
            if fsops.same_target(other, file)
        )
        real = None
        if any(fsops.link_kind(path) in ("symlink", "junction") for path in (file, file.parent)):
            real = self._real(file)
        return Link(self.file_of(tool), real, readers) if real or readers else None

    def _shared_text(self, tool: str, raw: bytes | None | Unknown) -> tuple[str, str]:
        """`(the file of `tool` in the form of the shared config, the part that all tools get)`."""
        if not isinstance(raw, bytes):
            raise Refused(CANNOT_READ)
        file = self.file_of(tool)
        text, _changes = resolve.normalized(raw, file)
        label = self.adapters[tool].label
        appendix = self.source.appendices.get(tool)
        return text, resolve.shared_core(text, appendix, file=file, tool=tool, label=label)

    def _instructions_part(self, ref: ItemRef, decision: Decision, wishes: _Wishes) -> None:
        if decision.choice not in TAKES_LOCAL:
            return  # `apply-shared` needs nothing from the shared config
        origin = decision.origin
        theirs = replace(ref, tool=origin)
        raw = wishes.origins[theirs] = self._member(theirs)
        try:
            text, core = self._shared_text(origin, raw)
        except Refused as exc:
            wishes.blockers[ref] = [str(exc)]
            return
        if origin != self.tool and raw != text.encode("utf-8"):  # nothing writes that tool
            wishes.blockers[ref] = [resolve.VARIANT_NOT_EXACT.format(tool=origin)]
            return
        if decision.choice is Choice.IMPORT and self.source.instructions_core is not None:
            raise PlanError(f"the shared config changed; {preflight.AGAIN}")
        # before the scan, which takes long for a long text
        if too_long := self._size_problems(replace(self.source, instructions_core=core)):
            wishes.blockers[ref] = too_long
            return
        hits, file = scan_text(core), self.file_of(origin)
        secrets = [
            resolve.SECRET.format(n=hit.line, file=file, what=resolve.SECRET_KINDS[hit.kind])
            for hit in hits
            if hit.certain
        ]
        if secrets:
            wishes.blockers[ref] = secrets
            return
        wishes.core, wishes.text = core, text
        lines = masked_lines(core.split("\n"))
        wishes.warnings[ref] = tuple(
            SecretWarning(file, hit.line, lines[hit.line - 1]) for hit in hits
        )

    def _size_problems(self, source: SourceConfig) -> list[str]:
        """Which enabled tools, installed or not, could not hold the shared instructions."""
        found = []
        for tool, settings in source.tools.items():
            if settings.enabled:
                adapter = self.adapters[tool]
                why = adapter.instructions_refusal(desired_for(source, tool).instructions)
                if why is not None:
                    found.append(resolve.TOO_LONG.format(label=adapter.label, reason=why))
        return found

    def _text_problems(
        self, decision: Decision, source: SourceConfig, wishes: _Wishes
    ) -> list[str]:
        """Why the new shared instructions cannot be used; nothing for `apply-shared`."""
        if decision.choice not in TAKES_LOCAL:
            return []
        if desired_for(source, decision.origin).instructions != wishes.text:
            return [NOT_EXACT]  # the tool it comes from would not be equal afterwards
        return []

    def _file_problems(self, source: SourceConfig) -> list[str]:
        """Why the file of the selected tool cannot get the instructions of `source`: it leads into
        the shared config, or a tool with the same file needs another text."""
        file = self.adapter.paths(self.env, Scope.GLOBAL).instructions
        folder = fsops.entry_key(os.path.realpath(self.env.config_dir)) + os.sep
        if fsops.entry_key(os.path.realpath(file)).startswith(folder):
            return [resolve.INTO_SHARED.format(file=self.file_of(self.tool))]
        link, found = self.link_of_file(self.tool), []
        wanted = desired_for(source, self.tool).instructions
        for tool, label in () if link is None else link.readers:
            if tool in self.views and desired_for(source, tool).instructions != wanted:
                names = [
                    resolve.appendix_name(one)
                    for one in (self.tool, tool)
                    if resolve.appendix_part(source.appendices.get(one))
                ]
                found.append(
                    resolve.SHARED_FILE.format(label=label, appendices=", ".join(names))
                )
        return found

    def _plan_text(
        self, ref: ItemRef, decision: Decision, desired: DesiredState, wishes: _Wishes
    ) -> _Planned:
        """The file of the selected tool with the shared instructions. It is written by the plan
        of its adapter, or adopted when it holds them already."""
        item, wanted = self.items[ref], desired.instructions
        if wanted is None:
            raise PlanError(f"the shared config changed; {preflight.AGAIN}")
        plan = plan_items(
            self.env,
            self.adapter,
            Kind.INSTRUCTIONS,
            DesiredState(instructions=wanted),
            [ref.key],
            {ref: Observation(item.member, item.view)},
        )
        reasons = [conflict.reason for conflict in plan.conflicts]
        if decision.origin not in (None, self.tool):
            # what stands in the way of taking it there stands in the way from here too
            theirs = self.adapters[decision.origin].plan_instructions(
                self.env, Scope.GLOBAL, wishes.text, frozenset({INSTRUCTIONS_KEY})
            )
            reasons += [op.reason for op in theirs if isinstance(op, Conflict)]
        writes = [op for op in plan.executable if ref in op.claims]
        is_equal = item.member == wanted.encode("utf-8")
        if not reasons and is_equal and plan.executable:
            reasons = [NOT_EXACT]
        elif not reasons and not is_equal and not writes:
            reasons = [NOT_WRITTEN]
        if reasons:
            return _Planned(plan, {ref: reasons})
        if is_equal:
            return _Planned(plan, {}, adopt=(ref,))
        after = writes[0].transform(item.member or b"")
        return _Planned(plan, {}, settled=(ref,), stored={ref: (item.member, after)})

    # -- the version of a tool as an entry of the shared config --------------------------------

    def _shared_entry(self, name: str, decision: Decision) -> tuple[ServerEntry, tuple[str, ...]]:
        """The new shared entry, and the names of what stays behind in the tool. `Refused` when it
        would lose something else or hold a secret."""
        tool = decision.origin
        if looks_like_credential(name) or mask_name(name) != name:
            raise Refused(NAME_IS_SECRET)
        server = self.server(tool, name)
        if server is None:
            raise Refused("the entry in the tool cannot be read as an MCP server")
        notes = [n for n in self._notes[tool] if n.server == name and not n.server_hidden]
        if notes:
            raise Refused(_why_not(notes))
        left_out = self.adapters[tool].mcp_left_out(self.env, Scope.GLOBAL, name)
        if left_out is None:
            raise Refused(resolve.NOT_KNOWN)
        if left_out.unread:
            raise Refused(
                f"its {', '.join(left_out.unread)} cannot be carried over exactly, so the shared "
                "config would not get the whole version; change the shared config by hand"
            )
        limits = resolve.limits_of(left_out.tool_only, left_out.off, left_out.empty)
        if limits:
            raise Refused(
                f"{', '.join(limits)} may limit what the server can do. The shared config cannot "
                "hold that, so other tools would get the server without the limit; change the "
                "shared config by hand if you want that"
            )
        shared = self.source.servers.get(name)
        _refuse_secrets(server, shared and shared.server)
        if decision.choice is Choice.IMPORT:
            if shared is not None:
                raise Refused(ALREADY_SHARED)
            if not server.enabled:
                raise Refused(TURNED_OFF)
            entry = ServerEntry(resolve.in_source_form(server))
        else:
            merged = resolve.promoted(
                self.desired[tool].mcp.get(name, shared.server),
                server,
                lambda s: self.adapters[tool].mcp_stored_fields(s, self.env),
                lambda s: self.as_held(tool, s),
            )
            entry = replace(shared, server=replace(merged, enabled=shared.server.enabled))
        references = resolve.with_references(entry.server, shared and shared.server)
        if references:
            raise Refused(
                f"{', '.join(references)} holds a reference in the way of one tool (such as "
                "${NAME}), and the other tools would take it as plain text. If the value is no "
                f"secret, write it there itself. If it is one, {_advice(references)}"
            )
        return entry, left_out.tool_only

    def _agrees(self, tool: str, name: str, server: McpServer | None) -> bool:
        """Would the item of `tool`, left as it is, equal the new shared `server`?"""
        adapter, scope = self.adapters[tool], Scope.GLOBAL
        member = adapter.raw_member(self.env, scope, Kind.MCP, name)
        view = adapter.owned_view(self.env, scope, Kind.MCP, name, member=member, desired=server)
        return view.agrees

    # -- removing a server for every tool ------------------------------------------------------

    def _inventory_problems(self, name: str, readings: Mapping[str, ToolReading]) -> list[str]:
        """Why it cannot be told who uses the shared server. Every active tool must be readable."""
        problems = []
        for tool, view in self.views.items():
            label = view.adapter.label
            if readings[tool].problems:
                kinds = ", ".join(sorted({p.kind.value for p in readings[tool].problems}))
                problems.append(f"the {kinds} of {label} cannot be read")
                continue
            member = view.adapter.raw_member(self.env, Scope.GLOBAL, Kind.MCP, name)
            keys = view.adapter.raw_keys(self.env, Scope.GLOBAL, Kind.MCP)
            if member is UNKNOWN or keys is UNKNOWN or (name in keys) != (member is not None):
                problems.append(f"it cannot be told whether {label} has this server")
            elif any(key != name and key.casefold() == name.casefold() for key in keys):
                problems.append(
                    f"{label} has a server whose name differs only in upper or lower case, so it "
                    "is not clear which one is meant"
                )
        return problems

    # -- skills --------------------------------------------------------------------------------

    def shown(self, path: str | Path) -> str:
        """A path, masked, for a person."""
        return printable(report.shown_path(mask_home(str(path), self.env)))

    def skill_folder(self, tool: str) -> Path:
        return self.adapters[tool].paths(self.env, Scope.GLOBAL).skills_dir

    def _readers(self, tool: str, name: str) -> tuple[tuple[str, str], ...]:
        """`(tool, label)` of the other installed tools that read the same skill entry."""
        folder = self.skill_folder(tool)
        if folder is None:
            return ()
        here = fsops.entry_key(folder / name)
        installed = {d.tool for d in self.detections if d.installed}
        return tuple(
            (other, adapter.label)
            for other, adapter in self.adapters.items()
            if other != tool and other in installed
            if (other_folder := self.skill_folder(other)) is not None
            if fsops.entry_key(other_folder / name) == here
        )

    def _skill_group(self, ref: ItemRef, skill: SkillRef | None = None) -> frozenset[str]:
        """Active tools that link the same entry. A manifest is not a link consumer."""
        if skill is None:
            skill = next((skill for skill in self.source.skills if skill.name == ref.key), None)
        if skill is None:
            return frozenset()
        own = self.adapters[ref.tool].wanted_links(self.env, Scope.GLOBAL, [skill])
        if not own:
            return frozenset()
        place = fsops.entry_key(own[0].link)
        return frozenset(
            tool for tool, view in self.views.items()
            if any(
                fsops.entry_key(want.link) == place
                for want in view.adapter.wanted_links(self.env, Scope.GLOBAL, [skill])
            )
        )

    def _skill_link(self, tool: str, name: str) -> Link | None:
        folder = self.skill_folder(tool)
        entry, readers = folder / name, self._readers(tool, name)
        is_entry = fsops.link_kind(entry) in ("symlink", "junction")
        real = None
        if is_entry or any(
            fsops.link_kind(path) in ("symlink", "junction") for path in (folder, folder.parent)
        ):
            real = self._real(entry)
        if not real and not readers:
            return None
        return Link(self.shown(entry), real, readers, is_entry)

    def _real(self, path: Path) -> str:
        """Where `path` leads, masked."""
        real, home = os.path.realpath(path), os.path.realpath(self.env.home)
        if real.startswith(home + os.sep):  # the home folder can be behind a link itself
            real = "~" + real[len(home) :]
        return self.shown(real)

    def skill_source(self, ref: ItemRef, member: bytes | None | Unknown) -> Path:
        """The folder that a tool reads a skill from. `Refused` when there is more than one."""
        folder = self.skill_folder(ref.tool)
        listed = _listing(member)
        if listed is None:
            return folder / ref.key
        found = [folder / ref.key] if listed["native"] is not None else []
        for entry in listed["entries"]:
            path = folder.parent / entry["path"]  # a relative path counts from the manifest
            found.append(path if path.name == ref.key else path / ref.key)
        places = {fsops.resolved(path): path for path in found}
        if len(places) != 1:
            label = self.adapters[ref.tool].label
            paths = ", ".join(self.shown(path) for path in places.values())
            raise Refused(resolve.SKILL_MANY.format(label=label, paths=paths))
        return next(iter(places.values()))

    @cached_property
    def _scans(self) -> dict[str, tuple[tuple[str, ...], tuple[SecretWarning, ...]]]:
        return {}  # by the digest of a skill folder: a batch is planned more than once

    def _scan(
        self, name: str, staged: skill_tree.Staged
    ) -> tuple[tuple[str, ...], tuple[SecretWarning, ...]]:
        if staged.digest not in self._scans:
            if staged.total > _LONG_SCAN and self.notify is not None:
                self.notify(f"Checking the files of skill {printable(name)} for secrets ...")
            self._scans[staged.digest] = skill_tree.scanned(staged.files)
        return self._scans[staged.digest]

    def _skills_part(
        self, ref: ItemRef, decision: Decision, wishes: _Wishes, *, scan: bool
    ) -> None:
        if decision.choice is Choice.EXCLUDE_SKILL_GROUP:
            return  # planned as a shared policy change, with each tool's normal ownership guards
        if decision.choice is Choice.IMPORT:
            self._import_skill(ref, decision, wishes, scan=scan)
            return
        wishes.skills[ref] = decision.choice is not Choice.DELETE_LOCAL
        if reason := self._entry_problem(ref, decision.choice):
            wishes.blockers[ref] = [reason]
        elif decision.choice is Choice.DELETE_LOCAL and not self.items[ref].owned:
            wishes.grants.append(ref)
            if mask_name(ref.key) != ref.key:
                wishes.blockers[ref] = [NAME_IN_RECORD.format(what="skill")]

    def _entry_problem(self, ref: ItemRef, choice: Choice) -> str | None:
        """Why the entry of the selected tool stands in the way, before a planner is asked."""
        folder = self.skill_folder(ref.tool)
        entry = folder / ref.key
        path = self.shown(entry)
        if _inside(folder, self.env.config_dir):
            return resolve.SKILL_INTO_SHARED.format(path=path)
        if choice is Choice.INSTALL:
            return None
        listed = _listing(self.items[ref].member)
        if listed is not None:  # a manifest: its planner says why it cannot be written
            if choice is not Choice.DELETE_LOCAL:
                return None
            if native := listed["native"]:
                plain = native["kind"] == "dir"
                reason = resolve.SKILL_PLAIN_FOLDER if plain else resolve.SKILL_NATIVE
                return reason.format(path=path, label=self.adapters[ref.tool].label)
            for other in listed["entries"]:
                if set(other) != {"path"} or Path(other["path"]).name != ref.key:
                    where = self.shown(folder.parent / other["path"])
                    return resolve.SKILL_USER_ENTRY.format(path=where)
            return None
        state = inspect_skill_dest(entry)
        if state.kind == "dir":
            return resolve.SKILL_PLAIN_FOLDER.format(path=path)
        if state.edited:
            return resolve.SKILL_EDITED_COPY.format(path=path)
        if choice is Choice.DELETE_LOCAL and (why := fsops.recreate_problem(entry)):
            return resolve.SKILL_NOT_RESTORABLE.format(path=path, why=why)
        return None

    def _import_skill(
        self, ref: ItemRef, decision: Decision, wishes: _Wishes, *, scan: bool
    ) -> None:
        """The folder of the tool, read once, as new files of the shared config."""
        theirs, name = replace(ref, tool=decision.origin), ref.key
        member = wishes.origins[theirs] = self._member(theirs)
        if looks_like_credential(name) or mask_name(name) != name:
            wishes.blockers[ref] = [NAME_IS_SECRET]
            return
        others = [SkillRef(one.key, self._new_skill(one.key)) for one in wishes.imports]
        source = replace(self.source, skills=(*self.source.skills, *others))
        if problem := skill_tree.destination_problem(self.env, source, name):
            wishes.blockers[ref] = [problem]
            return
        try:
            folder = self._origin_folder(theirs, member)
            if not scan:  # only listed: nothing is opened
                skill_tree.inspect(folder, self.shown(folder))
                return
            staged = skill_tree.stage(folder, self.shown(folder), scan=False)
        except resolve.Changed as exc:
            # the next read can go well: `import` stays, and a chosen one reads the folder again
            if scan:
                wishes.blockers[ref] = [str(exc)]
            return
        except Refused as exc:
            wishes.blockers[ref] = [str(exc)]
            if scan:
                wishes.refused_content.add(ref)
            return
        reasons, warnings = self._scan(name, staged)
        if reasons:
            wishes.blockers[ref] = list(reasons)
            wishes.refused_content.add(ref)
            return
        wishes.warnings[ref] = warnings
        wishes.imports[ref] = staged

    def _new_skill(self, name: str) -> Path:
        return self.env.config_dir / SKILLS_DIRNAME / name

    def _origin_folder(self, ref: ItemRef, member: bytes | None | Unknown) -> Path:
        """The folder that an `import` copies."""
        folder = self.skill_source(ref, member)
        if _inside(folder, self.env.config_dir):
            raise Refused(resolve.SKILL_INTO_SHARED.format(path=self.shown(folder)))
        return folder

    def _plan_skills(
        self,
        decisions: Mapping[ItemRef, Decision],
        desired: Mapping[str, DesiredState],
        wishes: _Wishes,
        others: Sequence[tuple[World, Mapping[ItemRef, bool]]] = (),
    ) -> _Planned:
        """The entries of the selected tool, and of the `others` in the scope. One entry can be the
        skill of two tools, so all of them are merged at once, with what all active tools want
        there (docs/decisions/0027)."""
        plans = [self._entry_plan(wishes.skills, decisions, desired[self.tool])]
        plans += [world._entry_plan(there, there, desired[world.tool]) for world, there in others]
        approved = dict(wishes.skills)
        for _world, there in others:
            approved.update(there)
        active = [view.adapter for view in self.views.values()]
        shared = {skill.name: skill for state in desired.values() for skill in state.skills or ()}
        groups = {ref: self._skill_group(ref, shared.get(ref.key)) for ref in approved}
        wants = link_consumers(self.env, active, desired)
        # only those at the names in question: each one costs a look at the disk
        names = {_folded(ref.key) for ref in approved}
        consumers = [want for want in wants if _folded(want.link.name) in names]
        ops = [op for plan in plans for op in plan.ops]
        # all of `wants`, as the check under the lock reads them: an entry of another name can lead
        # through one of these
        writable = {self.tool, *(world.tool for world, _there in others)}
        merged = merge_links(ops, wants, plans[0].owned, {}, repairable=writable)
        switches = [
            build_plan(
                self.env, [adapter], desired, kinds=(Kind.SKILL_SWITCHES,),
                consumers=active, skill_keys=names, skill_ops=merged,
            )
            for adapter in active if adapter.skill_disable_supported
            if (names := {ref.key for ref, tools in groups.items() if adapter.id in tools})
        ]
        plans += switches
        plan = replace(
            plans[0],
            ops=[*merged, *(op for one in switches for op in one.ops)],
            observed={ref: found for one in plans for ref, found in one.observed.items()},
            wanted={ref: skill for one in switches for ref, skill in one.wanted.items()},
        )
        blockers = _in_the_way(plan, approved)
        for ref in wishes.grants:
            if ref.kind is Kind.SKILLS and (reason := self._used_elsewhere(ref, consumers, plan)):
                blockers[ref] = [reason]
        for op in plan.executable:
            if isinstance(op, EditFile) and _inside(op.path, self.env.config_dir):
                blockers[None] = [resolve.SKILL_INTO_SHARED.format(path=self.shown(op.path))]
        kept = {ref for op in plan.ops if isinstance(op, Transfer) for ref in op.releases}
        return _Planned(plan, blockers, settled=tuple(r for r in approved if r not in kept))

    def _exclude_skill_group(
        self,
        groups: Mapping[ItemRef, frozenset[str]],
        desired: Mapping[str, DesiredState],
    ) -> _Planned:
        """Withdraw each group's links with the same guards as a plain sync."""
        active = [view.adapter for view in self.views.values()]
        members = set().union(*groups.values())
        plan = build_plan(
            self.env,
            [self.adapters[tool] for tool in sorted(members)],
            desired,
            kinds=(Kind.SKILLS,),
            consumers=active,
            skill_keys={ref.key for ref in groups},
        )
        removed = {
            fsops.entry_key(op.link) for op in plan.executable
            if isinstance(op, LinkOp) and op.target is None
        }
        blockers = {}
        for ref in groups:
            entry = self.skill_folder(ref.tool) / ref.key
            if not _inside(entry.parent, self.env.config_dir) and (
                not os.path.lexists(entry) or fsops.entry_key(entry) in removed
            ):
                continue
            blockers[ref] = [
                c.reason for c in plan.conflicts if c.kind is Kind.SKILLS and c.key == ref.key
            ] or ["the shared entry cannot be safely removed"]
        for c in plan.conflicts:
            blockers.setdefault(None, []).append(c.reason)
        for op in plan.executable:
            if isinstance(op, EditFile) and _inside(op.path, self.env.config_dir):
                blockers.setdefault(None, []).append(
                    resolve.SKILL_INTO_SHARED.format(path=self.shown(op.path))
                )
        settled = tuple(
            replace(ref, tool=tool) for ref, tools in groups.items() for tool in sorted(tools)
        )
        return _Planned(plan, blockers, settled=settled)

    def _entry_plan(
        self,
        approved: Mapping[ItemRef, bool],
        refs: Iterable[ItemRef],
        desired: DesiredState,
    ) -> Plan:
        """The plan of the adapter of this tool alone for its entries; `refs` were shown."""
        shown = {ref: Observation(self.items[ref].member, self.items[ref].view) for ref in refs}
        wanted = {skill.name: skill for skill in desired.skills}
        if any(there and ref.key not in wanted for ref, there in approved.items()):
            raise PlanError(f"the shared config changed; {preflight.AGAIN}")
        return plan_items(
            self.env,
            self.adapter,
            Kind.SKILLS,
            DesiredState(skills=tuple(wanted[r.key] for r, there in approved.items() if there)),
            [ref.key for ref in approved],
            shown,
        )

    def _used_elsewhere(
        self, ref: ItemRef, consumers: Sequence[WantedLink], plan: Plan
    ) -> str | None:
        """Why the unowned entry of `ref` is not deleted: another tool wants it or owns it."""
        entry = self.skill_folder(ref.tool) / ref.key
        place, path = fsops.entry_key(entry), self.shown(entry)
        wanting = {
            want.ref.tool
            for want in consumers
            if want.ref.tool != ref.tool and fsops.entry_key(want.link) == place
        }
        if wanting:
            labels = [self.adapters[tool].label for tool in sorted(wanting)]
            return resolve.about_tools(resolve.SKILL_WANTED, labels, path=path)
        removal = LinkOp(entry, None, "withdraw skill", releases=(ref,))
        found = preflight.owners(removal, plan.owned, cli_observer(self.env))
        if owning := sorted({one.tool for one in found} - {ref.tool}):
            labels = [self.adapters[tool].label for tool in owning]
            return resolve.about_tools(
                resolve.SKILL_OWNED_BY_OTHER, labels, path=path, tool=owning[0]
            )
        return None

    def skill_notes(
        self, ref: ItemRef, decision: Decision, plan: Plan, now: Collection[str] = ()
    ) -> tuple[str, ...]:
        """What a person must know besides the change: who else reads the entry, and that an
        import leaves the folder of the tool as it is. `now` are the other tools that change in
        this run: they are not said to get the skill later."""
        entry = self.skill_folder(ref.tool) / ref.key
        if decision.choice is Choice.IMPORT:
            folder = self.skill_source(ref, self._member(ref))
            marker = fsops.read_marker(folder) if fsops.link_kind(folder) == "dir" else None
            new = self._new_skill(ref.key)
            if self.items[ref].owned and marker and fsops.same_target(marker["source"], new):
                return ()  # the copy that `sync` made: the next one links the shared skill there
            label = self.adapters[ref.tool].label
            return (resolve.KEEPS_FOLDER.format(label=label, path=self.shown(folder)),)
        readers = self._readers(ref.tool, ref.key)
        removals = [
            op for op in plan.executable if isinstance(op, LinkOp) and op.target is None
            and fsops.entry_key(op.link) == fsops.entry_key(entry)
        ]
        writes = [op for op in plan.executable if isinstance(op, LinkOp) and ref in op.claims]
        notes = []
        for op in plan.executable:
            if not isinstance(op, EditFile):
                continue
            for refs, effect in (
                (op.claims, "will be disabled by a setting in"),
                (op.releases, "will lose the managed disable setting in"),
            ):
                for switch in refs:
                    if switch.kind is Kind.SKILL_SWITCHES and switch.key == ref.key:
                        label = self.adapters[switch.tool].label
                        notes.append(f"The skill in {label} {effect} {self.shown(op.path)}.")
        if not removals:
            readers = tuple(
                one for one in readers if one[0] not in now
                and not (
                    one[0] in self.views and self.adapters[one[0]].skill_disable_supported
                    and ref.key in self.views[one[0]].excluded[Kind.SKILLS]
                )
            )
        if not readers or not (removals or writes):
            return tuple(notes)
        text = resolve.SAME_ENTRY_LOSE if removals else resolve.SAME_ENTRY_GET
        labels = [label for _tool, label in readers]
        return (*notes, resolve.about_tools(text, labels, path=self.shown(entry)))

    # -- the plan ------------------------------------------------------------------------------

    def batch(
        self,
        decisions: Mapping[ItemRef, Decision],
        *,
        scan: bool = True,
        spread: Spread = _NO_SPREAD,
    ) -> Batch:
        """The plan for `decisions`. `PlanError` when an item is not as it was shown. Without
        `scan` no file of a skill is opened and nothing of it is planned: that only tells whether
        an `import` can be offered. `spread` adds the other tools that get the same items."""
        wishes = _Wishes()
        for ref, decision in decisions.items():
            if ref.kind is Kind.SKILLS:
                self._skills_part(ref, decision, wishes, scan=scan)
            elif ref.kind is Kind.INSTRUCTIONS:
                self._instructions_part(ref, decision, wishes)
            else:
                self._mcp_part(ref, decision, wishes)
        if wishes.blockers:
            return Batch(
                decisions, _frozen(wishes.blockers), refused_content=wishes.refused_content
            )
        return replace(
            self._planned(decisions, wishes, spread),
            origins=wishes.origins,
            stays_behind=wishes.stays_behind,
            secret_warnings=wishes.warnings,
            imports=wishes.imports,
        )

    def _mcp_part(self, ref: ItemRef, decision: Decision, wishes: _Wishes) -> None:
        if decision.choice in resolve.POLICY:
            try:
                wishes.entries[ref.key] = _policy.candidate(self, ref, decision)
            except Refused as exc:
                wishes.blockers[ref] = [str(exc)]
            return
        for tool in {ref.tool, decision.origin or ref.tool}:
            if ref.key in blocked_names(self.adapters[tool], self.desired[tool]):
                wishes.blockers[ref] = [DISABLE_REASON]
                return
        item, choice = self.items[ref], decision.choice
        if choice in TAKES_LOCAL:
            theirs = replace(ref, tool=decision.origin)
            wishes.origins[theirs] = self._member(theirs)
            try:
                wishes.entries[ref.key], wishes.stays_behind[ref] = self._shared_entry(
                    ref.key, decision
                )
            except Refused as exc:
                wishes.blockers[ref] = [str(exc)]
            if decision.origin == self.tool:
                wishes.adopt.append(ref)  # the tool has it already; only the shared config changes
            else:
                wishes.approved[ref] = True
        elif choice is Choice.REMOVE_SHARED:
            readings = {tool: view.reading for tool, view in self.views.items()}
            problems = self._inventory_problems(ref.key, readings)
            if problems:
                wishes.blockers[ref] = problems
            wishes.entries[ref.key] = None
            if item.owned and item.member is None:
                wishes.disown.append(ref)
            elif item.owned:
                wishes.approved[ref] = False
        else:
            wishes.approved[ref] = (
                item.view.desired is not None and choice is not Choice.DELETE_LOCAL
            )
            if choice is Choice.DELETE_LOCAL:
                wishes.grants.append(ref)
                if mask_name(ref.key) != ref.key:
                    wishes.blockers[ref] = [NAME_IN_RECORD.format(what="server")]

    def _why_inexact(self, ref: ItemRef, desired: Mapping[str, DesiredState]) -> str:
        if ref.key in blocked_names(self.adapters[ref.tool], desired[ref.tool]):
            return DISABLE_REASON
        wanted = desired[ref.tool].mcp.get(ref.key)
        gap = "" if wanted is None else self._gap(ref, wanted)
        return f"{NOT_EXACT}: {gap}" if gap else NOT_EXACT

    def check_version(self, batch: Batch) -> None:
        """Reject a changed MCP origin before rebuilding the chosen batch."""
        for ref, shown in batch.origins.items():
            adapter = self.adapters[ref.tool]
            if adapter.raw_member(self.env, Scope.GLOBAL, ref.kind, ref.key) != shown:
                raise PlanError(f"an item of {ref.tool} changed; {preflight.AGAIN}")

    def _member(self, ref: ItemRef) -> bytes | None | Unknown:
        """The stored entry of `ref`, for the selected tool as it was shown."""
        if ref in self.items:
            return self.items[ref].member
        return self.adapters[ref.tool].raw_member(self.env, Scope.GLOBAL, ref.kind, ref.key)

    def _planned(
        self, decisions: Mapping[ItemRef, Decision], wishes: _Wishes, spread: Spread
    ) -> Batch:
        """One plan for all decisions: the shared config first, then the tool, kind by kind, and
        after it the other tools of `spread`."""
        mcp = {ref: d for ref, d in decisions.items() if ref.kind is Kind.MCP}
        texts = {ref: d for ref, d in decisions.items() if ref.kind is Kind.INSTRUCTIONS}
        skills = {ref: d for ref, d in decisions.items() if ref.kind is Kind.SKILLS}
        edits: list[SourceEdit] = []
        source = self.source
        ids = list(self.adapters)
        steps = (
            (mcp, wishes.entries or None, plan_source_edit),
            (texts, wishes.core, plan_text_edit),
        )
        for refs, wish, plan_edit in steps:
            if wish is None:
                continue
            try:
                edits.append(plan_edit(self.env, source, ids, wish))
            except SourceChangedError as exc:
                raise PlanError(str(exc)) from exc
            except SourceEditError as exc:
                changing = [ref for ref, d in refs.items() if d.choice in resolve.WRITES_SOURCE]
                return Batch(decisions, {ref: (str(exc),) for ref in changing})
            source = edits[-1].source
        groups = {
            ref: self._skill_group(ref) for ref, decision in skills.items()
            if decision.choice is Choice.EXCLUDE_SKILL_GROUP
        }
        if groups:
            targets: dict[str, set[str]] = {}
            for ref, tools in groups.items():
                if len(tools) < 2:
                    return Batch(decisions, {ref: ("the skills folder is no longer shared",)})
                if mask_name(ref.key) != ref.key:
                    return Batch(decisions, {ref: (NAME_IS_SECRET,)})
                for tool in tools:
                    targets.setdefault(tool, set()).add(ref.key)
            try:
                edits.append(plan_skill_exclusions(self.env, source, ids, targets))
            except SourceChangedError as exc:
                raise PlanError(str(exc)) from exc
            except SourceEditError as exc:
                return Batch(decisions, {ref: (str(exc),) for ref in groups})
            source = edits[-1].source
        copies = []
        for ref, staged in wishes.imports.items():
            copies += skill_tree.import_ops(self.env, ref.key, staged.files)
            new = SkillRef(ref.key, self._new_skill(ref.key))
            source = replace(source, skills=(*source.skills, new))
        desired = desired_all(source, list(self.views))
        refused = {
            ref: [self._why_inexact(replace(ref, tool=decision.origin), desired)]
            for ref, decision in mcp.items()
            if decision.choice in TAKES_LOCAL
            if not self._agrees(
                decision.origin, ref.key, desired[decision.origin].mcp.get(ref.key)
            )
        }
        for ref, decision in texts.items():
            problems = self._file_problems(source)
            problems = problems or self._text_problems(decision, source, wishes)
            if problems:
                refused[ref] = problems
        if refused:
            return Batch(decisions, _frozen(refused))

        policies = {r: d for r, d in mcp.items() if d.choice in resolve.POLICY}
        try:
            effects = _policy.evaluate(self, policies, source, desired)
        except Refused as exc:
            return Batch(decisions, {None: (str(exc),)})
        parts = [
            self._plan_text(ref, decision, desired[self.tool], wishes)
            for ref, decision in texts.items()
        ]
        if mcp:
            parts.append(
                self._plan_mcp(mcp, desired[self.tool], wishes.approved, wishes.adopt, effects)
            )
        widened = self._widened(decisions, source, desired, spread, effects)
        parts += widened.parts
        if skills.keys() - groups.keys():
            parts.append(
                self._plan_skills(
                    {ref: decision for ref, decision in skills.items() if ref not in groups},
                    desired, wishes, widened.skills,
                )
            )
        if groups:
            parts.append(self._exclude_skill_group(groups, desired))
        self._still_shown(spread)
        blockers: dict[ItemRef | None, list[str]] = {}
        for part in parts:
            for ref, reasons in part.blockers.items():
                blockers.setdefault(ref, []).extend(reasons)
        if not blockers:
            written = [*(edit.op for edit in edits if edit.op is not None), *copies]
            observed = {ref: found for part in parts for ref, found in part.plan.observed.items()}
            for ref, item in spread.shown.items():
                observed[ref] = Observation(item.member, item.view)
            plan = replace(
                parts[0].plan if parts else self._no_op_plan(),
                ops=[*written, *(op for part in parts for op in part.plan.ops)],
                observed=observed,
                wanted={
                    **wanted_items([v.adapter for v in self.views.values()], desired),
                    **{
                        ref: skill for part in parts for ref, skill in part.plan.wanted.items()
                        if ref.kind is Kind.SKILL_SWITCHES
                    },
                },
            )
            try:
                plan = preflight.finalize(self.env, plan)
            except PlaceError as exc:
                blockers = {None: [str(exc)]}
            else:
                for conflict in plan.conflicts:
                    ref = conflict_ref(conflict)
                    selected = ref in decisions or ref in spread.shown
                    blockers.setdefault(ref if selected else None, []).append(conflict.reason)
        if blockers:
            return Batch(decisions, _frozen(blockers))
        adopt = (*(r for part in parts for r in part.adopt), *widened.adopt)
        disown = (*wishes.disown, *widened.disown)
        if plan.composed_refs.intersection((*adopt, *disown)):
            return Batch(decisions, {None: ("a combined edit also changes an ownership decision",)})
        for i, part in enumerate(parts):
            if part.deferred:
                refs = set(part.settled)
                steps = [
                    op for op in plan.executable if refs.intersection((*op.claims, *op.releases))
                ]
                parts[i] = self._mcp_preview(part, steps)
                if parts[i].blockers:
                    return Batch(decisions, _frozen(parts[i].blockers))
        lost_in_tool = {
            part.settled[0].tool: part.lost_in_tool for part in parts if part.lost_in_tool
        }
        removals = {ref: op for op in plan.executable for ref in op.releases}
        text_edit = next((edit for edit in edits if edit.content is not None), None)
        stored = {ref: pair for part in parts for ref, pair in part.stored.items()}
        try:
            routes = _policy.storage(self, plan.executable) if effects else {}
            if effects:
                for ref in effects.keys() & stored.keys():
                    _policy.verify_final_switch(self, ref, plan.executable)
                for op in plan.executable:
                    if isinstance(op, RunCli) and not _policy.evidence(self, op.subject).writable:
                        raise Refused("ambiguous MCP container; cannot safely run the CLI")
        except Refused as exc:
            return Batch(decisions, {None: (str(exc),)})
        for ref, effect in effects.items():
            if ref.tool != self.tool and ref not in spread.shown:
                continue
            if effect.work in ("claim", "release"):
                if stored.get(ref) != (effect.seen.member, effect.after):
                    return Batch(
                        decisions, {ref: ("final native change differs from guarded sync",)}
                    )
            elif ref in stored:
                return Batch(decisions, {ref: ("unexpected policy write",)})
        return Batch(
            decisions,
            {},
            policy=effects,
            routes=routes,
            skill_groups=self._skill_group_evidence(skills, source),
            plan=plan,
            source=source,
            adopt=adopt,
            disown=disown,
            grants=tuple(
                DeleteAuthority(
                    ref, fingerprint(self.items[ref].member), preflight.place(removals[ref])
                )
                for ref in wishes.grants
            ),
            settled=(*(r for part in parts for r in part.settled), *adopt, *disown),
            stored=stored,
            spread_shown={ref: item.member for ref, item in spread.shown.items()},
            lost_comments=tuple(c for edit in edits for c in edit.lost_comments),
            lost_in_tool=lost_in_tool,
            source_text=None if text_edit is None else text_edit.content,
            source_warnings=() if text_edit is None else text_edit.warnings,
        )

    def _plan_mcp(
        self,
        decisions: Mapping[ItemRef, Decision],
        desired: DesiredState,
        approved: Mapping[ItemRef, bool],
        adopt: Sequence[ItemRef],
        effects: Mapping[ItemRef, _policy.Effect],
    ) -> _Planned:
        """The servers of this tool. `approved` are those that may be written, and whether each
        must be there then; `adopt` are in the tool already."""
        guarded = {r: e for r, e in effects.items() if r in decisions and e.work}
        decisions = {
            r: d for r, d in decisions.items() if d.choice not in resolve.POLICY or r in guarded
        }
        approved = {r: v for r, v in approved.items() if r not in effects}
        protected = blocked_names(self.adapter, desired)
        problems = {
            ref: [DISABLE_REASON] for ref in (*decisions, *approved, *adopt) if ref.key in protected
        }
        if problems:
            return _Planned(Plan(), problems)
        servers = desired.mcp
        # the version of another tool can be the one that this tool holds already, as far as it can
        same = [
            ref
            for ref in approved
            if decisions[ref].choice in TAKES_LOCAL
            and self._agrees(self.tool, ref.key, servers.get(ref.key))
        ]
        approved = {ref: there for ref, there in approved.items() if ref not in same}

        items = {ref: self.items[ref] for ref in decisions}
        shown = {ref: Observation(item.member, item.view) for ref, item in items.items()}
        moves = {r: e.work == "claim" for r, e in guarded.items() if e.work != "baseline"}
        expected = {**approved, **moves}
        want = {ref.key: servers[ref.key] for ref, there in approved.items() if there}
        want.update({r.key: servers[r.key] for r in guarded})
        plan = plan_items(
            self.env,
            self.adapter,
            Kind.MCP,
            DesiredState(
                mcp=want,
                mcp_disabled_here=desired.mcp_disabled_here.intersection(
                    ref.key for ref in (*decisions, *approved)
                ),
            ),
            [ref.key for ref in approved],
            shown,
            guarded=[r.key for r in guarded],
        )
        problems = _in_the_way(plan, expected)
        if guarded:
            claims = {r for op in plan.executable for r in op.claims}
            releases = {r for op in plan.executable for r in op.releases}
            records = {r for op in plan.ops if isinstance(op, RecordBaseline) for r in op.refs}
            if (
                claims != {r for r, v in expected.items() if v}
                or releases != {r for r, v in expected.items() if not v}
                or records != guarded.keys() - moves.keys()
            ):
                problems[None] = ["guarded ownership or baseline effects changed"]
        part = _Planned(plan, problems, adopt=(*adopt, *same), settled=tuple(expected))
        if part.blockers:
            return part
        if any(isinstance(op, EditFile) and op.postcondition is not None for op in plan.ops):
            return replace(part, deferred=True)
        return self._mcp_preview(part, plan.ops)

    def _mcp_preview(self, part: _Planned, ops: Sequence[Op]) -> _Planned:
        """Compare the shown members with the single approved result for their file."""
        stored = {
            ref: (
                part.plan.observed[ref].member,
                self.adapters[ref.tool].planned_member(self.env, Scope.GLOBAL, ref.key, ops),
            )
            for ref in part.settled
        }
        blockers = {ref: [NOT_SHOWN] for ref, pair in stored.items() if UNKNOWN in pair}
        return replace(
            part,
            stored=stored,
            blockers=blockers,
            lost_in_tool=() if blockers else _lost_in_files(ops),
        )

    # -- the other tools -----------------------------------------------------------------------

    def consumers(self, batch: Batch, plan: Plan) -> Spread:
        """Which other tools can get the items of `batch` in the same run (docs/decisions/0039).

        A tool gets an item only when a plain `sync` of it would change it after this run, so
        nothing is taken over and no edit is replaced. `plan` is that of a plain `sync` now.
        """
        refs = [ref for ref, decision in batch.decisions.items() if _spreads(ref, decision)]
        if not refs or not self.others:
            return Spread()
        worlds = {tool: self.look_at(tool, plan) for tool in self.others}
        unread = {
            tool: {problem.kind for problem in self.views[tool].reading.problems}
            for tool in worlds
        }
        # read before the plan below: what changes from here on is noticed (`_still_shown`)
        seen = {
            theirs: world._seen(theirs)
            for tool, world in worlds.items()
            for theirs in (replace(ref, tool=tool) for ref in refs)
            if theirs.kind not in unread[tool]
        }
        desired, after = self._after_plan(batch)
        after = preflight.show_refusals(self.env, _one_edit(after))
        offered: dict[str, list[ItemRef]] = {}
        refused: dict[str, list[tuple[ItemRef, str]]] = {}
        advised: set[str] = set()
        shown: dict[ItemRef, Item] = {}
        for tool, world in worlds.items():
            for ref in refs:
                theirs = replace(ref, tool=tool)
                if batch.decisions[ref].choice in resolve.POLICY:
                    effect = batch.policy.get(theirs)
                    if effect and effect.work and theirs in seen:
                        offered.setdefault(tool, []).append(ref)
                        shown[theirs] = seen[theirs]
                    elif effect:
                        refused.setdefault(tool, []).append((ref, effect.message))
                    continue
                if theirs.kind in unread[tool]:
                    reason = f"its {ref.kind.value} cannot be read"
                    refused.setdefault(tool, []).append((ref, reason))
                    continue
                if ref.kind is Kind.MCP and ref.key in blocked_names(world.adapter, desired[tool]):
                    refused.setdefault(tool, []).append((ref, DISABLE_REASON))
                    continue
                world = replace(world, items={**world.items, theirs: seen[theirs]})
                wanted = desired[tool].items(ref.kind).get(ref.key)
                is_offered, reason = world._verdict(
                    theirs, batch.decisions[ref], wanted, after, batch.source, self.tool
                )
                if is_offered:
                    offered.setdefault(tool, []).append(ref)
                    shown[theirs] = seen[theirs]
                elif reason:
                    refused.setdefault(tool, []).append((ref, reason))
                    if any(conflict_ref(c) == theirs for c in after.conflicts):
                        advised.add(tool)
        return Spread(
            {tool: tuple(found) for tool, found in offered.items()},
            {tool: tuple(found) for tool, found in refused.items()},
            shown,
            spreadable=len(refs),
            advised=frozenset(advised),
        )

    def _seen(self, ref: ItemRef) -> Item:
        """The item of this tool now; also one that nothing knows about yet."""
        if ref in self.items:
            return self.items[ref]
        member = self._member(ref)
        view = self.adapter.owned_view(
            self.env, Scope.GLOBAL, ref.kind, ref.key, member=member, desired=None
        )
        return Item(ref, member, view, owned=False)

    def _verdict(
        self,
        ref: ItemRef,
        decision: Decision,
        wanted: ItemValue | None,
        after: Plan,
        source: SourceConfig,
        selected: str,
    ) -> tuple[bool, str | None]:
        """`(can this tool get the item in this run, why not)`. No reason: nothing is to be done
        there. `after` is the plan of a plain `sync` of the other tools once the run is over."""
        if ref.kind is Kind.MCP and ref.key in blocked_names(
            self.adapter, desired_for(source, self.tool)
        ):
            return False, DISABLE_REASON
        item = self.items[ref]
        if item.member is UNKNOWN:
            return False, CANNOT_READ
        if decision.choice is Choice.REMOVE_SHARED and item.owned and item.member is None:
            return True, None  # only the record changes: no `sync` has anything to do there
        adopts = decision.origin == self.tool  # the version of this tool: nothing is written
        refusals = [c.reason for c in after.conflicts if conflict_ref(c) == ref]
        if refusals:
            return False, "; ".join(refusals)
        claiming = [op for op in after.executable if ref in (*op.claims, *op.releases)]
        if adopts and wanted is None:
            return False, None
        if not adopts and not claiming:
            effect = self._later_effect(after, ref, wanted)
            return False, effect and resolve.SPREAD_AS_SYNC.format(effect=effect)
        if ref.kind is Kind.INSTRUCTIONS:
            if problems := self._file_problems(source):
                return False, "; ".join(problems)
            mine, theirs = self._instructions_file(self.tool), self._instructions_file(selected)
            if not adopts and fsops.same_target(mine, theirs):
                label = self.adapters[selected].label
                return False, resolve.SAME_FILE_IN_SCOPE.format(label=label)
        elif ref.kind is Kind.SKILLS:
            entry = self.skill_folder(self.tool) / ref.key
            files = [op.path for op in claiming if isinstance(op, EditFile)]
            if _inside(entry.parent, self.env.config_dir) or any(
                _inside(file, self.env.config_dir) for file in files
            ):
                return False, resolve.SKILL_INTO_SHARED.format(path=self.shown(entry))
        return True, None

    def _widened(
        self,
        decisions: Mapping[ItemRef, Decision],
        source: SourceConfig,
        desired: Mapping[str, DesiredState],
        spread: Spread,
        effects: Mapping[ItemRef, _policy.Effect] | None = None,
    ) -> _Widened:
        """What the tools of `spread` bring into the plan. Each tool is planned by its own adapter,
        for its approved items alone; the skills are planned with those of the selected tool."""
        effects = effects or {}
        found = _Widened()
        texts: list[tuple[Path, int, ItemRef]] = []  # the files with instructions so far
        for tool, chosen in spread.offered.items():
            world = replace(self, tool=tool, items=spread.shown)
            mcp: dict[ItemRef, Decision] = {}
            skills: dict[ItemRef, bool] = {}
            for ref in chosen:
                theirs, decision = replace(ref, tool=tool), decisions[ref]
                if decision.choice in resolve.POLICY and (
                    decision.scope != "global" or theirs not in effects or not effects[theirs].work
                ):
                    found.add(
                        _Planned(Plan(), {theirs: ["policy effect no longer eligible"]}), [theirs]
                    )
                    continue
                if ref.kind is Kind.MCP and ref.key in blocked_names(world.adapter, desired[tool]):
                    found.add(_Planned(Plan(), {theirs: [DISABLE_REASON]}), [theirs])
                    continue
                if decision.origin == tool:
                    found.adopt.append(theirs)  # it holds the new shared version already
                elif (
                    decision.choice is Choice.REMOVE_SHARED and spread.shown[theirs].member is None
                ):
                    found.disown.append(theirs)
                elif theirs.kind is Kind.MCP:
                    mcp[theirs] = decision
                elif theirs.kind is Kind.SKILLS:
                    skills[theirs] = True
                else:
                    world._widen_text(theirs, decision, source, desired[tool], texts, found)
            if mcp:
                approved = {ref: ref.key in desired[tool].mcp for ref in mcp}
                part = world._plan_mcp(mcp, desired[tool], approved, (), effects)
                found.add(part, mcp)
            if skills:
                found.skills.append((world, skills))
        return found

    def _widen_text(
        self,
        ref: ItemRef,
        decision: Decision,
        source: SourceConfig,
        desired: DesiredState,
        texts: list[tuple[Path, int, ItemRef]],
        found: _Widened,
    ) -> None:
        """The instructions of this tool. A file that another tool of the scope has too is written
        once, and that write counts for both: they need the same text (`_file_problems`)."""
        if problems := self._file_problems(source):
            found.parts.append(_Planned(Plan(), {ref: problems}))
            return
        file = self._instructions_file(self.tool)
        for other, number, first in texts:
            if fsops.same_target(file, other):
                part = found.parts[number]
                if first not in part.stored:  # the file holds the text already: nothing to write
                    found.parts[number] = replace(part, adopt=(*part.adopt, ref))
                    return
                ops = [_claiming(op, first, ref) for op in part.plan.ops]
                found.parts[number] = replace(
                    part,
                    plan=replace(part.plan, ops=ops),
                    settled=(*part.settled, ref),
                    stored={**part.stored, ref: part.stored[first]},
                )
                return
        part = self._plan_text(ref, Decision(decision.choice), desired, _Wishes())
        found.add(part, [ref])
        if not part.blockers:
            texts.append((file, len(found.parts) - 1, ref))

    def _no_op_plan(self) -> Plan:
        """A plan with no step, which still knows the ledger: a run can change records alone."""
        tables = journal.tables(self.env.state_dir)
        return Plan(owned=frozenset(tables[journal.OWNED]), baselines=tables[journal.BASELINE])

    def _still_shown(self, spread: Spread) -> None:
        """`PlanError` when an item of another tool changed since that tool was offered.
        `plan_items` passes the approved items as owned, so an entry made meanwhile must be noticed
        here."""
        for ref, item in spread.shown.items():
            now = self.adapters[ref.tool].raw_member(self.env, Scope.GLOBAL, ref.kind, ref.key)
            if now != item.member:
                raise PlanError(
                    f"an item of {ref.tool} changed since it was shown; {preflight.AGAIN}"
                )

    @cached_property
    def _oracles(self) -> dict[tuple, tuple[Mapping[str, DesiredState], Plan]]:
        return {}

    def _after_plan(self, batch: Batch) -> tuple[Mapping[str, DesiredState], Plan]:
        """What the shared config wants after `batch`, and what a plain `sync` of the other tools
        would plan for the kinds of the chosen items then. Only looked at: nothing of it runs."""
        key = tuple(
            sorted(
                (
                    ref.tool,
                    ref.kind.value,
                    ref.key,
                    d.choice.value,
                    d.origin or "",
                    d.scope,
                    d.answers,
                )
                for ref, d in batch.decisions.items()
            )
        )
        if batch.policy:
            key += tuple(
                (name, entry.server.enabled, entry.disabled_for, entry.tools)
                for name, entry in sorted(batch.source.servers.items())
            )
        if key not in self._oracles:
            desired = desired_all(batch.source or self.source, list(self.views))
            if batch.imports:
                desired = self._as_copied(desired, batch)
            plan = build_plan(
                self.env,
                [self.adapters[tool] for tool in self.others],
                desired,
                kinds={ref.kind for ref in batch.decisions},
                consumers=[view.adapter for view in self.views.values()],
            )
            self._oracles[key] = desired, plan
        return self._oracles[key]

    def later(self, batch: Batch) -> list[tuple[str, ItemRef, str]]:
        """`(tool, item, what the next sync does there)` for the shared items that change."""
        changed = [
            r
            for r, d in batch.decisions.items()
            if d.choice in resolve.WRITES_SOURCE and d.choice not in resolve.POLICY
        ]
        if not changed or not self.others:
            return []
        desired, plan = self._after_plan(batch)
        plan = preflight.show_refusals(self.env, plan)
        lines = []
        for tool in self.others:
            for ref in changed:
                theirs = replace(ref, tool=tool)
                if theirs in batch.spread_shown or self._written_with(theirs, batch):
                    continue
                wanted = desired[tool].items(ref.kind).get(ref.key)
                effect = self._later_effect(plan, theirs, wanted)
                if not effect and ref.kind is Kind.SKILLS and wanted is None:
                    effect = self._seen_through(plan, tool, ref.key)
                if effect:
                    lines.append((tool, ref, effect))
        return lines

    def _written_with(self, ref: ItemRef, batch: Batch) -> bool:
        """Is the file with the instructions of `ref` written for a tool of the scope?"""
        if ref.kind is not Kind.INSTRUCTIONS:
            return False
        file = self._instructions_file(ref.tool)
        return any(
            fsops.same_target(file, self._instructions_file(one.tool))
            for one in batch.spread_shown
            if one.kind is Kind.INSTRUCTIONS
        )

    def _instructions_file(self, tool: str) -> Path:
        return self.adapters[tool].paths(self.env, Scope.GLOBAL).instructions

    def _as_copied(
        self, desired: Mapping[str, DesiredState], batch: Batch
    ) -> dict[str, DesiredState]:
        """`desired` with the folder that is copied in place of each new shared skill, which is
        not there yet and which the planners look at."""
        copied = {
            ref.key: self.skill_source(ref, self._member(ref)) for ref in batch.imports
        }
        return {
            tool: replace(
                state,
                skills=tuple(
                    replace(s, path=copied[s.name]) if s.name in copied else s
                    for s in state.skills
                ),
            )
            for tool, state in desired.items()
        }

    def _leads_to_new(self, ref: ItemRef) -> bool:
        """Does the tool read the skill from the new shared folder already, by a link or by its
        manifest?"""
        folder, new = self.skill_folder(ref.tool), self._new_skill(ref.key)
        listed = _listing(self._member(ref))
        if listed is not None:
            return any(
                fsops.same_target(folder.parent / entry["path"], new) for entry in listed["entries"]
            )
        entry = folder / ref.key
        is_link = fsops.link_kind(entry) in ("symlink", "junction")
        return is_link and fsops.same_target(entry, new)

    def _seen_through(self, plan: Plan, tool: str, name: str) -> str | None:
        """A tool that the shared config leaves out still sees a skill that `sync` puts into a
        folder it reads."""
        entry = self.skill_folder(tool) / name
        if os.path.lexists(entry):
            return None  # nothing is added where it looks
        place = fsops.entry_key(entry)
        wanting = {
            claim.tool
            for op in plan.executable
            if isinstance(op, LinkOp) and op.target is not None
            if fsops.entry_key(op.link) == place
            for claim in op.claims
        }
        if not wanting:
            return None
        labels = ", ".join(self.adapters[other].label for other in sorted(wanting))
        return (
            "does not add it for that tool, which sees it all the same, because it reads the "
            f"same folder as {labels}"
        )

    def _later_effect(self, plan: Plan, ref: ItemRef, wanted: ItemValue | None) -> str | None:
        there = self._member(ref) is not None
        if ref.kind is Kind.SKILLS and there and wanted is not None and self._leads_to_new(ref):
            return None
        for conflict in plan.conflicts:
            if conflict_ref(conflict) == ref:
                return f"leaves it as it is there, because {conflict.reason}"
        gap = ""
        if (
            ref.kind is Kind.MCP
            and wanted is not None
            and (wanted.enabled or self.adapters[ref.tool].mcp_disable_supported)
        ):
            gap = self._gap(ref, wanted)
        for op in plan.executable:
            if ref in op.claims:
                effect = "changes it there" if there else "adds it there"
                return f"{effect}, but that tool cannot store all of it: {gap}" if gap else effect
            if ref in op.releases:
                return "removes it there, if nobody has changed it by then"
        if gap and self.as_held(ref.tool, wanted) is None:
            if there:
                return f"keeps the version that is there now. That tool cannot take this one: {gap}"
            return f"does not add it there. That tool cannot take it: {gap}"
        if gap:
            return f"keeps it as it is there. That tool cannot store all of it: {gap}"
        if ref.kind is Kind.SKILLS and there and wanted is not None:
            return "keeps what it has there, which is not the new shared copy"
        if there and ref not in plan.wanted and ref.key in self.desired[ref.tool].items(ref.kind):
            return "keeps it there, because all-agents did not put it there"
        return None  # equal, absent on both sides, or never meant for this tool

    def _gap(self, ref: ItemRef, server: McpServer, state=None) -> str:
        """What the tool cannot store of `server`, in the words of its adapter; empty: nothing."""
        if ref.key in blocked_names(self.adapters[ref.tool], state or self.desired[ref.tool]):
            return DISABLE_REASON
        owned = frozenset({ref.key})
        if state is not None and ref.key not in self.views[ref.tool].owned.get("mcp", ()):
            owned = frozenset()
        ops = self.adapters[ref.tool].plan_mcp(
            self.env, Scope.GLOBAL, {ref.key: server}, owned
        )
        reasons = [op.reason for op in ops if isinstance(op, Unsupported)]
        parts = "; ".join(reasons).split("; ")
        texts = [part.removeprefix(f"{ref.key}: ") for part in parts]
        return "; ".join(text.removeprefix("not written, ") for text in texts)

    def inactive(self, name: str) -> list[tuple[str, str]]:
        """`(tool, what is known)` for the tools that are turned off or were not found. They are
        looked at as far as that is possible, and they never stop anything."""
        installed = {d.tool for d in self.detections if d.installed}
        lines = []
        for tool, adapter in self.adapters.items():
            if tool in self.views:
                continue
            why = "turned off in the shared config" if tool in installed else "not found"
            member = adapter.raw_member(self.env, Scope.GLOBAL, Kind.MCP, name)
            if member is UNKNOWN:
                lines.append((tool, f"{why}; it cannot be told whether it has this server"))
            elif member is not None:
                lines.append((tool, f"{why}; it has this server too"))
        return lines

    # -- under the lock ------------------------------------------------------------------------

    def check_again(self, batch: Batch, observer: CliObserver) -> None:
        """`PlanError` when something that a decision was made from is not so any more. The engine
        looks at the item of the selected tool itself."""
        try:
            now = load_source(self.env.config_dir, list(self.adapters))
        except SourceError as exc:
            raise PlanError(f"the shared config changed: {exc}; {preflight.AGAIN}") from exc
        # also what no tool gets, and which tools are enabled: the size was judged for them
        if _shared_parts(now) != _shared_parts(self.source) or now.tools != self.source.tools:
            raise PlanError(f"the shared config changed; {preflight.AGAIN}")
        if self._skill_group_evidence(batch.skill_groups, batch.source) != batch.skill_groups:
            raise PlanError(f"a skills folder changed; {preflight.AGAIN}")
        try:
            if batch.policy:
                try:
                    policies = {
                        r: d for r, d in batch.decisions.items() if d.choice in resolve.POLICY
                    }
                    desired = desired_all(batch.source, list(self.views))
                    if (
                        _policy.storage(self, batch.plan.executable) != batch.routes
                        or _policy.evaluate(self, policies, batch.source, desired) != batch.policy
                    ):
                        raise PlanError(f"MCP policy evidence changed; {preflight.AGAIN}")
                except Refused as exc:
                    raise PlanError(str(exc)) from exc
            for ref, shown in (*batch.origins.items(), *batch.spread_shown.items()):
                is_same = observer.member(ref) == shown
                if is_same and ref.kind is Kind.MCP:  # the reader ignores some edits
                    found = self.adapters[ref.tool].read_mcp(self.env, Scope.GLOBAL)
                    is_same = found.get(ref.key) == self.server(ref.tool, ref.key)
                if shown is UNKNOWN or not is_same:
                    raise PlanError(f"an item of {ref.tool} changed; {preflight.AGAIN}")
            for ref, staged in batch.imports.items():
                self._check_copy(ref, staged, now)
            removed = [r for r, d in batch.decisions.items() if d.choice is Choice.REMOVE_SHARED]
            if removed:
                readings = {t: read_tool(v.adapter, self.env) for t, v in self.views.items()}
                for ref in removed:
                    problems = self._inventory_problems(ref.key, readings)
                    if problems:
                        raise PlanError(f"{'; '.join(problems)}; {preflight.AGAIN}")
        except (ConfigUnreadable, OSError) as exc:
            raise PlanError(f"a tool cannot be read any more; {preflight.AGAIN}") from exc

    def _check_copy(self, ref: ItemRef, staged: skill_tree.Staged, now: SourceConfig) -> None:
        """`PlanError` unless the folder that is copied and its place are as they were."""
        try:
            folder = self._origin_folder(ref, self._member(ref))
            now_there = skill_tree.stage(folder, self.shown(folder), scan=False)
            is_same = now_there.digest == staged.digest
        except Refused:
            is_same = False
        if not is_same:
            raise PlanError(f"a skill of {ref.tool} changed; {preflight.AGAIN}")
        if problem := skill_tree.destination_problem(self.env, now, ref.key):
            raise PlanError(f"{problem}; {preflight.AGAIN}")

    def _skill_group_evidence(
        self, refs: Iterable[ItemRef], source: SourceConfig
    ) -> dict[ItemRef, tuple[str, frozenset[str]]]:
        skills = {skill.name: skill for skill in source.skills}
        return {
            ref: (
                fsops.entry_key(self.skill_folder(ref.tool) / ref.key),
                self._skill_group(ref, skills.get(ref.key)),
            )
            for ref in refs
        }

    def read_back(self, batch: Batch, observer: CliObserver) -> dict[ItemRef, ItemValue]:
        """What the shared config wants of each item now, once the result is proven.

        The engine asks after the last step and before it records anything. `StaleError` makes it
        put everything back.
        """
        try:
            now = load_source(self.env.config_dir, list(self.adapters))
        except SourceError as exc:
            raise StaleError(f"the shared config cannot be read back: {exc}") from exc
        if _shared_parts(now) != _shared_parts(batch.source) or now.tools != batch.source.tools:
            raise StaleError("the shared config is not as it was shown")
        desired = desired_all(now, list(self.views))
        for ref, effect in batch.policy.items():
            if effect.work == "baseline" and (ref.tool == self.tool or ref in batch.spread_shown):
                if observer.member(ref) != effect.seen.member:
                    raise StaleError("the member to record differs from the preview")
            if ref in batch.stored and observer.member(ref) != effect.after:
                raise StaleError("the native MCP result differs from the preview")
        for ref in batch.settled:
            wanted = desired[ref.tool].items(ref.kind).get(ref.key)
            if not observer.view(ref, observer.member(ref), wanted).agrees:
                raise StaleError(f"an item of {ref.tool} is not as it was shown")
        for op in batch.plan.executable:
            for ref in (*op.claims, *op.releases):
                if ref.kind is Kind.SKILL_SWITCHES and not observer.view(
                    ref, observer.member(ref), batch.plan.wanted.get(ref)
                ).agrees:
                    raise StaleError(f"a skill setting of {ref.tool} is not as it was shown")
        return {
            **wanted_items([self.adapters[tool] for tool in self.views], desired),
            **{
                ref: item for ref, item in batch.plan.wanted.items()
                if ref.kind is Kind.SKILL_SWITCHES
            },
        }


def _spreads(ref: ItemRef, decision: Decision) -> bool:
    """Can this choice reach other tools in the same run (docs/decisions/0039)? An imported skill
    gets to them with the next `sync`, and `delete-local` is about one tool."""
    if decision.choice in resolve.POLICY:
        return decision.scope == "global"
    if decision.choice in (Choice.DELETE_LOCAL, Choice.EXCLUDE_SKILL_GROUP):
        return False
    return ref.kind is not Kind.SKILLS or decision.choice is not Choice.IMPORT


def _claiming(op: Op, first: ItemRef, also: ItemRef) -> Op:
    """`op`, which claims `also` too when it claims `first`."""
    if isinstance(op, EditFile) and first in op.claims:
        return replace(op, claims=(*op.claims, also))
    return op


def _one_edit(plan: Plan) -> Plan:
    """`plan` with one edit for an instructions file that two tools have. As two edits both would be
    refused, although the file needs to be written once only."""
    ops: list = []
    files: list[tuple[Path, int]] = []
    for op in plan.ops:
        claims = op.claims if isinstance(op, EditFile) else ()
        if claims and all(ref.kind is Kind.INSTRUCTIONS for ref in claims):
            at = next((n for path, n in files if fsops.same_target(path, op.path)), None)
            if at is not None:
                ops[at] = replace(ops[at], claims=(*ops[at].claims, *claims))
                continue
            files.append((op.path, len(ops)))
        ops.append(op)
    return replace(plan, ops=ops)


def _why_not(notes: Iterable[ImportNote]) -> str:
    """Why the values of `notes` stay in the tool, and what a person can do about each kind."""

    def named(renamed: bool) -> str:
        found = (f"{n.field} '{n.name}'" for n in notes if n.renamed == renamed)
        return ", ".join(dict.fromkeys(found))

    reasons = []
    if other := named(False):
        reasons.append(
            "these values cannot go into the shared config, because they are literal or cannot be "
            f"moved safely: {other}; put each in an environment variable and refer to it by its "
            "name"
        )
    if renamed := named(True):
        reasons.append(
            f"these values take a variable of another name: {renamed}; the shared config passes a "
            "variable only under its own name, so the variable has to be renamed to that name"
        )
    return ". ".join(reasons)


def _listing(member: bytes | None | Unknown) -> Mapping | None:
    """The stored entry of a tool that lists its skills in a manifest; None for a tool that has
    a folder entry per skill."""
    if not isinstance(member, bytes):
        return None
    stored = json.loads(member)
    return stored if "entries" in stored else None


def _inside(path: str | Path, root: Path) -> bool:
    """Is `path`, with links followed, `root` or below it?"""
    return (fsops.resolved(path) + os.sep).startswith(fsops.resolved(root) + os.sep)


def _folded(name: str) -> str:
    """A name as a file system that ignores case and accents compares it."""
    return unicodedata.normalize("NFD", name).casefold()


def _instructions(tool: str) -> ItemRef:
    return ItemRef(tool, Kind.INSTRUCTIONS, INSTRUCTIONS_KEY)


def _shared_parts(source: SourceConfig) -> tuple[object, ...]:
    """What `resolve` decides from in a shared config."""
    skills = sorted((skill.name, str(skill.path)) for skill in source.skills)
    return dict(source.servers), source.instructions_core, dict(source.appendices), skills


def _refuse_secrets(server: McpServer, shared: McpServer | None) -> None:
    """`Refused` when `server`, the version of a tool, holds what may be a secret."""
    found = taken.suspects(server, shared)
    by_form = [*server_secret_problems(server), *(s.field for s in found if s.name is None)]
    by_name = [s for s in found if s.name is not None]
    fields = ["args" if name == "arg" else name for name in by_form]
    if fields:
        raise Refused(
            f"its {', '.join(dict.fromkeys(fields))} looks like it holds a secret; "
            f"{_advice(fields)}"
        )
    if by_name:
        names = ", ".join(dict.fromkeys(s.shown for s in by_name))
        raise Refused(
            f"by its name this could be a secret, so its value is not copied: {names}; "
            f"{_advice([s.field for s in by_name])}. If it is no secret, change the shared config "
            "by hand"
        )


def _advice(fields: Iterable[str]) -> str:
    return ", or ".join(dict.fromkeys(ADVICE.get(name, IN_ENV_VARS) for name in fields))


def _lost_in_files(ops: Sequence[Op]) -> tuple[str, ...]:
    """Compare each file's original bytes with its final bytes once."""
    lost: list[str] = []
    for op in ops:
        if not isinstance(op, EditFile):
            continue
        try:
            old = op.path.read_bytes() if op.path.exists() else None
            if op.expect_sha256 != (None if old is None else sha256_hex(old)):
                raise StaleError(f"a file of the tool changed; {preflight.AGAIN}")
            new = op.transform(old)
        except (OSError, ValueError) as exc:
            raise PlanError(f"a file of the tool changed; {preflight.AGAIN}") from exc
        sides = (data.decode("utf-8", "replace") for data in (old or b"", new))
        lost += lost_comments(*sides, is_toml=op.path.suffix == ".toml")
    return tuple(lost)


def _frozen(
    blockers: Mapping[ItemRef | None, Iterable[str]],
) -> dict[ItemRef | None, tuple[str, ...]]:
    return {ref: tuple(dict.fromkeys(reasons)) for ref, reasons in blockers.items()}


def _in_the_way(plan: Plan, approved: Mapping[ItemRef, bool]) -> dict[ItemRef | None, list[str]]:
    """The reasons why `plan` does not do what was approved."""
    blockers: dict[ItemRef | None, list[str]] = {}
    for conflict in plan.conflicts:
        ref = conflict_ref(conflict)
        blockers.setdefault(ref if ref in approved else None, []).append(conflict.reason)
    moves = [*plan.executable, *(op for op in plan.ops if isinstance(op, Transfer))]
    done = {ref for op in moves for ref in (*op.claims, *op.releases)}
    gaps = [op.reason for op in plan.ops if isinstance(op, Unsupported)]
    for ref in approved:
        if ref not in done and ref not in blockers:
            blockers[ref] = gaps or [NOT_WRITTEN]
    return blockers
