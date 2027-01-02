"""Apply a plan: lock, journal, execute, verify, revert on failure.

Order of events for one run (docs/decisions/0005, 0010):

    1. put the ops in order and refuse two that meet in one place (engine/preflight.py)
    2. take the engine lock (engine/lock.py); a second run fails fast
    3. refuse to start if an earlier operation is unfinished (`recover_operation` fixes it), or if
       anything the plan was made from changed: nothing is written then (docs/decisions/0027)
    4. open a new operation in the journal, after an older ledger is upgraded
    5. for each executable op, in order:
         capture the "before" state and write the backup payload (fsynced)
         save the entry as `planned`          <- write-ahead: from here a crash can be put right
         check it again, execute it (atomic write, link, or the CLI through the runner)
         verify it against the expected "after", save the entry as `done`
    6. read the changed items again, save what changes in the ledger (ownership and baselines) in
       the journal, change the ledger in one write, mark the operation `done`
    7. on ANY failure: revert the entries already done in this run, newest first, mark the
       operation `failed`, keep the journal, and raise `ApplyError`
    8. release the lock

Work that changes only the ledger (`Transfer`, `RecordBaseline`, `disown`) has no entry: an
operation can consist of step 6 alone. `Unsupported` and `Conflict` entries are never executed. The
engine never reads or edits the adapters' source of truth; it only runs the ops it is given.
"""

from __future__ import annotations

import hashlib
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import replace
from functools import partial
from pathlib import Path

from .._core.mask import mask_name, mask_text
from ..model import (
    LEDGER_OPS,
    Conflict,
    DeleteAuthority,
    EditFile,
    Env,
    ItemRef,
    ItemValue,
    Kind,
    Link,
    Op,
    Plan,
    RecordBaseline,
    RunCli,
    Transfer,
    WantedLink,
)
from . import backup, baseline, clistep, compose, fsops, journal, links, preflight
from .atomic import ChangedError, atomic_write, read_pinned
from .errors import (
    ApplyError,
    BackupError,
    EngineError,
    LinkError,
    NotLaunchedError,
    OpenOperationError,
    PlanError,
    RevertError,
    StaleError,
    VerificationError,
    recovery_command,
)
from .lock import engine_lock
from .plan import runcli_has_secret, secret_conflict_reason
from .revert import drifted_records, revert_entries, revert_locked, settle_interrupted
from .runcli import Runner, default_runner


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _refs(refs: tuple[ItemRef, ...]) -> list[dict]:
    return [{"tool": r.tool, "kind": r.kind.value, "key": r.key} for r in refs]


def _triple(ref: ItemRef) -> journal.Triple:
    return (ref.tool, ref.kind.value, ref.key)


def _validate(ops: list) -> None:
    """Refuse a plan the engine cannot run, before anything is touched (docs/decisions/0005)."""
    for op in ops:
        if isinstance(op, RunCli):
            if not list(op.argv) or not all(isinstance(a, str) for a in op.argv):
                raise PlanError(f"RunCli '{mask_text(op.description)}' has no usable argv")
            if not list(op.inverse_argv) or not all(isinstance(a, str) for a in op.inverse_argv):
                raise PlanError(
                    f"RunCli '{mask_text(op.description)}' has no inverse; an op without an "
                    "inverse is not allowed"
                )
        elif isinstance(op, Link):
            if not str(op.link):
                raise PlanError("a Link op has no link path")
        elif isinstance(op, EditFile):
            if not callable(op.transform):
                raise PlanError(f"EditFile '{mask_text(op.description)}' has no transform")


