"""The baseline of an owned item: how it was when both sides last agreed (docs/decisions/0027).

It is the `basis` of the item's owned view and the SHA-256 of that view, or the word `absent`. The
view itself is never stored. `sync` changes or removes an owned item only when the item still is as
its baseline says; without a valid baseline nobody can tell which side changed.
"""

from __future__ import annotations

from collections.abc import Callable

from ..model import UNKNOWN, ItemRef, ItemValue, Observation, OwnedView, Unknown
from .clistep import CliObserver, fingerprint, is_known, look

_ADVICE = (
    "left alone. Make the tool and the shared config equal, then run `all-agents sync`; "
    "for an MCP server, `all-agents resolve` does that"
)
NEVER_AGREED = (
    "it differs from the shared config, and there is no record that the two were ever equal, so it "
    f"cannot be told which one changed; {_ADVICE}"
)
CHANGED = f"it is not as the last `sync` left it, so somebody changed it in the tool; {_ADVICE}"
UNREADABLE = f"it cannot be told whether somebody changed it in the tool; {_ADVICE}"


def record(basis: str, side: bytes | None | Unknown) -> dict[str, str] | None:
    """The baseline of one side of a view; None when that side is not known."""
    state = fingerprint(side)
    return {"basis": basis, "view": state} if is_known(state) else None


def agreed(view: OwnedView) -> dict[str, str] | None:
    """The baseline to record for an item, or None while its two sides are not proven equal."""
    return record(view.basis, view.local) if view.agrees else None


def observed(
    observer: CliObserver | None, ref: ItemRef, wanted: ItemValue | None
) -> dict[str, str] | None:
    """`agreed` for `ref` as the tool holds it now. `wanted` is None for an item nobody wants."""
    view = look(observer, ref, wanted)
    return None if view is None else agreed(view)


def problem(
    baseline: object, seen: Observation, under: Callable[[str], bytes | None | Unknown]
) -> str | None:
    """Why an owned item may not be changed or removed; None when it is as its baseline says.

    `under(basis)` is the local side by another rule than the one of `seen.view`: the fields that
    count can depend on what the shared config wants now.
    """
    if seen.view.local is UNKNOWN:
        return UNREADABLE
    if not isinstance(baseline, dict) or not is_known(baseline.get("view")):
        return NEVER_AGREED
    basis = baseline.get("basis")
    now = record(basis, seen.view.local if basis == seen.view.basis else under(basis))
    if now is None:
        return UNREADABLE
    return None if now == baseline else CHANGED


def holds(observer: CliObserver | None, ref: ItemRef, baseline: object) -> bool:
    """Is it proven that `ref` is in the tool as its baseline says?"""
    if observer is None:
        return False
    try:
        member = observer.member(ref)
        seen = Observation(member, observer.view(ref, member, None))
        return problem(baseline, seen, lambda basis: observer.local(ref, member, basis)) is None
    except Exception:
        return False


def origin(baseline: object, view: OwnedView) -> str:
    """Which side moved away from the baseline: `local`, `shared`, `both` or `unknown` (0024)."""
    local, shared = record(view.basis, view.local), record(view.basis, view.desired)
    if not isinstance(baseline, dict) or baseline.get("basis") != view.basis:
        return "unknown"
    if local is None or shared is None:
        return "unknown"
    moved = [name for name, now in (("local", local), ("shared", shared)) if now != baseline]
    return "both" if len(moved) == 2 else moved[0] if moved else "unknown"
