"""Classify observed items against the finalized plan (docs/decisions/0024).

Read-only: the file system is asked only whether two link paths are one entry (`fsops.entry_key`).
"""

from __future__ import annotations

from collections.abc import Collection, Sequence
from dataclasses import replace

from ..engine.fsops import entry_key
from ..model import UNKNOWN, Conflict, ItemRef, Kind, Link, Op, Plan, Transfer
from .model import Action, Item, Recommendation, Record, State, item_id

UNUSABLE_NAME = "the name of an item holds characters that cannot be processed"


def conflict_ref(conflict: Conflict) -> ItemRef:
    """The exact item of a conflict (its `key` may be masked)."""
    return conflict.subject or ItemRef(conflict.tool, conflict.kind, conflict.key)


def state_of(item: Item) -> State | None:
    """The drift state of one item, from presence first and then from its two projections."""
    if item.member is UNKNOWN:
        return State.UNREADABLE
    if item.view.desired is None:
        return None if item.member is None else State.LOCAL_ONLY
    if item.member is None:
        return State.SHARED_ONLY
    if item.view.local is UNKNOWN or item.view.desired is UNKNOWN:
        return State.UNREADABLE
    return None if item.view.agrees else State.DIFFERENT


def _moves(plan: Plan) -> list[Op]:
    """The work that changes an item or its owner."""
    return [*plan.executable, *(op for op in plan.ops if isinstance(op, Transfer))]


class PlanEffects:
    """What the finalized plan does to each item, by the claims, releases and paths of its ops.

    A baseline that `sync` would record is not part of it: such an item is equal on both sides."""

    def __init__(self, plan: Plan) -> None:
        self._claims: dict[ItemRef, Op] = {}
        self._releases: dict[ItemRef, Op] = {}
        self._places: dict[str, Link] = {}
        for op in _moves(plan):
            self._claims.update(dict.fromkeys(op.claims, op))
            self._releases.update(dict.fromkeys(op.releases, op))
            if isinstance(op, Link):
                self._places[entry_key(op.link)] = op

    def on(self, item: Item) -> tuple[Action, bool]:
        """The change of the item's content, and whether `sync` touches its ownership record."""
        op = self._claims.get(item.ref) or self._releases.get(item.ref)
        ours = op is not None
        if op is None and item.place is not None:  # another tool's op on a shared folder entry
            op = self._places.get(item.place)
        if item.ref.kind is Kind.SKILLS and (op is None or isinstance(op, Transfer)):
            switch = replace(item.ref, kind=Kind.SKILL_SWITCHES)
            if switch in self._claims or switch in self._releases:
                return Action.UPDATE, True
        if op is None or isinstance(op, Transfer):  # only the ownership moves
            return Action.NONE, ours
        writes = item.ref in op.claims or (isinstance(op, Link) and op.target is not None)
        if writes:
            return (Action.ADD if item.member is None else Action.UPDATE), ours
        return (Action.NONE if item.member is None else Action.REMOVE), ours


def _recommend(record: Record, *, ownership: bool, unfinished: bool) -> Recommendation:
    from .resolve import choices_for

    # where `sync` does not help: is there anything that a person can choose for this item?
    stuck = Recommendation.RESOLVE if choices_for(record) else Recommendation.INSPECT
    if record.blockers or record.state is State.UNREADABLE:
        advice = stuck
    elif record.action is not Action.NONE or ownership:
        advice = Recommendation.SYNC
    elif record.state in (State.DIFFERENT, State.SHARED_ONLY):
        advice = stuck  # no op and no reason
    else:
        advice = Recommendation.NONE
    if unfinished and advice is not Recommendation.NONE:
        return Recommendation.RECOVER  # nothing can be written before that
    return advice


