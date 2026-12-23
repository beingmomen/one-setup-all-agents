"""Put an operation's changes back from its journal (the engine under `undo`).

Guarantee and drift rules are in docs/decisions/0005; the details of this implementation are in
0010 and 0018. This is the LOW-LEVEL revert used by the automatic revert of a failed run, by crash
recovery and by the `undo` command.

Behavior:

- Entries are reversed in the opposite order of execution.
- Drift preflight (the default and, for now, the only mode): every path of every entry that is
  still to be reverted is compared with the state the journal recorded. If any path differs
  (the tool or the user changed it since), NOTHING is changed, the paths are reported, and
  `RevertError` is raised.
- An entry that changed nothing at its path (an ownership transfer of a shared link, 0027) is not
  part of that check, and its path is not written, also under `force`.
- A restore that a killed process left half done is settled first (0035), so the preflight sees
  the path as it was before or after it.
- A verified `RunCli` entry is reversed by running its inverse. A planned or failed CLI
  entry requires manual inspection because the tool may have changed its configuration.
- Each entry is marked `reverted` in the journal as soon as it is put back, so an interrupted
  revert resumes where it stopped.
- The operation's ownership delta is reversed in the ledger (set arithmetic, safe to repeat).
- Folders the operation created are removed when empty.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from .._core.mask import mask_args, mask_text
from ..model import Env
from . import backup, fsops, journal
from .errors import BackupError, RevertError, recovery_command
from .lock import engine_lock
from .runcli import Runner, default_runner

_PATH_TYPES = ("edit_file", "link")


@dataclass
class RevertReport:
    """What a revert did, by entry sequence number."""

    op_id: str
    reverted: list[int] = field(default_factory=list)
    skipped: list[int] = field(default_factory=list)  # nothing to put back
    skipped_cli: list[dict] = field(default_factory=list)


def _entry_path(entry: dict) -> Path:
    return Path(entry.get("real_path") or entry["path"])


def left_path_alone(entry: dict) -> bool:
    """True for an entry that never changed its path: a write that was refused, an ownership
    transfer, or a link that already was as wanted. Undoing it does not touch the path either,
    whatever is there by now. An equal copy proves nothing: a copy is always made again."""
    if entry.get("effect") == "none":
        return True
    before, after = entry.get("before"), entry.get("after")
    return (
        entry["type"] == "link"
        and before is not None
        and before["state"] != "copy_tree"
        and "expected_after" not in entry
        and backup.states_match(before, after)
    )


def _allowed_states(entry: dict) -> list[dict]:
    """The states a path may be in now without that counting as drift."""
    allowed = [s for s in (entry.get("after"), entry.get("before")) if s is not None]
    if entry["status"] != journal.ENTRY_DONE and entry["type"] == "link":
        allowed.append({"state": "absent"})  # a link replace removes first, then creates
    return allowed


def drifted_paths(entries: list[dict]) -> list[Path]:
    """Paths whose current state is neither what the journal recorded nor what it started from."""
    drifted = []
    for entry in entries:
        if entry["type"] not in _PATH_TYPES or entry.get("before") is None:
            continue
        if left_path_alone(entry):
            continue
        path = _entry_path(entry)
        try:
            current = backup.describe(path)
        except BackupError:
            drifted.append(path)
            continue
        if not any(backup.states_match(current, state) for state in _allowed_states(entry)):
            drifted.append(path)
    return drifted


def settle_interrupted(op: journal.Operation) -> None:
    """Clear up after a revert of `op` that was killed while it replaced a path (0035).

    Raises `RevertError`, with nothing lost, when a path has a new entry since then.
    """
    for entry in sorted(op.entries, key=lambda e: e["seq"], reverse=True):
        if entry.get("reverted") or entry["type"] not in _PATH_TYPES or not entry.get("before"):
            continue
        try:
            backup.settle(op.id, _entry_path(entry), entry["before"])
        except (BackupError, OSError) as exc:
            raise RevertError(f"operation {op.id}: {mask_text(str(exc))}", op_id=op.id) from exc


def _unverified_cli(entry: dict) -> bool:
    return entry["type"] == "run_cli" and entry["status"] != journal.ENTRY_DONE


def _ambiguous_cli(entry: dict) -> str | None:
    if entry.get("inverse_started"):
        return "inverse"
    if _unverified_cli(entry):
        return "forward"
    return None


def _inspection_required(
    entry: dict, report: RevertReport, recovery_id: str, detail: str = "",
) -> RevertError:
    desc = mask_text(entry.get("description") or "unknown CLI step")
    phase = _ambiguous_cli(entry)
    return RevertError(
        f"operation {report.op_id}: the outcome of the {phase} command for CLI entry "
        f"{entry['seq']} ({desc}) is unknown{detail}. Ensure the child process has stopped, "
        "inspect the affected CLI step and restore its state from immediately before the "
        f"original forward step, then run `{recovery_command(recovery_id, force=True)}` "
        "to acknowledge manual recovery",
        op_id=report.op_id,
        partial=bool(report.reverted),
        manual_recovery=True,
        inspection_required=True,
    )


def _run_inverse(entry: dict, runner: Runner, report: RevertReport, *, force: bool) -> None:
    seq = entry["seq"]
    shown = mask_args(entry["inverse_argv"][:3])
    try:
        exit_code = runner(list(entry["inverse_argv"]))
    except Exception as exc:
        if not force:
            raise RevertError(
                f"entry {seq}: the inverse command {shown} could not run ({type(exc).__name__})",
                op_id=report.op_id,
                partial=bool(report.reverted),
            ) from exc
        exit_code = -1
    if exit_code == 0:
        report.reverted.append(seq)
        return
    if force:
        desc = entry.get("description") or f"entry #{seq}"
        entry["revert_skipped"] = True
        entry["revert_note"] = f"skipped failing inverse command: {desc}"
        return
    raise RevertError(
        f"entry {seq}: the inverse command {shown} exited with code {exit_code}",
        op_id=report.op_id,
        partial=bool(report.reverted),
    )


def _revert_path_entry(env: Env, op_id: str, entry: dict, report: RevertReport) -> None:
    before = entry.get("before")
    if before is None:
        report.skipped.append(entry["seq"])  # failed before anything was captured or changed
        return
    path = _entry_path(entry)
    if left_path_alone(entry) or backup.states_match(backup.describe(path), before):
        report.skipped.append(entry["seq"])
    else:
        backup.restore(env.state_dir, op_id, path, before)
        report.reverted.append(entry["seq"])
    fsops.remove_empty_dirs([Path(p) for p in entry.get("created_dirs", ())])


def revert_entries(
    env: Env,
    op: journal.Operation,
    runner: Runner,
    *,
    force: bool = False,
    recovery_id: str | None = None,
) -> RevertReport:
    """Revert every entry of `op` not yet reverted. The caller holds the engine lock.

    Raises `RevertError`: with `drifted` set and nothing changed, or `partial` when it stopped
    half way. Does not set the final operation status; the caller does.
    """
    report = RevertReport(op.id)
    pending = [e for e in op.entries if not e.get("reverted")]
    ambiguous_entry = next((entry for entry in reversed(pending) if _ambiguous_cli(entry)), None)
    if ambiguous_entry is not None and not force:
        op.data["pending_revert"] = True
        op.save()
        raise _inspection_required(ambiguous_entry, report, recovery_id or op.id)
    settle_interrupted(op)
    # Acknowledging an ambiguous step must not override safety checks on earlier entries.
    manual_recovery = any(_ambiguous_cli(e) for e in op.entries)
    if not force or manual_recovery:
        drifted = drifted_paths(pending)
        if drifted:
            names = ", ".join(str(p) for p in drifted)
            raise RevertError(
                f"operation {op.id}: these paths changed since it ran, "
                f"nothing was reverted: {names}",
                op_id=op.id,
                drifted=drifted,
                manual_recovery=manual_recovery,
                inspection_required=ambiguous_entry is not None,
                recovery_id=recovery_id,
            )
    op.data["pending_revert"] = True
    op.save()
    for entry in sorted(pending, key=lambda e: e["seq"], reverse=True):
        try:
            if entry["type"] == "run_cli":
                phase = _ambiguous_cli(entry)
                if phase:
                    entry["revert_acknowledged"] = phase
                    action = "inverse not retried" if phase == "inverse" else "no inverse executed"
                    entry["revert_note"] = f"manual recovery acknowledged; {action}"
                else:
                    if manual_recovery:
                        entry["inverse_started"] = True
                        op.save()
                    try:
                        _run_inverse(entry, runner, report, force=force and not manual_recovery)
                    except RevertError as exc:
                        if manual_recovery:
                            raise _inspection_required(
                                entry, report, recovery_id or op.id, f" ({exc})",
                            ) from exc
                        raise
            else:
                _revert_path_entry(env, op.id, entry, report)
        except RevertError:
            op.save()
            raise
        except Exception as exc:
            op.save()
            raise RevertError(
                f"operation {op.id}: entry {entry['seq']} "
                f"({mask_text(entry.get('description', ''))}) could not be put back: "
                f"{type(exc).__name__}: {mask_text(str(exc))}",
                op_id=op.id,
                partial=bool(report.reverted),
            ) from exc
        entry["reverted"] = True
        entry.pop("inverse_started", None)
        op.save()
    journal.revert_owned(env.state_dir, op.data.get("owned_delta"))
    op.data["pending_revert"] = False
    report.skipped_cli = [e for e in op.entries if e.get("revert_skipped")]
    if report.skipped_cli:
        skipped_names = [e.get("description") or f"entry #{e['seq']}" for e in report.skipped_cli]
        op.data["skipped_entries"] = skipped_names
        op.data["note"] = f"skipped entries: {', '.join(skipped_names)}"
    op.save()
    return report


def revert_operation(
    env: Env,
    op_id: str,
    *,
    force: bool = False,
    run_cli: Runner | None = None,
    lock_timeout: float = 0.0,
) -> RevertReport:
    """Put back everything operation op_id changed, taking the engine lock.

    Works on an operation that is done (it becomes undone), open after a crash (it becomes
    failed, marked recovered), or failed with a revert that did not finish. Anything else
    is refused. Raises RevertError on drift (nothing changed) or when it stops half way.
    """
    runner = run_cli or default_runner(env)
    with engine_lock(env.state_dir, timeout=lock_timeout):
        op = journal.load(env.state_dir, op_id)
        return revert_locked(env, op, runner, force=force)


def revert_locked(
    env: Env,
    op: journal.Operation,
    runner: Runner,
    *,
    force: bool = False,
    recovery_id: str | None = None,
) -> RevertReport:
    """`revert_operation` for a caller that already holds the lock."""
    status = op.status
    unfinished = status == journal.FAILED and op.data.get("pending_revert")
    if status not in (journal.OPEN, journal.DONE) and not unfinished:
        raise RevertError(f"operation {op.id} is {status}; there is nothing to revert", op_id=op.id)
    report = revert_entries(env, op, runner, force=force, recovery_id=recovery_id)
    note = None
    if report.skipped_cli:
        skipped_names = [e.get("description") or f"entry #{e['seq']}" for e in report.skipped_cli]
        note = f"skipped entries: {', '.join(skipped_names)}"
    if status == journal.DONE:
        extra = {"reverted_at": journal.now_iso()}
        if note:
            extra["note"] = note
            extra["skipped_entries"] = [
                e.get("description") or f"entry #{e['seq']}" for e in report.skipped_cli
            ]
        op.set_status(journal.UNDONE, **extra)
    else:
        extra = {"recovered": True, "pending_revert": False}
        if note:
            extra["note"] = note
            extra["skipped_entries"] = [
                e.get("description") or f"entry #{e['seq']}" for e in report.skipped_cli
            ]
        op.set_status(journal.FAILED, **extra)
    return report