class _Run:
    """The state of one apply run: the open operation, the runner and the working ownership."""

    def __init__(
        self,
        env: Env,
        op: journal.Operation,
        runner: Runner,
        plan: Plan,
        tables: Mapping[str, journal.Rows],
        *,
        adopt: Sequence[ItemRef] = (),
        observer: clistep.CliObserver | None = None,
        wanted_links: Callable[[], Iterable[WantedLink]] | None = None,
        grants: Sequence[DeleteAuthority] = (),
        disown: Sequence[ItemRef] = (),
    ) -> None:
        self.env = env
        self.state_dir = env.state_dir
        self.op = op
        self.runner = runner
        self.observer = observer
        self.left: dict[ItemRef, str] = {}  # the state in which the last CLI step left each item
        self.plan = plan
        self.tables = tables
        self.adopt = tuple(adopt)
        self.wanted_links = wanted_links
        self.grants = {grant.ref: grant for grant in grants}
        self.disown = tuple(disown)
        self.owned = {*tables[journal.OWNED], *map(_triple, adopt)}
        self.changed: dict[ItemRef, None] = {}  # the items whose baseline can be another one now
        self.emptied: list[ItemRef] = []  # every recorded owner of an entry that was removed
        self.remade: dict[ItemRef, object] = {}  # their new records, for an entry that was made
        self.records: list[tuple[ItemRef, str, str]] = []  # what `RecordBaseline` ops record
        # for `_check_way`, both read once: the wanted entries of all tools by place, and the
        # places that this run writes
        self.wanted_places: dict[str, list[WantedLink]] | None = None
        self.written: set[str] = set()

    # -- shared pieces ---------------------------------------------------------------------

    def _entry(self, kind: str, op, **fields) -> dict:
        entry = {
            "seq": len(self.op.entries) + 1,
            "type": kind,
            "status": journal.ENTRY_PLANNED,
            "description": mask_text(op.description),
            **fields,
            "claims": _refs(op.claims),
            "releases": _refs(op.releases),
        }
        if op.affected:
            entry["affected"] = journal.affected_pairs((t, kind.value) for t, kind in op.affected)
        return entry

    def _fail_entry(self, entry: dict, exc: BaseException) -> None:
        entry["status"] = journal.ENTRY_FAILED
        entry["error"] = mask_text(f"{type(exc).__name__}: {exc}")
        if not any(e is entry for e in self.op.entries):
            self.op.entries.append(entry)
        self.op.save()

    def _done(self, entry: dict, op) -> None:
        entry["status"] = journal.ENTRY_DONE
        self.op.save()
        self._move(op)

    def _move(self, op) -> None:
        self.owned |= set(map(_triple, op.claims))
        self.owned -= set(map(_triple, op.releases))
        self.changed.update(dict.fromkeys(op.claims))
        if isinstance(op, (Link, Transfer)):  # also for a tool that was not selected
            self.changed.update(dict.fromkeys(want.ref for want in op.consumers))

    # -- the ops -----------------------------------------------------------------------------

    def execute(self, op, place: preflight.Place) -> None:
        """Run `op`, which must still act on `place`."""
        granted = [self.grants[ref] for ref in getattr(op, "releases", ()) if ref in self.grants]
        for grant in granted:
            asks = isinstance(op, Link) and self.wanted_links is not None
            now = links.by_place(self.wanted_links()) if asks else None
            preflight.check_grant(grant, op, self.owned, self.observer, now)
        if isinstance(op, RecordBaseline):
            self.records += op.records  # checked where they take effect, in `_baselines`
        elif isinstance(op, Transfer):
            self._check_place(op, place)
            links.check_transfer(op, self.owned)
            self._move(op)
        elif isinstance(op, EditFile):
            self._edit(op, place)
        elif isinstance(op, Link):
            owners = preflight.owners(op, self.owned, self.observer)
            if op.target is None:
                self.emptied += owners
                self._link(op, place)
            else:  # a record that did not fit the old entry must not fit the new one
                old = self.tables[journal.BASELINE]
                fits = [r for r in owners if baseline.holds(self.observer, r, old.get(_triple(r)))]
                self._link(op, place)
                self._record_made(op, fits)
        else:
            self._run_cli(op, place)
        for grant in granted:
            if clistep.observe(self.observer, grant.ref).member is not None:
                raise VerificationError("the item to delete is still there")

    @staticmethod
    def _check_place(op: Op, place: preflight.Place) -> None:
        if preflight.place(op) != place:
            raise StaleError("the path leads to another place than in the plan; nothing written")

    def _edit(self, op: EditFile, place: preflight.Place) -> None:
        entry = self._entry("edit_file", op, path=str(op.path))
        composed = isinstance(op.transform, compose.Frozen)
        try:
            self._check_place(op, place)
            real = preflight.edit_target(op, place, self.env.config_dir)
            entry["real_path"] = str(real)
            if composed:
                entry["pinned_path"] = True
            try:
                before = backup.capture(self.state_dir, self.op.id, real, entry["seq"])
            except backup.FileChangedError as exc:
                if composed:
                    raise StaleError(str(exc)) from exc
                raise
            entry["before"] = before
            if before["state"] == "absent":
                old = None
                current_sha = None
            elif before["state"] == "file":
                old = read_pinned(real) if composed else real.read_bytes()
                current_sha = before["sha256"]
            else:
                raise VerificationError(f"{real} is not a regular file")
            if current_sha != op.expect_sha256:
                raise StaleError(f"{real.name} changed since it was planned; nothing written")
            new = op.transform(old)
            if not isinstance(new, bytes):
                raise EngineError(f"the transform for {real.name} must return bytes")
            # Standalone edits retain the legacy zero-as-default behavior.
            explicit = None if not composed and op.mode == 0 else op.mode
            mode = before.get("mode", explicit)
            if mode is None and op.sensitive:
                mode = 0o600
            expected = {"state": "file", "sha256": _sha256(new), "mode": mode}
            entry["after"] = expected
            if op.retire_plugin:
                if (
                    composed or new or current_sha is None or op.claims or len(op.releases) != 1
                    or op.releases[0].kind is not Kind.HOOKS
                    or _triple(op.releases[0]) not in self.owned or real != op.path
                ):
                    raise PlanError("cannot retire an unverified plugin file")
                expected = {"state": "absent"}
                entry["after"] = expected
            replace_file = expected.get("sha256") != current_sha
            if composed and not replace_file:
                # Record this before verification so even interrupted recovery skips the file.
                entry["effect"] = "none"
            missing = fsops.missing_ancestors(real)
            entry["created_dirs"] = [] if composed else [str(p) for p in missing]
        except BaseException as exc:
            if composed:
                entry["effect"] = "none"
            self._fail_entry(entry, exc)
            raise
        self.op.append(entry)  # write-ahead: `planned`, with `before` and its payload on disk
        try:
            if composed:
                try:
                    for ref in op.releases:
                        if ref in self.grants:
                            preflight.check_grant(
                                self.grants[ref], op, self.owned, self.observer, None
                            )
                    preflight.edit_target(op, place, self.env.config_dir)
                    for directory in reversed(missing):
                        if fsops.make_pinned_dir(directory):
                            # Only a successful mkdir proves ownership. Save each result before
                            # the next effect, deepest first for cleanup (0041).
                            entry["created_dirs"].insert(0, str(directory))
                            self.op.save()
                        preflight.edit_target(op, place, self.env.config_dir)
                except BaseException:
                    entry["effect"] = "none"
                    raise
            else:
                fsops.make_dirs(real.parent)
            if op.retire_plugin:
                self._check_place(op, place)
                if _sha256(read_pinned(real)) != current_sha:
                    raise StaleError("plugin changed during removal")
                real.unlink()
            elif replace_file:
                try:
                    atomic_write(
                        real,
                        new,
                        sensitive=op.sensitive,
                        mode=mode,
                        expect_sha256=op.expect_sha256,
                        pinned=composed,
                    )
                except Exception:
                    # a refused or failed atomic write leaves the target as it was (ADR 0006)
                    entry["effect"] = "none"
                    raise
            try:
                observed = backup.describe(real)
            except backup.FileChangedError as exc:
                if composed and not replace_file:
                    raise StaleError(str(exc)) from exc
                raise
            if not backup.states_match(observed, expected):
                if not composed and not op.retire_plugin:
                    entry["after"] = observed
                    entry["expected_after"] = expected
                elif not replace_file and observed.get("sha256") != current_sha:
                    raise StaleError(f"{real.name} changed since it was planned")
                raise VerificationError(f"{real.name} does not match what was written")
            entry["after"] = observed
        except BaseException as exc:
            self._fail_entry(entry, exc)
            raise
        self._done(entry, op)

    def _link(self, op: Link, place: preflight.Place) -> None:
        entry = self._entry("link", op, path=str(op.link))
        try:
            self._check_place(op, place)
            current = backup.describe(Path(op.link))
            preflight.check_unchanged(op, self.plan, set(self.tables[journal.OWNED]), self.observer)
            self._check_way(op)
            links.check(op, current, self.owned, granted=set(map(_triple, self.grants)))
            entry["before"] = backup.capture(
                self.state_dir, self.op.id, Path(op.link), entry["seq"], current=current
            )
            entry["after"] = links.expected_after(op)
            entry["created_dirs"] = (
                [str(p) for p in fsops.missing_ancestors(Path(op.link))]
                if op.target is not None
                else []
            )
        except BaseException as exc:
            self._fail_entry(entry, exc)
            raise
        self.op.append(entry)
        try:

            def expect(after: dict) -> None:
                entry["after"] = after
                self.op.save()  # write-ahead again: the copy fallback is about to start

            links.execute(op, current, expect)
            observed = backup.describe(Path(op.link))
            if not backup.states_match(observed, entry["after"]):
                entry["expected_after"] = entry["after"]
                entry["after"] = observed
                raise VerificationError(f"{Path(op.link).name} does not match the requested link")
            entry["after"] = observed
        except BaseException as exc:
            self._fail_entry(entry, exc)
            raise
        self._done(entry, op)

    def _check_way(self, op: Link) -> None:
        """Right before `op`: a repair still has its way, and no entry has come to lead through
        the entry that `op` changes (docs/decisions/0040)."""
        try:
            if op.through is not None:
                links.check_through(op)
            if self.wanted_links is None or not links.breaks(op):
                return
            if self.wanted_places is None:
                self.wanted_places = links.by_place(self.wanted_links())
                self.written = {
                    fsops.entry_key(one.link) for one in self.plan.work if isinstance(one, Link)
                }
            problem = links.new_dependent([op], self.wanted_places, self.written)
        except (LinkError, OSError) as exc:
            raise StaleError(str(exc)) from exc
        if problem:
            raise StaleError(problem)

    def _run_cli(self, op: RunCli, place: preflight.Place) -> None:
        entry = self._entry(
            "run_cli",
            op,
            argv=list(op.argv),
            inverse_argv=list(op.inverse_argv),
            before=None,
            after=None,
            subject=_refs((op.subject,))[0],
            storage=clistep.storage_id(op.storage),
            before_fingerprint=self.left.get(op.subject, op.before),
            after_fingerprint=None,
        )
        if self.observer is not None and self.observer.guarded_member is not None:
            entry["guarded_storage"] = True
        self.op.append(entry)
        try:  # after the write-ahead, so that nothing slow comes between this look and the launch
            self._check_place(op, place)  # so `storage` is the identity that the plan had
            seen = clistep.observe(self.observer, op.subject)
            problem = clistep.mismatch(seen, entry["storage"], entry["before_fingerprint"])
            if problem:
                raise StaleError(f"CLI entry {entry['seq']} was not run: {problem}")
        except BaseException as exc:
            entry["effect"] = "none"  # never launched, so there is nothing to put back
            self._fail_entry(entry, exc)
            raise
        try:
            code = self.runner(list(op.argv))
        except NotLaunchedError as exc:
            entry["effect"] = "none"
            self._fail_entry(entry, exc)
            raise
        except BaseException as exc:  # the exception can contain full argv and captured output
            error = VerificationError(f"CLI entry {entry['seq']} raised {type(exc).__name__}")
            self._fail_entry(entry, error)
            if not isinstance(exc, Exception):
                raise
            raise error from None
        entry["result"] = {"exit_code": code}
        if code != 0:
            error = VerificationError(f"CLI entry {entry['seq']} exited with code {code}")
            self._fail_entry(entry, error)
            raise error
        try:
            seen = clistep.observe(self.observer, op.subject)
            entry["after_fingerprint"] = seen.state
            problem = clistep.unverified(self.observer, op, seen, entry["storage"])
            if problem:
                raise VerificationError(f"CLI entry {entry['seq']} is not verified: {problem}")
        except BaseException as exc:
            self._fail_entry(entry, exc)
            raise
        self.left[op.subject] = seen.state
        self._done(entry, op)

    def _record_made(self, op: Link, owners: Iterable[ItemRef]) -> None:
        """What `owners` have now is what this run made, unless somebody was faster."""
        seen = {ref: self._local_record(ref, None) for ref in owners}
        try:
            now = backup.describe(Path(op.link))
        except (BackupError, OSError):  # somebody's own folder, for example
            return
        if backup.states_match(now, self.op.entries[-1]["after"]):
            self.remade.update(seen)

    def _local_record(self, ref: ItemRef, wanted: ItemValue | None) -> dict[str, str] | None:
        """The record of the item as the tool holds it now, also when it is not as wanted."""
        view = clistep.look(self.observer, ref, wanted)
        return None if view is None else baseline.record(view.basis, view.local)

    # -- the end of a successful run ---------------------------------------------------------

    def _baselines(self, wanted: Mapping[ItemRef, ItemValue]) -> dict[journal.Triple, object]:
        """The baselines of all owned items: of the changed ones as the tools hold them now.

        `PlanError` when an item is not as it was confirmed any more.
        """
        before = self.tables[journal.BASELINE]
        rows = {item: before[item] for item in before.keys() & self.owned}
        for ref in self.changed:
            now = baseline.observed(self.observer, ref, wanted.get(ref))
            if now is not None and _triple(ref) in self.owned:
                rows[_triple(ref)] = now
        for ref in self.emptied:  # a disabled tool can own the entry too, and now it has none
            now = baseline.observed(self.observer, ref, None)
            if now is not None and _triple(ref) in self.owned:
                rows[_triple(ref)] = now
        for ref, made in self.remade.items():  # it can own an entry that was made for other tools
            if made is not None and ref not in self.changed and _triple(ref) in self.owned:
                rows[_triple(ref)] = made
        for ref, basis, state in self.records:  # agreed when the run began, so still true if equal
            if self._local_record(ref, wanted.get(ref)) == {"basis": basis, "view": state}:
                rows[_triple(ref)] = {"basis": basis, "view": state}
            elif not self.op.entries:
                raise PlanError(f"an item of {ref.tool} changed since it was planned")
            # Else the earlier record stays. The run itself can have moved the item, in a file or a
            # folder that tools share, and then it would fail every time. An edit is a conflict in
            # the next run, because it does not fit the earlier record either.
        preflight.check_adopted(self.adopt, self.plan, self.observer)
        for ref in self.adopt:
            view = clistep.look(self.observer, ref, wanted.get(ref))
            # The person agreed that `sync` may replace what is there now: a text that differs, or a
            # link that leads to another folder with the same content. A server that differs can
            # hold a secret, so nothing is recorded for it.
            if view is not None and (view.agrees or ref.kind is not Kind.MCP):
                now = baseline.record(view.basis, view.local)
                if now is not None:
                    rows[_triple(ref)] = now
        return rows

    def finish(self, wanted: Mapping[ItemRef, ItemValue], deferred: journal.Rows) -> None:
        """Bring the ledger up to date. `wanted` is what the shared config wants of each item."""
        preflight.check_disown(self.disown, self.owned, self.observer)
        self.owned -= set(map(_triple, self.disown))
        after = {
            journal.OWNED: dict.fromkeys(self.owned, True),
            journal.BASELINE: self._baselines(wanted),
            journal.DEFERRED: {**self.tables.get(journal.DEFERRED, {}), **deferred},
        }
        delta = journal.table_delta(self.tables, after)
        pairs = [row["item"][:2] for rows in delta.values() for row in rows]
        self.op.data["tables"] = delta
        self.op.data["affected"] = journal.affected_pairs((tool, kind) for tool, kind in pairs)
        self.op.save()  # on disk before the ledger changes, so a revert can undo it
        journal.apply_tables(self.state_dir, delta, self.op.id, journal.DONE)
        self.op.set_status(journal.DONE)


