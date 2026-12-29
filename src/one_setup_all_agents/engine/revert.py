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
- A verified `RunCli` entry is reversed by running its inverse, and only when its item is still
  exactly as the entry left it, in the same storage (0027). This is checked for all items before
  any path is put back, and again right before each inverse. A mismatch, or an item that cannot be
  read, never runs an inverse, also under `force`.
- `inverse_started` is saved before an inverse runs. The inverse is done when it exits with 0 and
  the item reads as before the entry. An inverse that was provably not started
  (`NotLaunchedError`) clears the mark again and stops the revert, and the next one retries it;
  anything else is ambiguous.
- An ambiguous step (a planned or failed command, or a started inverse) requires manual
  inspection, because the tool may have changed its configuration. `force` acknowledges that the
  user has put the item back by hand: the engine checks that it is so, and runs no inverse.
- A command that was never launched (`effect` is "none") is neither ambiguous nor reversed.
- Entries of a format-1 journal do not say which item they change. They are reversed without these
  checks, with one warning.
- Each entry is marked `reverted` in the journal as soon as it is put back, so an interrupted
  revert resumes where it stopped.
- What the operation changed in the ledger is reversed in one write, chosen by what its journal
  records (0027): the rows of its `tables`, or the `owned_delta` of an older version. A row that has
  neither its value from before nor from after the operation counts as drift, like a changed path.
- Folders the operation created are removed when empty.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from .._core.mask import mask_args, mask_name, mask_text
from ..model import Env, ItemRef, Kind
from . import backup, clistep, fsops, journal
from .errors import BackupError, NotLaunchedError, RevertError, recovery_command, undo_command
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


def _check_pinned_entry(entry: dict) -> None:
    """A refused file write may still have created directories that need cleanup."""
    if not entry.get("pinned_path") or entry.get("reverted"):
        return
    if not left_path_alone(entry):
        if not entry.get("real_path"):
            raise BackupError("the journal has no physical path for a pinned edit")
        fsops.check_pinned(Path(entry["real_path"]))
    for directory in entry.get("created_dirs", ()):
        fsops.check_pinned(Path(directory), directory=True)


def check_pinned_routes(op: journal.Operation) -> None:
    """Check the whole batch before any safety copy or interrupted restore, even under force."""
    try:
        for entry in op.entries:
            _check_pinned_entry(entry)
    except BackupError as exc:
        raise RevertError(f"operation {op.id}: {mask_text(str(exc))}", op_id=op.id) from exc


def drifted_paths(entries: list[dict]) -> list[Path]:
    """Paths whose current state is neither what the journal recorded nor what it started from."""
    drifted = []
    for entry in entries:
        if entry["type"] not in _PATH_TYPES or entry.get("before") is None:
            continue
        path = _entry_path(entry)
        try:
            _check_pinned_entry(entry)
            if left_path_alone(entry):
                continue
            current = backup.describe(path)
        except BackupError:
            drifted.append(path)
            continue
        if not any(backup.states_match(current, state) for state in _allowed_states(entry)):
            drifted.append(path)
    return drifted


def drifted_records(env: Env, op: journal.Operation) -> tuple[list[Path], str]:
    """Drift of what `op` changed in the ledger: the ledger file and the items, or `([], "")`."""
    items = journal.drifted_rows(env.state_dir, op.data)
    if not items:
        return [], ""
    names = ", ".join(f"{tool} {kind} '{mask_name(key)}'" for tool, kind, key in items)
    return [journal.ledger_path(env.state_dir)], f" (its records of {names})"


def settle_interrupted(op: journal.Operation) -> None:
    """Clear up after a revert of `op` that was killed while it replaced a path (0035).

    Raises `RevertError`, with nothing lost, when a path has a new entry since then.
    """
    check_pinned_routes(op)
    for entry in sorted(op.entries, key=lambda e: e["seq"], reverse=True):
        if entry.get("reverted") or entry["type"] not in _PATH_TYPES or not entry.get("before"):
            continue
        pinned = entry.get("pinned_path", False)
        if pinned and left_path_alone(entry):
            continue
        try:
            backup.settle(op.id, _entry_path(entry), entry["before"], pinned=pinned)
        except (BackupError, OSError) as exc:
            raise RevertError(f"operation {op.id}: {mask_text(str(exc))}", op_id=op.id) from exc