def kind_record(
    tool: str,
    kind: Kind,
    *,
    state: State | None = None,
    action: Action = Action.NONE,
    blockers: Sequence[str] = (),
    unfinished: bool = False,
) -> Record:
    """A row for a problem that no single member explains."""
    row = Record(tool, kind, state=state, action=action, blockers=tuple(blockers))
    return replace(row, recommendation=_recommend(row, ownership=False, unfinished=unfinished))


def classify(
    items: Collection[Item], plan: Plan, *, kinds: Collection[tuple[str, Kind]], unfinished: bool
) -> list[Record]:
    """The records of `items`, all from the same finalized `plan`.

    `kinds` are the (tool, kind) pairs the items were observed for. A conflict there that names no
    observed item becomes a kind-wide row, so that it is never lost.
    """
    effects = PlanEffects(plan)
    protected = {c.subject for c in plan.conflicts if c.disable_blocked}
    known = {item.ref for item in items}
    blockers: dict[ItemRef, list[str]] = {}
    general: dict[tuple[str, Kind], list[str]] = {}
    for conflict in plan.conflicts:
        ref = conflict_ref(conflict)
        if ref.kind is Kind.SKILL_SWITCHES:
            ref = replace(ref, kind=Kind.SKILLS)
        if ref in known:
            blockers.setdefault(ref, []).append(conflict.reason)
        elif (ref.tool, ref.kind) in kinds:
            general.setdefault((ref.tool, ref.kind), []).append(conflict.reason)

    records = []
    unusable = set()
    for item in items:
        state = state_of(item)
        action, ownership = effects.on(item)
        readers = plan.skill_exclusion_gaps.get(item.ref, ())
        reasons = tuple(blockers.get(item.ref, ()))
        if readers:
            reasons += (f"ineffective: folder shared with {', '.join(readers)}",)
        if item.excluded and not (item.owned or reasons or ownership):
            continue
        if state is None and not (reasons or (ownership and action is not Action.NONE)):
            continue
        try:
            item_id(item.ref)
        except ValueError:
            unusable.add((item.ref.tool, item.ref.kind))
            continue
        row = Record(
            tool=item.ref.tool,
            kind=item.ref.kind,
            ref=item.ref,
            state=state,
            owned=item.owned,
            action=action,
            blockers=tuple(reasons),
            origin=item.origin,
            disable_blocked=item.ref in protected,
            shared_skill_readers=readers,
        )
        advice = _recommend(row, ownership=ownership, unfinished=unfinished)
        records.append(replace(row, recommendation=advice))
    records += [
        kind_record(tool, kind, blockers=reasons, unfinished=unfinished)
        for (tool, kind), reasons in general.items()
    ]
    records += [
        kind_record(
            tool, kind, state=State.UNREADABLE, blockers=[UNUSABLE_NAME], unfinished=unfinished
        )
        for tool, kind in sorted(unusable, key=lambda pair: (pair[0], pair[1].value))
    ]
    return records


def classify_kind(
    tool: str, kind: Kind, plan: Plan, present: Collection[str], *, unfinished: bool
) -> Record | None:
    """The compatibility row of an adapter that cannot tell its items apart (no `raw_member`).

    It says what the coarse summary of the kind says: any op or conflict counts. `present` holds
    the item keys the reader found. `None` when there is nothing to do.
    """
    actions = set()
    for op in _moves(plan):
        for ref in op.claims:
            if (ref.tool, ref.kind) == (tool, kind):
                actions.add(Action.UPDATE if ref.key in present else Action.ADD)
        for ref in op.releases:
            if (ref.tool, ref.kind) == (tool, kind):
                kept = isinstance(op, (Link, Transfer)) and op.target is not None
                actions.add(Action.UPDATE if kept else Action.REMOVE)
    blockers = [c.reason for c in plan.conflicts if (c.tool, c.kind) == (tool, kind)]
    if not actions and not blockers:
        return None
    action = actions.pop() if len(actions) == 1 else Action.UPDATE if actions else Action.NONE
    return kind_record(tool, kind, action=action, blockers=blockers, unfinished=unfinished)