def _ledger_only(
    work: Sequence[Op], adopt: Sequence[ItemRef], disown: Sequence[ItemRef]
) -> list[tuple[str, str]]:
    """The tools and kinds that an operation without entries affects; its journal must say so."""
    refs = [*adopt, *disown]
    for op in work:
        if not isinstance(op, LEDGER_OPS):
            return []
        refs += op.refs if isinstance(op, RecordBaseline) else (*op.claims, *op.releases)
    return [(ref.tool, ref.kind.value) for ref in refs]


def apply_plan(
    env: Env,
    plan: Plan,
    *,
    label: str,
    adopt: Sequence[ItemRef] = (),
    run_cli: Runner | None = None,
    lock_timeout: float = 0.0,
    pinned: bool = False,
    warn: Callable[[str], None] | None = None,
    wanted_links: Callable[[], Iterable[WantedLink]] | None = None,
    observer: clistep.CliObserver | None = None,
    check_source: Callable[[], None] | None = None,
    wanted: Callable[[], Mapping[ItemRef, ItemValue]] | None = None,
    delete_authority: Sequence[DeleteAuthority] = (),
    disown: Sequence[ItemRef] = (),
    defer: Mapping[ItemRef, dict[str, str]] | None = None,
) -> str | None:
    """Execute `plan` and return the id of the journal operation that records it.

    Returns None, and records nothing, when the plan has no work and there are no items to adopt or
    to disown. Raises: `EngineLockedError` if another run holds the lock, `OpenOperationError` if an
    earlier run is unfinished, `PlanError` for a plan that cannot run or that no longer fits the
    current state (nothing was written then), and `ApplyError` if an op failed (the entries already
    done were reverted; `ApplyError.reverted` says whether that finished).

    `check_source` raises `PlanError` when the shared config is not the one the plan was made from.
    `wanted_links` says which links all enabled and installed tools want (`plan.link_consumers`);
    it is called only for a plan with a `Link` or a `Transfer`. `observer` reads the items of the
    tools: a plan with a CLI step or a baseline to record is refused without it, and no baseline is
    recorded for what the plan writes. `wanted` gives the shared value of each item after the run,
    for a plan that writes the shared config itself (default: `plan.wanted`). All are called under
    the lock.

    `delete_authority` permits the plan to remove these unowned items, each with one step.
    `disown` gives up owned items that are proven absent in their tool. Both are for a command in
    which a person confirmed exactly that (docs/decisions/0027); `sync` passes neither.
    """
    new_ops: list[Op] = []
    secret_refusal: str | None = None
    for op in plan.ops:
        if isinstance(op, RunCli) and runcli_has_secret(op):
            ref = next(iter(op.claims + op.releases), None)
            tool = ref.tool if ref else "engine"
            kind = ref.kind if ref else Kind.MCP
            key = mask_name(ref.key) if ref else mask_text(op.description)
            item = key
            new_ops.append(
                Conflict(
                    tool=tool,
                    kind=kind,
                    key=key,
                    reason=secret_conflict_reason(item),
                )
            )
            if secret_refusal is None:
                secret_refusal = f"refusing RunCli for {item}: command looks like a secret"
        else:
            new_ops.append(op)

    if secret_refusal is not None:
        raise PlanError(secret_refusal)

    deferred = {_triple(ref): value for ref, value in (defer or {}).items()}
    working_plan = replace(plan, ops=new_ops)
    ops = working_plan.work
    if not (ops or adopt or disown or deferred):
        return None
    _validate(ops)
    working_plan = preflight.finalize(env, working_plan, for_apply=True)
    ops = working_plan.work
    if not (ops or adopt or disown or deferred):
        return None
    runner = run_cli or default_runner(env)
    with engine_lock(env.state_dir, timeout=lock_timeout, warn=warn):
        unfinished = journal.find_unfinished(env.state_dir)
        if unfinished:
            raise OpenOperationError(unfinished)
        if check_source is not None:
            check_source()
        tables = journal.tables(env.state_dir)
        preflight.check_batch(
            ops,
            working_plan,
            tables,
            adopt,
            config_dir=env.config_dir,
            observer=observer,
            wanted_links=wanted_links,
            grants=delete_authority,
            disown=disown,
        )
        affected = _ledger_only(ops, adopt, disown)
        if deferred:
            if ops or adopt or disown or check_source is None:
                raise PlanError("deferral requires a separate, checked ledger operation")
            if all(tables.get(journal.DEFERRED, {}).get(k) == v for k, v in deferred.items()):
                return None
            affected = [(tool, kind) for tool, kind, key in deferred]
        op = journal.begin(env.state_dir, label, pinned=pinned, affected=affected)
        run = _Run(
            env,
            op,
            runner,
            working_plan,
            tables,
            adopt=adopt,
            observer=observer,
            wanted_links=wanted_links,
            grants=delete_authority,
            disown=disown,
        )
        try:
            for item, place in zip(ops, working_plan.places, strict=True):
                run.execute(item, place)
            run.finish(working_plan.wanted if wanted is None else wanted(), deferred)
        except BaseException as exc:
            _fail_run(env, op, runner, exc, observer)
        prune_warnings = journal.prune(env.state_dir)
        if warn:
            for w in prune_warnings:
                warn(w)
        return op.id