def _unverified_cli(entry: dict) -> bool:
    return (
        entry["type"] == "run_cli"
        and entry["status"] != journal.ENTRY_DONE
        and entry.get("effect") != "none"
    )


def _ambiguous_cli(entry: dict) -> str | None:
    if entry.get("inverse_started"):
        return "inverse"
    if _unverified_cli(entry):
        return "forward"
    return None


def _force_command(env: Env, op: journal.Operation, recovery_id: str | None) -> str:
    """The command that acknowledges manual recovery of `op`."""
    if recovery_id is None and op.status == journal.DONE:
        return undo_command(env, "--force")
    return recovery_command(env, recovery_id or op.id, force=True)


def _inspection_required(
    env: Env,
    op: journal.Operation,
    entry: dict,
    recovery_id: str | None,
    detail: str = "",
    *,
    partial: bool = False,
) -> RevertError:
    desc = mask_text(entry.get("description") or "unknown CLI step")
    phase = _ambiguous_cli(entry)
    return RevertError(
        f"operation {op.id}: the outcome of the {phase} command for CLI entry "
        f"{entry['seq']} ({desc}) is unknown{detail}. Ensure the child process has stopped, "
        "inspect the affected CLI step and restore its state from immediately before the "
        f"original forward step, then run `{_force_command(env, op, recovery_id)}` "
        "to acknowledge manual recovery",
        op_id=op.id,
        partial=partial,
        manual_recovery=True,
        inspection_required=True,
    )


def _changed_since(
    env: Env,
    op: journal.Operation,
    entry: dict,
    recovery_id: str | None,
    problem: str,
    *,
    partial: bool = False,
) -> RevertError:
    """A verified step whose item is not as the step left it, so its inverse must not run."""
    desc = mask_text(entry.get("description") or "unknown CLI step")
    return RevertError(
        f"operation {op.id}: CLI entry {entry['seq']} ({desc}) cannot be undone, {problem}. Its "
        "inverse command was not run. Put the item back as this operation left it and undo again, "
        "or restore its state from immediately before that step and run "
        f"`{_force_command(env, op, recovery_id)}` to acknowledge manual recovery",
        op_id=op.id,
        partial=partial,
        manual_recovery=True,
        inspection_required=True,
    )


def _subject(entry: dict) -> ItemRef | None:
    try:
        ref = entry["subject"]
        return ItemRef(ref["tool"], Kind(ref["kind"]), ref["key"])
    except (KeyError, TypeError, ValueError):
        return None


def _look(entry: dict, observer: clistep.CliObserver | None) -> clistep.Observed:
    subject = _subject(entry)
    return clistep.observe(
        None if subject is None else observer, subject, guarded=entry.get("guarded_storage", False)
    )


def _is_unchecked(op: journal.Operation, entry: dict) -> bool:
    """A CLI entry from before format 2. A format-2 entry without a subject is damaged instead."""
    return op.version == journal.LEGACY_VERSION and entry["type"] == "run_cli"


def check_cli(
    env: Env,
    op: journal.Operation,
    observer: clistep.CliObserver | None,
    *,
    force: bool = False,
    recovery_id: str | None = None,
) -> set[int]:
    """Check the item of every CLI entry of `op` that is still in effect, newest first.

    Returns the entries (by number) that the user has put back by hand, to be acknowledged. Raises
    `RevertError`, with nothing changed, when an inverse may not run.
    """
    pending = [
        e
        for e in sorted(op.entries, key=lambda e: e["seq"], reverse=True)
        if e["type"] == "run_cli" and not e.get("reverted") and e.get("effect") != "none"
    ]
    if not force:
        ambiguous = next((e for e in pending if _ambiguous_cli(e)), None)
        if ambiguous is not None:
            raise _inspection_required(env, op, ambiguous, recovery_id)
    by_hand: set[int] = set()
    items: dict[ItemRef | None, clistep.Observed] = {}
    states: dict[ItemRef | None, str] = {}  # each item once the newer entries are reversed
    for entry in pending:
        if _is_unchecked(op, entry):
            if _ambiguous_cli(entry):
                by_hand.add(entry["seq"])
            continue
        ref = _subject(entry)
        if ref not in items:
            items[ref] = _look(entry, observer)
            states[ref] = items[ref].state
        seen, storage, now = items[ref], entry.get("storage"), states[ref]
        before = entry.get("before_fingerprint")
        not_before = clistep.mismatch(seen, storage, before, now=now)
        if _ambiguous_cli(entry):
            if not_before:
                raise _inspection_required(env, op, entry, recovery_id, f", and {not_before}")
            by_hand.add(entry["seq"])
        else:
            changed = clistep.mismatch(seen, storage, entry.get("after_fingerprint"), now=now)
            if changed and (not_before or not force):
                raise _changed_since(env, op, entry, recovery_id, changed)
            if changed:
                by_hand.add(entry["seq"])
        states[ref] = before
    return by_hand


