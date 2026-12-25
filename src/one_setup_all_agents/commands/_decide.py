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
from collections.abc import Callable, Iterable, Mapping, Sequence, Set
from dataclasses import dataclass, field, replace
from functools import cached_property
from pathlib import Path

from .._core.comments import lost_comments
from .._core.mask import looks_like_credential, mask_name, printable
from .._core.secret_text import masked_lines, scan_text
from ..adapters._common import inspect_skill_dest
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
    plan_source_edit,
    plan_text_edit,
)
from ..engine import fsops, preflight
from ..engine.clistep import CliObserver, fingerprint
from ..engine.errors import PlaceError, PlanError, StaleError
from ..engine.plan import (
    DesiredState,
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
    Plan,
    Scope,
    SkillRef,
    Transfer,
    Unknown,
    Unsupported,
    WantedLink,
)
from ..model import Link as LinkOp
from ..reader import ToolReading, read_tool
from ._cli import cli_observer
from ._drift import ToolView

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
    #: The settings of those versions that only their tool knows, so the shared config lacks them.
    stays_behind: Mapping[ItemRef, tuple[str, ...]] = field(default_factory=dict)
    lost_comments: tuple[str, ...] = ()  # of the shared config
    lost_in_tool: tuple[str, ...] = ()  # of the file of the selected tool
    #: The file with the shared instructions, now and afterwards. Private: only shown masked.
    source_text: tuple[bytes | None, bytes] | None = field(default=None, repr=False)
    source_warnings: tuple[str, ...] = ()  # of the loader, about the new shared instructions
    #: Lines that look a little like secrets, of the text that goes into the shared config.
    secret_warnings: Mapping[ItemRef, tuple[SecretWarning, ...]] = field(default_factory=dict)
    #: The skill folders that go into the shared config, as they were read.
    imports: Mapping[ItemRef, skill_tree.Staged] = field(default_factory=dict, repr=False)
    #: The skills that were read for an `import` and cannot be copied: it is not offered again.
    refused_content: Set[ItemRef] = frozenset()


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

    # -- what can be chosen --------------------------------------------------------------------

    def finding(self, record: Record) -> Finding:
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
        is_text = record.kind is Kind.INSTRUCTIONS
        is_tried = record.kind is not Kind.MCP
        if is_tried and not choices and record.recommendation is Recommendation.RESOLVE:
            record = replace(record, recommendation=Recommendation.INSPECT)  # nothing works there
        is_skill = record.kind is Kind.SKILLS and record.ref is not None
        file = self.shown(self.skill_folder(record.tool) / record.ref.key) if is_skill else ""
        link = None
        if is_text:
            link = self._link(record.tool)
        elif is_skill:
            link = self._skill_link(record.tool, record.ref.key)
        return Finding(
            record,
            choices=choices,
            refused=refused,
            blockers=() if offered else resolve.why_no_choice(record, file),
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
            shared = view.wanted(Kind.MCP).get(ref.key)
            held = self.as_held(tool, theirs)
            if held is None:  # written by hand in a way that all-agents never writes there
                continue
            if resolve.differs(self.as_held(tool, mine), held) and (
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

    def _link(self, tool: str) -> Link | None:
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
        link, found = self._link(self.tool), []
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
                shared.server,
                server,
                lambda s: self.adapters[tool].mcp_stored_fields(s, self.env),
                lambda s: self.as_held(tool, s),
            )
            entry = replace(shared, server=merged)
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
        here = fsops.entry_key(self.skill_folder(tool) / name)
        installed = {d.tool for d in self.detections if d.installed}
        return tuple(
            (other, adapter.label)
            for other, adapter in self.adapters.items()
            if other != tool and other in installed
            if fsops.entry_key(self.skill_folder(other) / name) == here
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
    ) -> _Planned:
        """The entries of the selected tool. One entry can be the skill of two tools, so the plan is
        merged with what all active tools want there (docs/decisions/0027)."""
        approved = wishes.skills
        items = {ref: self.items[ref] for ref in decisions}
        shown = {ref: Observation(item.member, item.view) for ref, item in items.items()}
        wanted = {skill.name: skill for skill in desired[self.tool].skills}
        if any(there and ref.key not in wanted for ref, there in approved.items()):
            raise PlanError(f"the shared config changed; {preflight.AGAIN}")
        plan = plan_items(
            self.env,
            self.adapter,
            Kind.SKILLS,
            DesiredState(skills=tuple(wanted[r.key] for r, there in approved.items() if there)),
            [ref.key for ref in approved],
            shown,
        )
        # only those at the names in question: each one costs a look at the disk
        names = {_folded(ref.key) for ref in approved}
        active = [view.adapter for view in self.views.values()]
        consumers = [
            want
            for want in link_consumers(self.env, active, desired)
            if _folded(want.link.name) in names
        ]
        plan = replace(plan, ops=merge_links(plan.ops, consumers, plan.owned, {}))
        blockers = _in_the_way(plan, approved)
        for ref in wishes.grants:
            if ref.kind is Kind.SKILLS and (reason := self._used_elsewhere(ref, consumers, plan)):
                blockers[ref] = [reason]
        for op in plan.executable:
            if isinstance(op, EditFile) and _inside(op.path, self.env.config_dir):
                blockers[None] = [resolve.SKILL_INTO_SHARED.format(path=self.shown(op.path))]
        kept = {ref for op in plan.ops if isinstance(op, Transfer) for ref in op.releases}
        return _Planned(plan, blockers, settled=tuple(r for r in approved if r not in kept))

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

    def skill_notes(self, ref: ItemRef, decision: Decision, plan: Plan) -> tuple[str, ...]:
        """What a person must know besides the change: who else reads the entry, and that an
        import leaves the folder of the tool as it is."""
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
        removals = [op for op in plan.executable if isinstance(op, LinkOp) and ref in op.releases]
        writes = [op for op in plan.executable if isinstance(op, LinkOp) and ref in op.claims]
        if not readers or not (removals or writes):
            return ()
        text = resolve.SAME_ENTRY_LOSE if removals else resolve.SAME_ENTRY_GET
        labels = [label for _tool, label in readers]
        return (resolve.about_tools(text, labels, path=self.shown(entry)),)

    # -- the plan ------------------------------------------------------------------------------

    def batch(self, decisions: Mapping[ItemRef, Decision], *, scan: bool = True) -> Batch:
        """The plan for `decisions`. `PlanError` when an item is not as it was shown. Without
        `scan` no file of a skill is opened and nothing of it is planned: that only tells whether
        an `import` can be offered."""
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
            self._planned(decisions, wishes),
            origins=wishes.origins,
            stays_behind=wishes.stays_behind,
            secret_warnings=wishes.warnings,
            imports=wishes.imports,
        )

    def _mcp_part(self, ref: ItemRef, decision: Decision, wishes: _Wishes) -> None:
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
        wanted = desired[ref.tool].mcp.get(ref.key)
        gap = "" if wanted is None else self._gap(ref, wanted)
        return f"{NOT_EXACT}: {gap}" if gap else NOT_EXACT

    def _member(self, ref: ItemRef) -> bytes | None | Unknown:
        """The stored entry of `ref`, for the selected tool as it was shown."""
        if ref in self.items:
            return self.items[ref].member
        return self.adapters[ref.tool].raw_member(self.env, Scope.GLOBAL, ref.kind, ref.key)

    def _planned(self, decisions: Mapping[ItemRef, Decision], wishes: _Wishes) -> Batch:
        """One plan for all decisions: the shared config first, then the tool, kind by kind."""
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

        parts = [
            self._plan_text(ref, decision, desired[self.tool], wishes)
            for ref, decision in texts.items()
        ]
        if mcp:
            parts.append(self._plan_mcp(mcp, desired[self.tool], wishes))
        if skills:
            parts.append(self._plan_skills(skills, desired, wishes))
        blockers: dict[ItemRef | None, list[str]] = {}
        for part in parts:
            for ref, reasons in part.blockers.items():
                blockers.setdefault(ref, []).extend(reasons)
        if not blockers:
            written = [*(edit.op for edit in edits if edit.op is not None), *copies]
            plan = replace(
                parts[0].plan,
                ops=[*written, *(op for part in parts for op in part.plan.ops)],
                observed={
                    ref: found for part in parts for ref, found in part.plan.observed.items()
                },
            )
            try:
                plan = preflight.finalize(self.env, plan)
            except PlaceError as exc:
                blockers = {None: [str(exc)]}
        if blockers:
            return Batch(decisions, _frozen(blockers))
        removals = {ref: op for op in plan.executable for ref in op.releases}
        adopt = (*(r for part in parts for r in part.adopt),)
        text_edit = next((edit for edit in edits if edit.content is not None), None)
        return Batch(
            decisions,
            {},
            plan=plan,
            source=source,
            adopt=adopt,
            disown=tuple(wishes.disown),
            grants=tuple(
                DeleteAuthority(
                    ref, fingerprint(self.items[ref].member), preflight.place(removals[ref])
                )
                for ref in wishes.grants
            ),
            settled=(*(r for part in parts for r in part.settled), *adopt, *wishes.disown),
            stored={ref: pair for part in parts for ref, pair in part.stored.items()},
            lost_comments=tuple(c for edit in edits for c in edit.lost_comments),
            lost_in_tool=tuple(c for part in parts for c in part.lost_in_tool),
            source_text=None if text_edit is None else text_edit.content,
            source_warnings=() if text_edit is None else text_edit.warnings,
        )

    def _plan_mcp(
        self,
        decisions: Mapping[ItemRef, Decision],
        desired: DesiredState,
        wishes: _Wishes,
    ) -> _Planned:
        servers, approved = desired.mcp, wishes.approved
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
        want = {ref.key: servers[ref.key] for ref, there in approved.items() if there}
        plan = plan_items(
            self.env,
            self.adapter,
            Kind.MCP,
            DesiredState(mcp=want),
            [ref.key for ref in approved],
            shown,
        )
        blockers = _in_the_way(plan, approved)
        stored = {
            ref: (
                self.items[ref].member,
                self.adapter.planned_member(self.env, Scope.GLOBAL, ref.key, plan.ops),
            )
            for ref in approved
        }
        for ref, entries_of in stored.items():
            if UNKNOWN in entries_of and ref not in blockers:
                blockers[ref] = [NOT_SHOWN]
        return _Planned(
            plan,
            blockers,
            adopt=(*wishes.adopt, *same),
            settled=tuple(approved),
            stored=stored,
            lost_in_tool=() if blockers else _lost_in_files(plan),
        )

    # -- the other tools -----------------------------------------------------------------------

    def later(self, batch: Batch) -> list[tuple[str, ItemRef, str]]:
        """`(tool, item, what the next sync does there)` for the shared items that change."""
        changed = [r for r, d in batch.decisions.items() if d.choice in resolve.WRITES_SOURCE]
        if not changed or not self.others:
            return []
        adapters = [self.adapters[tool] for tool in self.others]
        desired = desired_all(batch.source, self.others)
        if batch.imports:
            desired = self._as_copied(desired, batch)
        kinds = {ref.kind for ref in changed}
        plan = preflight.show_refusals(
            self.env, build_plan(self.env, adapters, desired, kinds=kinds)
        )
        lines = []
        for tool in self.others:
            for ref in changed:
                wanted = desired[tool].items(ref.kind).get(ref.key)
                effect = self._later_effect(plan, replace(ref, tool=tool), wanted)
                if not effect and ref.kind is Kind.SKILLS and wanted is None:
                    effect = self._seen_through(plan, tool, ref.key)
                if effect:
                    lines.append((tool, ref, effect))
        return lines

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
        if ref.kind is Kind.MCP and wanted is not None and wanted.enabled:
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

    def _gap(self, ref: ItemRef, server: McpServer) -> str:
        """What the tool cannot store of `server`, in the words of its adapter; empty: nothing."""
        ops = self.adapters[ref.tool].plan_mcp(
            self.env, Scope.GLOBAL, {ref.key: server}, frozenset({ref.key})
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
        try:
            for ref, shown in batch.origins.items():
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

    def read_back(self, batch: Batch, observer: CliObserver) -> dict[ItemRef, ItemValue]:
        """What the shared config wants of each item now, once the result is proven.

        The engine asks after the last step and before it records anything. `StaleError` makes it
        put everything back.
        """
        try:
            now = load_source(self.env.config_dir, list(self.adapters))
        except SourceError as exc:
            raise StaleError(f"the shared config cannot be read back: {exc}") from exc
        if _shared_parts(now) != _shared_parts(batch.source):
            raise StaleError("the shared config is not as it was shown")
        desired = desired_all(now, list(self.views))
        for ref in batch.settled:
            wanted = desired[ref.tool].items(ref.kind).get(ref.key)
            if not observer.view(ref, observer.member(ref), wanted).agrees:
                raise StaleError(f"an item of {ref.tool} is not as it was shown")
        return wanted_items([self.adapters[tool] for tool in self.views], desired)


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


def _lost_in_files(plan: Plan) -> tuple[str, ...]:
    """The comments that the edits of `plan` lose. `PlanError` when a file is not as planned."""
    lost: list[str] = []
    texts: dict[object, bytes] = {}
    for op in plan.executable:
        if not isinstance(op, EditFile):
            continue
        try:
            old = texts.get(op.path)
            if old is None:
                old = op.path.read_bytes() if op.path.exists() else b""
            new = op.transform(old)
        except (OSError, ValueError) as exc:
            raise PlanError(f"a file of the tool changed; {preflight.AGAIN}") from exc
        texts[op.path] = new
        sides = (data.decode("utf-8", "replace") for data in (old, new))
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