def _fail_run(
    env: Env,
    op: journal.Operation,
    runner: Runner,
    exc: BaseException,
    observer: clistep.CliObserver | None,
) -> None:
    """Revert what this run did, mark the operation failed, and raise (always raises)."""
    last_entry = op.entries[-1] if op.entries else {}
    if last_entry.get("type") == "run_cli" and last_entry["status"] == journal.ENTRY_FAILED:
        reason = last_entry["error"]
    else:
        reason = mask_text(f"{type(exc).__name__}: {exc}")
    where = f"operation {op.id} failed ({reason})"
    try:
        revert_entries(env, op, runner, observer=observer)
    except Exception as revert_exc:
        op.set_status(journal.FAILED, error=reason, pending_revert=True)
        recovery_hint = f". Run `{recovery_command(env, op.id)}` to resume recovery"
        if isinstance(revert_exc, RevertError) and revert_exc.inspection_required:
            recovery_hint = ""
        raise ApplyError(
            f"{where}. The automatic revert did not finish: {revert_exc}. The journal is kept at "
            f"{journal.journal_path(env.state_dir, op.id)}{recovery_hint}",
            op_id=op.id,
            reverted=False,
        ) from exc
    op.set_status(journal.FAILED, error=reason, pending_revert=False)
    if not isinstance(exc, Exception):
        raise exc  # KeyboardInterrupt and the like: reverted, then let it through
    raise ApplyError(
        f"{where}; everything this run changed was put back. The journal is kept at "
        f"{journal.journal_path(env.state_dir, op.id)}",
        op_id=op.id,
        reverted=True,
        stale=isinstance(exc, (StaleError, PlanError, ChangedError)),
    ) from exc