def _run_inverse(entry: dict, runner: Runner, report: RevertReport, *, force: bool) -> None:
    seq = entry["seq"]
    shown = mask_args(entry["inverse_argv"][:3])
    try:
        exit_code = runner(list(entry["inverse_argv"]))
    except Exception as exc:
        if not force:
            if isinstance(exc, NotLaunchedError):
                raise
            raise RevertError(
                f"entry {seq}: the inverse command {shown} could not run ({type(exc).__name__})",
                op_id=report.op_id,
            ) from exc
        exit_code = -1
    if exit_code == 0:
        return
    if force:
        desc = entry.get("description") or f"entry #{seq}"
        entry["revert_skipped"] = True
        entry["revert_note"] = f"skipped failing inverse command: {desc}"
        return
    raise RevertError(
        f"entry {seq}: the inverse command {shown} exited with code {exit_code}",
        op_id=report.op_id,
    )


@dataclass
class _CliRevert:
    """Reverses the CLI entries of one operation."""

    env: Env
    op: journal.Operation
    runner: Runner
    observer: clistep.CliObserver | None
    report: RevertReport
    by_hand: set[int]
    recovery_id: str | None
    skip_failing: bool  # `--force` on a format-1 entry: go on when its inverse fails (0018)

    def entry(self, entry: dict) -> None:
        if entry.get("effect") == "none":
            self.report.skipped.append(entry["seq"])
            return
        checked = not _is_unchecked(self.op, entry)
        by_hand = entry["seq"] in self.by_hand
        partial = bool(self.report.reverted)
        if checked:  # again, right before the inverse: `check_cli` was before the path restores
            state = entry["before_fingerprint" if by_hand else "after_fingerprint"]
            wrong = clistep.mismatch(_look(entry, self.observer), entry["storage"], state)
            if wrong and _ambiguous_cli(entry):
                raise _inspection_required(
                    self.env, self.op, entry, self.recovery_id, f", and {wrong}", partial=partial
                )
            if wrong:
                raise _changed_since(
                    self.env, self.op, entry, self.recovery_id, wrong, partial=partial
                )
        if by_hand:
            phase = _ambiguous_cli(entry) or "forward"
            entry["revert_acknowledged"] = phase
            action = "inverse not retried" if phase == "inverse" else "no inverse executed"
            entry["revert_note"] = f"manual recovery acknowledged; {action}"
            return
        entry["inverse_started"] = True
        self.op.save()
        if checked and entry.get("guarded_storage"):
            # Storage may have changed during the durable save. No process has started yet.
            wrong = clistep.mismatch(_look(entry, self.observer), entry["storage"], state)
            if wrong:
                entry.pop("inverse_started")
                raise _changed_since(
                    self.env, self.op, entry, self.recovery_id, wrong, partial=partial
                )
        try:
            _run_inverse(
                entry, self.runner, self.report, force=self.skip_failing and not checked
            )
            if checked:
                seen = _look(entry, self.observer)
                wrong = clistep.mismatch(seen, entry["storage"], entry["before_fingerprint"])
                if wrong:
                    raise RevertError(
                        f"entry {entry['seq']}: the inverse command exited with code 0, but "
                        f"{wrong}",
                        op_id=self.op.id,
                    )
        except NotLaunchedError as exc:  # nothing ran, so the next undo starts from here again
            entry.pop("inverse_started")
            desc = mask_text(entry.get("description") or "unknown CLI step")
            raise RevertError(
                f"operation {self.op.id}: CLI entry {entry['seq']} ({desc}) is not undone, its "
                f"inverse command did not start: {mask_text(str(exc))}. Install the program or put "
                "it on PATH, then undo again",
                op_id=self.op.id,
                partial=partial,
            ) from exc
        except RevertError as exc:
            raise _inspection_required(
                self.env, self.op, entry, self.recovery_id, f" ({exc})", partial=partial
            ) from exc
        if not entry.get("revert_skipped"):
            self.report.reverted.append(entry["seq"])


