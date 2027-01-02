"""An exact match suppresses only the session notice (ADR 0025)."""

from ..engine.clistep import fingerprint, is_known
from ..model import UNKNOWN
from .model import Item


def signature(item: Item) -> dict[str, str] | None:
    if item.excluded or item.member is UNKNOWN:
        return None
    local = fingerprint(item.view.local)
    shared = fingerprint(item.view.desired)
    if not is_known(local) or not is_known(shared):
        return None
    return {"basis": item.view.basis, "local": local, "shared": shared}
