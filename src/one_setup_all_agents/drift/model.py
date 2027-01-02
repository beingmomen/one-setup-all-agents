"""The records of the drift model (docs/decisions/0024). Global scope only."""

from __future__ import annotations

import enum
import hashlib
from dataclasses import dataclass

from ..model import ItemRef, Kind, OwnedView, Unknown

#: `origin` of a record when no baseline says which side moved (`engine.baseline.origin`).
ORIGIN_UNKNOWN = "unknown"


class State(enum.Enum):
    """How one item differs. An item that is equal, or absent on both sides, has no state."""

    LOCAL_ONLY = "local_only"
    SHARED_ONLY = "shared_only"
    DIFFERENT = "different"
    UNREADABLE = "unreadable"


class Action(enum.Enum):
    """What a plain `sync` would do to the item's content now."""

    ADD = "add"
    UPDATE = "update"
    REMOVE = "remove"
    NONE = "none"


class Recommendation(enum.Enum):
    SYNC = "sync"
    RESOLVE = "resolve"
    INSPECT = "inspect"
    RECOVER = "recover"
    NONE = "none"


class ItemId(str):
    """An id made by `item_id`. A digest and never user text, so the output mask leaves it alone."""

    __slots__ = ()


def item_id(ref: ItemRef) -> ItemId:
    """The opaque, stable id of an item. `ValueError` when a component cannot be part of one: it
    holds NUL (the separator) or text that has no UTF-8 form."""
    parts = ("global", ref.tool, ref.kind.value, ref.key)
    if any("\0" in part for part in parts):
        raise ValueError("an item id component holds NUL")
    return ItemId(hashlib.sha256("\0".join(parts).encode("utf-8")).hexdigest()[:16])


@dataclass(frozen=True)
class Item:
    """One item as it was observed: the input of the classifier."""

    ref: ItemRef
    member: bytes | None | Unknown  # what `ToolAdapter.raw_member` returned
    view: OwnedView
    owned: bool
    excluded: bool = False  # the shared config leaves this key out for this tool on purpose
    origin: str = ORIGIN_UNKNOWN  # which side moved since both last agreed
    place: str | None = None  # `link_key` of its folder entry, which another tool may share


@dataclass(frozen=True)
class Record:
    """One row of `changes`. `ref` and `owned` are `None` on a kind-wide row."""

    tool: str
    kind: Kind
    ref: ItemRef | None = None
    state: State | None = None
    owned: bool | None = None
    action: Action = Action.NONE
    blockers: tuple[str, ...] = ()
    recommendation: Recommendation = Recommendation.NONE
    origin: str = ORIGIN_UNKNOWN
    disable_blocked: bool = False
    shared_skill_readers: tuple[str, ...] = ()

    @property
    def needs_attention(self) -> bool:
        """The one exit rule of `status`: does this row alone make it exit 2?"""
        return bool(
            self.action is not Action.NONE or self.blockers or self.state is State.UNREADABLE
        )

    @property
    def is_ledger_only(self) -> bool:
        """`sync` would change who is recorded as the owner, and nothing in the tool."""
        return self.action is Action.NONE and self.recommendation is Recommendation.SYNC
