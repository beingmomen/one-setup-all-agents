"""The user-facing `undo` command: reverse operations from the journal."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from .._core.mask import mask_text
from ..model import Env
from . import backup, clistep, fsops, journal, revert
from .apply import recover_locked
from .errors import RevertError, undo_command
from .lock import engine_lock
from .revert import drifted_paths, left_path_alone
from .runcli import Runner, default_runner


@dataclass
class UndoResult:
    """The outcome of reversing the most recent operation."""

    op_id: str
    label: str
    reverted_entries: list[int]
    recovered: list[str]
    undo_op_id: str
    remaining: int
    reverted_descriptions: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    skipped_cli: list[dict] = field(default_factory=list)
    acknowledged_cli: list[tuple[str, int, str]] = field(default_factory=list)


def _descriptions(target: journal.Operation, entries: list[dict]) -> list[str]:
    """What was put back, for the person. `entries` are the reversed ones of `target`."""
    if target.is_ledger_only:
        return ["no tool was changed: only what all-agents had recorded was put back"]
    return [e["description"] for e in entries if e.get("description")]


def _acknowledged(target: journal.Operation) -> list[tuple[str, int, str]]:
    return [
        (target.id, e["seq"], "inverse" if e["revert_acknowledged"] == "inverse" else "forward")
        for e in target.entries
        if e.get("revert_acknowledged")
    ]


def _recovered_result(state_dir: Path, recovered: list[str]) -> UndoResult:
    interrupted_undo = None
    target_of_undo = None
    acknowledged_cli = []
    skipped_cli = []
    seen_targets = set()
    for op_id in recovered:
        op = journal.load(state_dir, op_id)
        target = op
        if op.kind == "undo" and op.undoes:
            target = journal.load(state_dir, op.undoes)
            if interrupted_undo is None:
                interrupted_undo, target_of_undo = op, target
        if target.id in seen_targets:
            continue
        seen_targets.add(target.id)
        acknowledged_cli.extend(_acknowledged(target))
        skipped_cli.extend({"description": d} for d in target.data.get("skipped_entries", ()))

    reverted_entries = [
        e for e in target_of_undo.entries
        if e.get("reverted") and not (e.get("revert_acknowledged") or e.get("revert_skipped"))
    ] if target_of_undo is not None else []
    prune_warnings = journal.prune(state_dir)
    return UndoResult(
        op_id=target_of_undo.id if target_of_undo is not None else "",
        label=target_of_undo.label if target_of_undo is not None else "",
        reverted_entries=[e["seq"] for e in reverted_entries],
        recovered=recovered,
        undo_op_id=interrupted_undo.id if interrupted_undo is not None else "",
        remaining=len(journal.list_undoable(state_dir)),
        reverted_descriptions=(
            _descriptions(target_of_undo, reverted_entries) if target_of_undo is not None else []
        ),
        warnings=list(prune_warnings),
        skipped_cli=skipped_cli,
        acknowledged_cli=acknowledged_cli,
    )


def undo(
    env: Env,
    *,
    force: bool = False,
    recover_id: str | None = None,
    run_cli: Runner | None = None,
    lock_timeout: float = 0.0,
    warn: Callable[[str], None] | None = None,
    observer: clistep.CliObserver | None = None,
) -> UndoResult | None:
    """Reverse the most recent undoable operation (status `done` and kind != `undo`).

    If an operation is unfinished, only recovery is performed. If `recover_id` is supplied,
    it must identify an unfinished operation. When `force` is False, drift in any
    affected path refuses the revert with `RevertError`. When `force` is True, safety copies
    of current path states are recorded in the undo operation's journal. `observer` reads the items
    of the CLI steps: without it, or when an item is not as its step left it, no inverse command
    runs, also when `force` is True (`revert.check_cli`). `warn` receives a warning about the state
    directory itself (`engine_lock`) or about CLI steps that cannot be checked, before anything is
    reverted.
    """
    runner = run_cli or default_runner(env)
    with engine_lock(env.state_dir, timeout=lock_timeout, warn=warn):
        # (a) Recover unfinished operations
        recovered = recover_locked(
            env, runner, force=force, recover_id=recover_id, observer=observer, warn=warn
        )

        if recovered:
            return _recovered_result(env.state_dir, recovered)

        # (b) Get undoable operations
        undoable = journal.list_undoable(env.state_dir)
        if not undoable:
            return None

        # (c) Target newest undoable operation
        target_id = undoable[0]["id"]
        target_op = journal.load(env.state_dir, target_id)

        # (d) Preflight: the items of the CLI steps, then the paths. `force` overrides drift of a
        # path only when no step is acknowledged as put back by hand (docs/decisions/0022).
        by_hand = revert.check_cli(env, target_op, observer, force=force)
        pending = [e for e in target_op.entries if not e.get("reverted")]
        revert.check_pinned_routes(target_op)
        if not force or by_hand:
            records, which = revert.drifted_records(env, target_op)
            drifted = drifted_paths(pending) + records
            if drifted:
                names = ", ".join(str(p) for p in drifted) + which
                raise RevertError(
                    f"operation {target_op.id}: these paths changed since it ran, "
                    f"nothing was reverted: {names}",
                    op_id=target_op.id,
                    drifted=drifted,
                    manual_recovery=bool(by_hand),
                    inspection_required=bool(by_hand),
                    resume=undo_command(env, "--force") if by_hand else None,
                )

        # Validate and describe every path BEFORE journal.begin
        # If any path causes BackupError, it is raised BEFORE the undo operation
        # is created on disk, keeping disk and journal untouched.
        path_states: list[tuple[dict, Path | None, dict | None]] = []
        for entry in pending:
            entry_type = entry.get("type")
            if entry_type in ("edit_file", "link") and not left_path_alone(entry):
                p = Path(entry.get("real_path") or entry.get("path"))
                current_state = backup.describe(p)
                path_states.append((entry, p, current_state))
            else:
                path_states.append((entry, None, None))

        # (e) Create undo operation and record safety copies
        undo_op = journal.begin(
            env.state_dir,
            f"undo {target_op.id}",
            kind="undo",
            undoes=target_op.id,
        )

        slot = 1
        for entry, p, current_state in path_states:
            entry_type = entry.get("type")
            if entry_type in ("edit_file", "link") and p is not None and current_state is not None:
                if current_state["state"] in ("file", "copy_tree"):
                    if entry.get("pinned_path"):
                        fsops.check_pinned(p)
                    before = backup.capture(
                        env.state_dir, undo_op.id, p, slot, current=current_state
                    )
                else:
                    before = current_state
                undo_op.append(
                    {
                        "seq": slot,
                        "type": entry_type,
                        "path": str(p),
                        "before": before,
                        "after": entry.get("before"),
                        "status": journal.ENTRY_DONE,
                    }
                )
                slot += 1

        # (f) Execute revert
        try:
            if target_op.status != journal.UNDONE:
                target_op.data["pending_revert"] = True
                target_op.save()
            report = revert.revert_locked(
                env,
                target_op,
                runner,
                force=force,
                recovery_id=undo_op.id,
                observer=observer,
                warn=warn,
            )
            undo_op.set_status(journal.DONE)
            undo_op.data["pending_revert"] = False
            undo_op.save()
            target_op.data["pending_revert"] = False
            target_op.save()
        except BaseException as exc:
            undo_op.set_status(
                journal.FAILED,
                error=mask_text(f"{type(exc).__name__}: {exc}"),
                pending_revert=True,
            )
            if target_op.status != journal.UNDONE:
                target_op.data["pending_revert"] = True
                target_op.save()
            else:
                target_op.data["pending_revert"] = False
                target_op.save()
            raise

        prune_warnings = journal.prune(env.state_dir)

        # (h) Count remaining
        remaining = len(journal.list_undoable(env.state_dir))

        reverted_descriptions = _descriptions(
            target_op, [e for e in target_op.entries if e.get("seq") in report.reverted]
        )

        # (i) Return UndoResult
        return UndoResult(
            op_id=target_op.id,
            label=target_op.label,
            reverted_entries=report.reverted,
            recovered=recovered,
            undo_op_id=undo_op.id,
            remaining=remaining,
            reverted_descriptions=reverted_descriptions,
            warnings=list(prune_warnings),
            skipped_cli=report.skipped_cli,
            acknowledged_cli=_acknowledged(target_op),
        )
