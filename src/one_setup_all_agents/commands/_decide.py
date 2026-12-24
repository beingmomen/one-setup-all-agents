"""Turn the decisions of a person into one plan for `resolve` (docs/decisions/0026). Read-only.

`World` is one look at the shared config and all active tools. `World.batch` makes the plan for a
set of decisions, with a reason for every item that stands in the way. The same function answers
"could this action be chosen at all?" for a single decision, so what is offered and what is applied
cannot disagree. Nothing here writes.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from functools import cached_property

from .._core.comments import lost_comments
from .._core.mask import looks_like_credential, mask_name
from ..adapters.base import ConfigUnreadable, ToolAdapter
from ..config_source import (
    ServerEntry,
    SourceConfig,
    SourceError,
    desired_all,
    load_source,
    server_secret_problems,
)
from ..drift import resolve, taken
from ..drift.classify import conflict_ref
from ..drift.model import Item, Record, State
from ..drift.resolve import TAKES_LOCAL, Choice, Decision, Finding, Refused, Shared
from ..drift.source_edit import (
    SourceChangedError,
    SourceEdit,
    SourceEditError,
    plan_source_edit,
)
from ..engine import preflight
from ..engine.clistep import CliObserver, fingerprint
from ..engine.errors import PlaceError, PlanError, StaleError
from ..engine.plan import DesiredState, build_plan, plan_items, wanted_items
from ..model import (
    UNKNOWN,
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
    Unknown,
    Unsupported,
)
from ..reader import ToolReading, read_tool
from ._drift import ToolView

NAME_IS_SECRET = (
    "its name looks like a secret, so it cannot go into the shared config; rename it in the tool"
)
NAME_IN_RECORD = (
    "its name looks like a secret, and the record of this run would keep it; delete the server by "
    "hand"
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
    #: The stored entries that a step changes, now and afterwards. Private: only shown masked.
    stored: Mapping[ItemRef, tuple[bytes | None, bytes | None]] = field(
        default_factory=dict, repr=False
    )
    #: The stored entry of each version that goes into the shared config, as it was judged. Private.
    origins: Mapping[ItemRef, bytes | None | Unknown] = field(default_factory=dict, repr=False)
    #: The settings of those versions that only their tool knows, so the shared config lacks them.
    stays_behind: Mapping[ItemRef, tuple[str, ...]] = field(default_factory=dict)
    lost_comments: tuple[str, ...] = ()  # of the shared config
    lost_in_tool: tuple[str, ...] = ()  # of the file of the selected tool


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
        refused, stays_behind = {}, ()
        for choice in offered:
            batch = self.batch({record.ref: self.decision(choice)})
            if batch.blockers:
                refused[choice] = tuple(r for reasons in batch.blockers.values() for r in reasons)
            stays_behind += batch.stays_behind.get(record.ref, ())
        return Finding(
            record,
            choices=tuple(choice for choice in offered if choice not in refused),
            refused=refused,
            blockers=() if offered else resolve.why_no_choice(record),
            stays_behind=stays_behind,
            shared=self._shared(record),
        )

    def _shared(self, record: Record) -> Shared:
        if record.state is not State.LOCAL_ONLY or record.kind is not Kind.MCP:
            return Shared.NO
        name = record.ref.key
        wanted = self.desired[self.tool].mcp.get(name)
        if wanted is not None and wanted.enabled:
            return Shared.NOT_STORABLE
        return Shared.NOT_HERE if name in self.source.servers else Shared.NO

    def decision(self, choice: Choice, origin: str | None = None) -> Decision:
        return Decision(choice, (origin or self.tool) if choice in TAKES_LOCAL else None)

    def variants(self, ref: ItemRef) -> list[str]:
        """The other active tools that hold a version of this server which is neither the one of the
        selected tool nor the shared one."""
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

    # -- the plan ------------------------------------------------------------------------------

    def batch(self, decisions: Mapping[ItemRef, Decision]) -> Batch:
        """The plan for `decisions`. `PlanError` when an item is not as it was shown."""
        blockers: dict[ItemRef | None, list[str]] = {}
        entries: dict[str, ServerEntry | None] = {}  # the changes of the shared config
        approved: dict[ItemRef, bool] = {}  # what may be written, and whether it must be there then
        adopt, disown, grants = [], [], []
        origins, stays_behind = {}, {}
        for ref, decision in decisions.items():
            item, choice = self.items[ref], decision.choice
            if choice in TAKES_LOCAL:
                theirs = replace(ref, tool=decision.origin)
                origins[theirs] = self._member(theirs)
                try:
                    entries[ref.key], stays_behind[ref] = self._shared_entry(ref.key, decision)
                except Refused as exc:
                    blockers[ref] = [str(exc)]
                if decision.origin == self.tool:
                    adopt.append(ref)  # the tool has it already; only the shared config changes
                else:
                    approved[ref] = True
            elif choice is Choice.REMOVE_SHARED:
                readings = {tool: view.reading for tool, view in self.views.items()}
                problems = self._inventory_problems(ref.key, readings)
                if problems:
                    blockers[ref] = problems
                entries[ref.key] = None
                if item.owned and item.member is None:
                    disown.append(ref)
                elif item.owned:
                    approved[ref] = False
            else:
                approved[ref] = item.view.desired is not None and choice is not Choice.DELETE_LOCAL
                if choice is Choice.DELETE_LOCAL:
                    grants.append(ref)
                    if mask_name(ref.key) != ref.key:
                        blockers[ref] = [NAME_IN_RECORD]
        if blockers:
            return Batch(decisions, _frozen(blockers))
        batch = self._planned(decisions, entries, approved, adopt, disown, grants)
        return replace(batch, origins=origins, stays_behind=stays_behind)

    def _why_inexact(self, ref: ItemRef, desired: Mapping[str, DesiredState]) -> str:
        wanted = desired[ref.tool].mcp.get(ref.key)
        gap = "" if wanted is None else self._gap(ref, wanted)
        return f"{NOT_EXACT}: {gap}" if gap else NOT_EXACT

    def _member(self, ref: ItemRef) -> bytes | None | Unknown:
        """The stored entry of `ref`, for the selected tool as it was shown."""
        if ref in self.items:
            return self.items[ref].member
        return self.adapters[ref.tool].raw_member(self.env, Scope.GLOBAL, ref.kind, ref.key)

    def _planned(
        self,
        decisions: Mapping[ItemRef, Decision],
        entries: Mapping[str, ServerEntry | None],
        approved: Mapping[ItemRef, bool],
        adopt: Sequence[ItemRef],
        disown: Sequence[ItemRef],
        grants: Sequence[ItemRef],
    ) -> Batch:
        edit: SourceEdit | None = None
        if entries:
            try:
                edit = plan_source_edit(self.env, self.source, list(self.adapters), entries)
            except SourceChangedError as exc:
                raise PlanError(str(exc)) from exc
            except SourceEditError as exc:
                refs = [ref for ref in decisions if ref.key in entries]
                return Batch(decisions, {ref: (str(exc),) for ref in refs})
        source = edit.source if edit else self.source
        desired = desired_all(source, list(self.views))
        servers = desired[self.tool].mcp
        inexact = {
            ref: (self._why_inexact(replace(ref, tool=decision.origin), desired),)
            for ref, decision in decisions.items()
            if decision.choice in TAKES_LOCAL
            if not self._agrees(
                decision.origin, ref.key, desired[decision.origin].mcp.get(ref.key)
            )
        }
        if inexact:
            return Batch(decisions, inexact)
        # the version of another tool can be the one that this tool holds already, as far as it can
        same = [
            ref
            for ref in approved
            if decisions[ref].choice in TAKES_LOCAL
            and self._agrees(self.tool, ref.key, servers.get(ref.key))
        ]
        adopt = [*adopt, *same]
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
        lost_in_tool = () if blockers else _lost_in_files(plan)
        if not blockers:
            plan = replace(plan, ops=[*([edit.op] if edit else []), *plan.ops])
            try:
                plan = preflight.finalize(self.env, plan)
            except PlaceError as exc:
                blockers = {None: [str(exc)]}
        if blockers:
            return Batch(decisions, _frozen(blockers))
        removals = {ref: op for op in plan.executable for ref in op.releases}
        return Batch(
            decisions,
            {},
            plan=plan,
            source=source,
            adopt=tuple(adopt),
            disown=tuple(disown),
            grants=tuple(
                DeleteAuthority(
                    ref, fingerprint(self.items[ref].member), preflight.place(removals[ref])
                )
                for ref in grants
            ),
            settled=(*approved, *adopt, *disown),
            stored=stored,
            lost_comments=edit.lost_comments if edit else (),
            lost_in_tool=lost_in_tool,
        )

    # -- the other tools -----------------------------------------------------------------------

    def later(self, batch: Batch) -> list[tuple[str, str, str]]:
        """`(tool, server, what the next sync does there)` for the shared servers that change."""
        names = [ref.key for ref, d in batch.decisions.items() if d.choice in resolve.WRITES_SOURCE]
        if not names or not self.others:
            return []
        adapters = [self.adapters[tool] for tool in self.others]
        desired = desired_all(batch.source, self.others)
        plan = preflight.show_refusals(
            self.env, build_plan(self.env, adapters, desired, kinds={Kind.MCP})
        )
        lines = []
        for tool in self.others:
            for name in names:
                ref = ItemRef(tool, Kind.MCP, name)
                effect = self._later_effect(plan, ref, desired[tool].mcp.get(name))
                if effect:
                    lines.append((tool, name, effect))
        return lines

    def _later_effect(self, plan: Plan, ref: ItemRef, wanted: McpServer | None) -> str | None:
        there = self._member(ref) is not None
        for conflict in plan.conflicts:
            if conflict_ref(conflict) == ref:
                return f"leaves it as it is there, because {conflict.reason}"
        gap = "" if wanted is None or not wanted.enabled else self._gap(ref, wanted)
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
        if there and ref not in plan.wanted and ref.key in self.desired[ref.tool].mcp:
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
        if dict(now.servers) != dict(self.source.servers):  # also what no tool gets
            raise PlanError(f"the shared config changed; {preflight.AGAIN}")
        try:
            for ref, shown in batch.origins.items():
                now = self.adapters[ref.tool].read_mcp(self.env, Scope.GLOBAL).get(ref.key)
                is_same = observer.member(ref) == shown and now == self.server(ref.tool, ref.key)
                if shown is UNKNOWN or not is_same:
                    raise PlanError(f"an item of {ref.tool} changed; {preflight.AGAIN}")
            removed = [r for r, d in batch.decisions.items() if d.choice is Choice.REMOVE_SHARED]
            if removed:
                readings = {t: read_tool(v.adapter, self.env) for t, v in self.views.items()}
                for ref in removed:
                    problems = self._inventory_problems(ref.key, readings)
                    if problems:
                        raise PlanError(f"{'; '.join(problems)}; {preflight.AGAIN}")
        except (ConfigUnreadable, OSError) as exc:
            raise PlanError(f"a tool cannot be read any more; {preflight.AGAIN}") from exc

    def read_back(self, batch: Batch, observer: CliObserver) -> dict[ItemRef, ItemValue]:
        """What the shared config wants of each item now, once the result is proven.

        The engine asks after the last step and before it records anything. `StaleError` makes it
        put everything back.
        """
        try:
            now = load_source(self.env.config_dir, list(self.adapters))
        except SourceError as exc:
            raise StaleError(f"the shared config cannot be read back: {exc}") from exc
        if dict(now.servers) != dict(batch.source.servers):
            raise StaleError("the shared config is not as it was shown")
        desired = desired_all(now, list(self.views))
        for ref in batch.settled:
            wanted = desired[ref.tool].mcp.get(ref.key)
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
    done = {ref for op in plan.executable for ref in (*op.claims, *op.releases)}
    gaps = [op.reason for op in plan.ops if isinstance(op, Unsupported)]
    for ref in approved:
        if ref not in done and ref not in blockers:
            blockers[ref] = gaps or [NOT_WRITTEN]
    return blockers