def _all_entries_reverted(env: Env, target_op: journal.Operation) -> bool:
    if not target_op.entries:
        return False
    for entry in target_op.entries:
        if entry.get("reverted"):
            continue
        entry_type = entry.get("type")
        if entry_type in ("edit_file", "link"):
            before = entry.get("before")
            if entry.get("pinned_path") and entry.get("created_dirs"):
                # Matching bytes do not prove that interrupted directory cleanup finished.
                return False
            if before is None or entry.get("effect") == "none":
                continue
            path = Path(entry.get("real_path") or entry.get("path"))
            try:
                if entry.get("pinned_path"):
                    fsops.check_pinned(path)
                current = backup.describe(path)
            except Exception:
                return False
            if not backup.states_match(current, before):
                return False
        else:
            return False
    return True


def _recapture_safety_copies(env: Env, op: journal.Operation, target_op: journal.Operation) -> None:
    pending = [e for e in target_op.entries if not e.get("reverted")]
    for entry in pending:
        entry_type = entry.get("type")
        if entry_type in ("edit_file", "link"):
            if entry.get("pinned_path") and entry.get("effect") == "none":
                continue
            p = Path(entry.get("real_path") or entry.get("path"))
            try:
                if entry.get("pinned_path"):
                    fsops.check_pinned(p)
                current_state = backup.describe(p)
            except Exception:
                continue
            if current_state.get("state") in ("file", "copy_tree"):
                existing = None
                for e in op.entries:
                    if e.get("path") == str(p) or e.get("real_path") == str(p):
                        existing = e
                        break
                if existing is not None:
                    if not backup.states_match(current_state, existing.get("before")):
                        slot = max((e.get("seq", 0) for e in op.entries), default=0) + 1
                        before = backup.capture(
                            env.state_dir, op.id, p, slot, current=current_state
                        )
                        existing["before"] = before
                        op.save()
                else:
                    slot = max((e.get("seq", 0) for e in op.entries), default=0) + 1
                    before = backup.capture(env.state_dir, op.id, p, slot, current=current_state)
                    op.append(
                        {
                            "seq": slot,
                            "type": entry_type,
                            "path": str(p),
                            "before": before,
                            "after": entry.get("before"),
                            "status": journal.ENTRY_DONE,
                        }
                    )
                    op.save()


