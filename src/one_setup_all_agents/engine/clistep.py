"""The items of the tools: observe one and compare it (docs/decisions/0027).

A `RunCli` step is checked against the item it changes, and a baseline is recorded from what the
tool really holds. The engine does not know the files of a tool. An injected `CliObserver` reads the
item for it, so that nothing here imports an adapter. Only hashes leave this module: the raw member
can hold secrets, so it is never written to the journal or put in a message.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from ..model import UNKNOWN, ItemRef, ItemValue, OwnedView, RunCli, Unknown
from . import fsops

ABSENT_STATE = "absent"
UNKNOWN_STATE = "unknown"
_HASH = re.compile(r"[0-9a-f]{64}")


@dataclass(frozen=True)
class CliObserver:
    """The read-only callbacks that `commands/` builds from the adapters. Nothing is cached."""

    #: Where the tool keeps the item now: the file that its CLI owns.
    storage: Callable[[ItemRef], Path | None]
    #: The stored item with all its fields (`ToolAdapter.raw_member`).
    member: Callable[[ItemRef], bytes | None | Unknown]
    #: That member next to the wanted value, on the fields the adapter owns.
    view: Callable[[ItemRef, bytes | None | Unknown, ItemValue | None], OwnedView]
    #: That member by the rule of an earlier record (`ToolAdapter.local_view`).
    local: Callable[[ItemRef, bytes | None | Unknown, str], bytes | None | Unknown] = (
        lambda _ref, _member, _basis: UNKNOWN
    )
    #: Extra storage checks required by opted-in CLI entries, including after restart.
    guarded_member: Callable[[ItemRef], bytes | None | Unknown] | None = None


@dataclass(frozen=True)
class Observed:
    """One look at an item."""

    storage: str | None
    member: bytes | None | Unknown

    @property
    def state(self) -> str:
        return fingerprint(self.member)


def fingerprint(member: bytes | None | Unknown) -> str:
    """The SHA-256 of a raw member, or a word for proven absence or for an unknown state."""
    if member is UNKNOWN:
        return UNKNOWN_STATE
    return ABSENT_STATE if member is None else hashlib.sha256(member).hexdigest()


def is_known(state: object) -> bool:
    return isinstance(state, str) and (state == ABSENT_STATE or bool(_HASH.fullmatch(state)))


def storage_id(path: Path | None) -> str | None:
    """The identity of the storage at `path`, with links followed. Only a hash, never the path."""
    if path is None:
        return None
    return hashlib.sha256(fsops.resolved(path).encode("utf-8", "surrogatepass")).hexdigest()


def observe(observer: CliObserver | None, ref: ItemRef, *, guarded: bool = False) -> Observed:
    """Look at `ref` now. Whatever goes wrong gives an unknown state, which matches nothing."""
    if observer is None:
        return Observed(None, UNKNOWN)
    try:
        member = observer.guarded_member if guarded else observer.member
        if member is None:
            return Observed(None, UNKNOWN)
        return Observed(storage_id(observer.storage(ref)), member(ref))
    except Exception:
        return Observed(None, UNKNOWN)


def storage(observer: CliObserver | None, ref: ItemRef) -> Path | None:
    """Where the tool keeps `ref`, or None when that is not known."""
    try:
        return None if observer is None else observer.storage(ref)
    except Exception:
        return None


def look(
    observer: CliObserver | None, ref: ItemRef, wanted: ItemValue | None
) -> OwnedView | None:
    """The owned view of `ref` now; None when it cannot be made."""
    try:
        return None if observer is None else observer.view(ref, observer.member(ref), wanted)
    except Exception:
        return None


def mismatch(
    seen: Observed, storage: object, state: object, *, now: str | None = None
) -> str | None:
    """Why the item is not in `state` in that `storage`; None only when both are known and equal.

    `now` is the state to compare when it is not the one just seen: the state the item will be in
    after the newer steps are reversed.
    """
    if seen.storage is None or not is_known(seen.state):
        return "its item cannot be read"
    if seen.storage != storage:
        return "the tool keeps its item in another place now"
    if not is_known(state):
        return "the expected state of its item is not known"
    return None if (now or seen.state) == state else "its item is in another state"


def unverified(observer: CliObserver, op: RunCli, seen: Observed, storage: object) -> str | None:
    """Why the item is not what the step had to make of it; None when it is."""
    problem = mismatch(seen, storage, seen.state)
    if problem:
        return problem
    if op.wanted is None:
        return None if seen.member is None else "its item is still there"
    if seen.member is None:
        return "its item is not there"
    try:
        if not observer.view(op.subject, seen.member, op.wanted).agrees:
            return "its item is not as wanted"
        if op.keeps is not None and not op.keeps(seen.member):
            return "its item lost fields that had to stay"
    except Exception as exc:
        return f"its item cannot be compared ({type(exc).__name__})"
    return None
