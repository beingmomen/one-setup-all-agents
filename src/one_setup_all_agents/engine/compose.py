"""Read-only preparation of cooperating edits of one tool file (decision 0041)."""

from __future__ import annotations

import hashlib
import os
import stat
from collections.abc import Sequence
from dataclasses import dataclass, replace
from pathlib import Path

from .._core.mask import mask_name, mask_text
from ..model import SOURCE_SCOPE, Conflict, EditFile, ItemRef, Kind
from . import fsops
from .errors import PlaceError, StaleError


def _digest(data: bytes | None) -> str | None:
    return None if data is None else hashlib.sha256(data).hexdigest()


@dataclass(frozen=True, repr=False)
class Frozen:
    """Only this callable survives preparation. Keep the evidence out of the journal."""

    routes: tuple[Path, ...]
    target: Path
    expected: str | None
    result: bytes

    def __call__(self, current: bytes | None) -> bytes:
        if _digest(current) != self.expected:
            raise StaleError("the file changed since the preview. Run the command again")
        return self.result


def physical(path: Path) -> Path:
    """Resolve the longest existing prefix strictly. Missing directories are fine, dangling
    links (including parents) and non-regular files are not. Never use a folded key for I/O."""
    prefix = path
    missing = []
    while True:
        try:
            prefix.lstat()
            break
        except FileNotFoundError:
            if prefix == prefix.parent or prefix.name == "..":
                raise
            missing.append(prefix.name)
            prefix = prefix.parent
    real = Path(os.path.realpath(prefix, strict=True))
    mode = real.stat().st_mode
    if missing:
        if not stat.S_ISDIR(mode):
            raise NotADirectoryError
        return real.joinpath(*reversed(missing))
    if not stat.S_ISREG(mode):
        raise OSError("not a regular file")
    return real


def in_source(keys: Sequence[str], config_dir: Path) -> bool:
    source = fsops.entry_key(os.path.realpath(config_dir))
    return any(key == source or key.startswith(source + os.sep) for key in keys)


def prepare_group(
    edits: Sequence[EditFile], keys: Sequence[str], config_dir: Path
) -> tuple[Path, bytes | None]:
    """Require a complete same-tool group, including every spelling of the destination."""
    first = edits[0]
    if any(op.expect_sha256 != first.expect_sha256 for op in edits):
        raise StaleError("file edits saw different versions. Run the command again")
    refs = [ref for op in edits for ref in (*op.claims, *op.releases)]
    pairs = {(ref.tool, ref.kind) for ref in refs} | {pair for op in edits for pair in op.affected}
    tools = {tool for tool, _ in pairs}
    if (
        len(tools) != 1
        or SOURCE_SCOPE in tools
        or any(kind is Kind.INSTRUCTIONS for _, kind in pairs)
        or in_source(keys, config_dir)
        or any(not (op.claims or op.releases) or not callable(op.postcondition) for op in edits)
    ):
        raise PlaceError(
            f"{first.path}: edits of one place on disk cannot be combined; nothing was written",
            edits,
        )
    releases = [ref for op in edits for ref in op.releases]
    if len(set(releases)) != len(releases) or set(releases).intersection(
        ref for op in edits for ref in op.claims
    ):
        raise PlaceError("a removed item has another change; nothing was written", edits)
    if any(op.mode != first.mode for op in edits):
        raise PlaceError("the edits require different file modes; nothing was written", edits)
    if (
        not fsops.IS_WINDOWS
        and first.expect_sha256 is None
        and first.mode is not None
        and not first.mode & stat.S_IRUSR
    ):
        raise PlaceError("the owner must be able to read the new file; nothing was written", edits)
    try:
        targets = [physical(Path(op.path)) for op in edits]
        if any(fsops.entry_key(target) != keys[1] for target in targets):
            raise OSError
    except (OSError, ValueError) as exc:
        raise PlaceError("cannot determine a safe regular file for the edits", edits) from exc
    return targets[0], _original(edits, targets[0])


def _original(edits: Sequence[EditFile], target: Path) -> bytes | None:
    try:
        data = target.read_bytes()
    except FileNotFoundError:
        data = None
    except OSError as exc:
        raise PlaceError("cannot read the file for the edits; nothing was written", edits) from exc
    if _digest(data) != edits[0].expect_sha256:
        raise StaleError("the file changed since it was planned. Run the command again")
    return data


def _blocked(edits: Sequence[EditFile], failed: Sequence[EditFile]) -> list[Conflict]:
    bad = {ref for op in failed for ref in (*op.claims, *op.releases)}
    paths: dict[ItemRef, Path] = {}
    for op in edits:
        for ref in (*op.claims, *op.releases):
            paths.setdefault(ref, op.path)
    return [
        Conflict(
            ref.tool,
            ref.kind,
            mask_name(ref.key),
            "the edit could not be verified"
            if ref in bad
            else "not written because another edit of this file could not be verified",
            path,
            subject=ref,
        )
        for ref, path in paths.items()
    ]


def compose_edit_files(
    edits: Sequence[EditFile], target: Path, current: bytes | None
) -> list[EditFile | Conflict]:
    """Run an already checked group in encounter order. No callback error text escapes."""
    for op in edits:
        try:
            current = op.transform(current)
        except Exception:
            return _blocked(edits, [op])
        if not isinstance(current, bytes):
            return _blocked(edits, [op])

    failed = []
    for op in edits:
        try:
            if op.postcondition(current) is True:
                continue
        except Exception:
            pass
        failed.append(op)
    if failed:
        return _blocked(edits, failed)

    first = edits[0]
    return [
        replace(
            first,
            transform=Frozen(tuple(op.path for op in edits), target, first.expect_sha256, current),
            postcondition=None,
            description="; ".join(mask_text(op.description) for op in edits),
            claims=tuple(dict.fromkeys(ref for op in edits for ref in op.claims)),
            releases=tuple(ref for op in edits for ref in op.releases),
            affected=tuple(dict.fromkeys(pair for op in edits for pair in op.affected)),
            sensitive=any(op.sensitive for op in edits),
        )
    ]