def _revert_path_entry(env: Env, op_id: str, entry: dict, report: RevertReport) -> None:
    before = entry.get("before")
    if before is None:
        report.skipped.append(entry["seq"])  # failed before anything was captured or changed
        return
    _check_pinned_entry(entry)
    pinned = entry.get("pinned_path", False)
    path = _entry_path(entry)
    if left_path_alone(entry) or backup.states_match(backup.describe(path), before):
        report.skipped.append(entry["seq"])
    else:
        if pinned:
            backup.restore(env.state_dir, op_id, path, before, pinned=True)
        else:
            backup.restore(env.state_dir, op_id, path, before)
        report.reverted.append(entry["seq"])
    fsops.remove_empty_dirs([Path(p) for p in entry.get("created_dirs", ())], pinned=pinned)


def revert_entries(
    env: Env,
    op: journal.Operation,
    runner: Runner,
    *,
    force: bool = False,
    recovery_id: str | None = None,
    observer: clistep.CliObserver | None = None,
    warn: Callable[[str], None] | None = None,
) -> RevertReport:
    """Revert every entry of `op` not yet reverted. The caller holds the engine lock.

    Raises `RevertError`: with `drifted` set and nothing changed, or `partial` when it stopped
    half way. Does not set the final operation status; the caller does.
    """
    report = RevertReport(op.id)
    pending = [e for e in op.entries if not e.get("reverted")]
    if not force and any(_ambiguous_cli(e) for e in pending):
        op.data["pending_revert"] = True
        op.save()
    by_hand = check_cli(env, op, observer, force=force, recovery_id=recovery_id)
    settle_interrupted(op)
    # Acknowledging a step must not override the safety checks on the other entries.
    manual_recovery = bool(by_hand) or any(
        _ambiguous_cli(e) or e.get("revert_acknowledged") for e in op.entries
    )
    if not force or manual_recovery:
        records, which = drifted_records(env, op)
        drifted = drifted_paths(pending) + records
        if drifted:
            names = ", ".join(str(p) for p in drifted) + which
            raise RevertError(
                f"operation {op.id}: these paths changed since it ran, "
                f"nothing was reverted: {names}",
                op_id=op.id,
                drifted=drifted,
                manual_recovery=manual_recovery,
                inspection_required=bool(by_hand),
                recovery_id=recovery_id,
            )
    if warn and any(_is_unchecked(op, e) and e["seq"] not in by_hand for e in pending):
        warn(
            f"operation {op.id} was recorded by an older version: its CLI steps are undone without "
            "a check that the tool still has what they left"
        )
    cli = _CliRevert(
        env, op, runner, observer, report, by_hand, recovery_id, force and not manual_recovery
    )
    op.data["pending_revert"] = True
    op.save()
    for entry in sorted(pending, key=lambda e: e["seq"], reverse=True):
        try:
            if entry["type"] == "run_cli":
                cli.entry(entry)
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
    journal.revert_tables(env.state_dir, op.data)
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
    observer: clistep.CliObserver | None = None,
) -> RevertReport:
    """Put back everything operation op_id changed, taking the engine lock.

    Works on an operation that is done (it becomes undone), open after a crash (it becomes
    failed, marked recovered), or failed with a revert that did not finish. Anything else
    is refused. Raises RevertError on drift (nothing changed) or when it stops half way.
    """
    runner = run_cli or default_runner(env)
    with engine_lock(env.state_dir, timeout=lock_timeout):
        op = journal.load(env.state_dir, op_id)
        return revert_locked(env, op, runner, force=force, observer=observer)


def revert_locked(
    env: Env,
    op: journal.Operation,
    runner: Runner,
    *,
    force: bool = False,
    recovery_id: str | None = None,
    observer: clistep.CliObserver | None = None,
    warn: Callable[[str], None] | None = None,
) -> RevertReport:
    """`revert_operation` for a caller that already holds the lock."""
    status = op.status
    unfinished = status == journal.FAILED and op.data.get("pending_revert")
    if status not in (journal.OPEN, journal.DONE) and not unfinished:
        raise RevertError(f"operation {op.id} is {status}; there is nothing to revert", op_id=op.id)
    report = revert_entries(
        env, op, runner, force=force, recovery_id=recovery_id, observer=observer, warn=warn
    )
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