def recover_locked(
    env: Env,
    runner: Runner,
    *,
    force: bool = False,
    recover_id: str | None = None,
    observer: clistep.CliObserver | None = None,
    warn: Callable[[str], None] | None = None,
) -> list[str]:
    """Recover unfinished operations, or just the requested one, under the caller's lock.

    This never upgrades the state directory: a format-1 operation is finished in its own format.
    """
    unfinished = journal.find_unfinished(env.state_dir)
    if recover_id is not None:
        if recover_id not in unfinished:
            raise RevertError(
                "the requested operation is no longer unfinished or does not exist; "
                "nothing changed",
                op_id=recover_id,
            )
        unfinished = [recover_id]
    recovered = []
    revert = partial(revert_locked, env, runner=runner, force=force, observer=observer, warn=warn)
    for op_id in reversed(unfinished):
        op = journal.load(env.state_dir, op_id)
        if op.kind == "undo" and op.undoes:
            target_op = journal.load(env.state_dir, op.undoes)
            settle_interrupted(target_op)
            is_undone = target_op.status == journal.UNDONE
            if is_undone or (
                _all_entries_reverted(env, target_op) and not drifted_records(env, target_op)[0]
            ):
                # Also when it is `undone` already: the crash can have come before the ledger index.
                if not (is_undone and "tables" in target_op.data):  # those come before the status
                    journal.revert_tables(env.state_dir, target_op.data)
                reverted_at = target_op.data.get("reverted_at") or journal.now_iso()
                target_op.set_status(journal.UNDONE, reverted_at=reverted_at)
                target_op.data["pending_revert"] = False
                target_op.save()
                op.set_status(journal.DONE)
                op.data["pending_revert"] = False
                op.save()
                recovered.append(op_id)
            else:
                if force:
                    _recapture_safety_copies(env, op, target_op)
                revert(target_op, recovery_id=op.id)
                op.set_status(journal.DONE)
                op.data["pending_revert"] = False
                op.save()
                recovered.append(op_id)
        else:
            revert(op, recovery_id=op.id)
            recovered.append(op_id)
    return recovered


def recover_operation(
    env: Env,
    *,
    force: bool = False,
    run_cli: Runner | None = None,
    lock_timeout: float = 0.0,
    observer: clistep.CliObserver | None = None,
) -> list[str]:
    """Put right every unfinished operation (a crash left it `open`), newest first.

    Returns the ids that were recovered. Each one is reverted from its journal with the same
    drift preflight as any revert: if a path changed since, nothing is changed for that
    operation and `RevertError` is raised, naming the paths. Nothing to recover returns [].
    """
    runner = run_cli or default_runner(env)
    with engine_lock(env.state_dir, timeout=lock_timeout):
        return recover_locked(env, runner, force=force, observer=observer)
