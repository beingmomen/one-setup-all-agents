"""Cooperating file edits, from raw plan to undo (0041)."""

import json
import os
from dataclasses import replace
from pathlib import Path
from unittest import mock, skipUnless

import _bootstrap  # noqa: F401
from engine_support import POSIX, EngineCase, can_make_dir_link
from example_adapter import ExampleAdapter
from one_setup_all_agents.commands import resolve
from one_setup_all_agents.commands._cli import cli_observer
from one_setup_all_agents.engine import apply, atomic, backup, fsops, journal, preflight, undo
from one_setup_all_agents.engine.clistep import fingerprint
from one_setup_all_agents.engine.errors import (
    ApplyError,
    BackupError,
    PlaceError,
    PlanError,
    RevertError,
    StaleError,
)
from one_setup_all_agents.engine.plan import DesiredState, build_plan, render_plan
from one_setup_all_agents.model import (
    Conflict,
    DeleteAuthority,
    EditFile,
    ItemRef,
    Kind,
    Link,
    McpServer,
    OwnedView,
    Plan,
    RecordBaseline,
    Transfer,
    Unsupported,
    WantedLink,
)
from test_engine_apply import Crash
from test_engine_preflight import can_make_file_link

A = ItemRef("example", Kind.MCP, "a")
B = ItemRef("example", Kind.SKILLS, "a")
C = ItemRef("example", Kind.MCP, "c")
SENTINEL = "private-demo-value"


def broken(_data):
    raise ValueError(SENTINEL)


class Composition(EngineCase):
    def setUp(self):
        super().setUp()
        self.path = self.home / "Settings"
        self.fake = self.tool()

    def edit(self, ref, marker=b"1", path=None, **kwargs):
        path = path or self.path
        expected = fingerprint(path.read_bytes()) if path.is_file() else None
        return EditFile(
            path,
            lambda current: (current or b"") + marker,
            expected,
            marker.decode(),
            claims=(ref,),
            postcondition=lambda final: marker in final,
            **kwargs,
        )

    def apply(self, plan, **kwargs):
        return apply.apply_plan(self.env, plan, label="test", **kwargs)

    def prepare(self, *ops):
        return preflight.finalize(self.env, Plan(list(ops)))

    def refused(self, *ops):
        before = journal.list_operations(self.state)
        with self.assertRaises(PlaceError) as caught:
            self.prepare(*ops)
        self.assertEqual(list(map(id, caught.exception.ops)), list(map(id, ops)))
        self.assertEqual(journal.list_operations(self.state), before)

    def test_provisional_neutral_plan_and_no_incidental_backfill(self):
        class Split(ExampleAdapter):
            def plan_mcp(self, env, scope, desired, owned):
                result = []
                for name, server in desired.items():
                    for op in super().plan_mcp(env, scope, {name: server}, owned & {name}):
                        result.append(
                            replace(
                                op,
                                postcondition=lambda final, n=name: (
                                    n in json.loads(final)["servers"]
                                ),
                            )
                        )
                return result

        adapter = Split()
        desired = DesiredState(mcp={key: McpServer(key, command="demo") for key in ("a", "c")})
        raw = build_plan(self.env, [adapter], desired, kinds=[Kind.MCP])
        self.assertEqual(len(raw.work), 2)
        plan = preflight.finalize(self.env, raw)
        self.assertEqual(len(plan.work), 1)
        self.assertIs(plan.wanted, raw.wanted)
        self.assertIs(plan.observed, raw.observed)
        self.apply(plan, observer=cli_observer(self.env, find=lambda tool: adapter))
        self.assertTrue(build_plan(self.env, [adapter], desired, kinds=[Kind.MCP]).is_empty)
        with (
            mock.patch.object(
                adapter,
                "plan_mcp",
                return_value=[raw.work[0], replace(raw.work[1], transform=broken)],
            ),
            mock.patch.object(adapter, "raw_member", return_value=b"demo"),
            mock.patch.object(
                adapter, "owned_view", return_value=OwnedView("example/1", b"demo", b"demo")
            ),
        ):
            ops = build_plan(self.env, [adapter], desired, kinds=[Kind.MCP])
        current = fingerprint(plan.work[0].path.read_bytes())
        ops.ops = [
            replace(op, expect_sha256=current) if isinstance(op, EditFile) else op for op in ops.ops
        ]
        refused = preflight.finalize(self.env, ops)
        self.assertFalse(refused.work)
        self.assertEqual(len(refused.conflicts), 2)

    def test_one_frozen_change_at_the_first_contributor(self):
        self.write(self.path, b"old", 0o640)
        calls = []
        edits = []
        for ref, marker in ((A, b"x"), (B, b"y"), (C, b"z")):
            op = self.edit(ref, marker, affected=(("example", ref.kind),), sensitive=ref == B)
            transform = mock.Mock(wraps=op.transform)
            proof = mock.Mock(wraps=op.postcondition)
            calls.append((transform, proof))
            edits.append(replace(op, transform=transform, postcondition=proof))
        first, second, third = edits
        other = self.edit(replace(C, key="d"), path=self.home / "other")
        gap = Unsupported("example", Kind.HOOKS, "gap")
        held = Conflict("example", Kind.MCP, "held", "busy")
        source = EditFile(self.env.config_dir / "file", lambda old: b"s", None, "source")
        cli = self.fake.step(["do"], ["undo"], "run")
        link = Link(self.home / "link", self.env.config_dir, "link")
        transfer = Transfer(self.home / "share", self.env.config_dir, "transfer")
        record = RecordBaseline(((replace(A, key="f"), "example/1", "absent"),))
        plan = self.prepare(
            first, gap, other, second, record, held, link, source, transfer, cli, third
        )
        combined = plan.work[2]
        self.assertEqual(
            plan.ops, [cli, gap, source, combined, held, other, link, record, transfer]
        )
        self.assertEqual(plan.places, preflight.places(plan.work))
        self.assertEqual(combined.claims, (A, B, C))
        self.assertEqual(combined.affected, (("example", Kind.MCP), ("example", Kind.SKILLS)))
        self.assertTrue(combined.sensitive)
        self.assertIn("x; y; z", render_plan(plan))
        self.assertNotIn("oldxyz", repr(plan))
        self.assertEqual(combined.transform(b"old"), b"oldxyz")
        with self.assertRaises(StaleError):
            combined.transform(b"other")

        plan = replace(
            plan, ops=[combined], places=(plan.places[2],), wanted={A: "x", B: "y", C: "z"}
        )
        observer = replace(self.fake.observer, member=lambda ref: {A: b"x", B: b"y", C: b"z"}[ref])
        with (
            mock.patch.object(backup, "capture", wraps=backup.capture) as capture,
            mock.patch.object(apply, "atomic_write", wraps=apply.atomic_write) as write,
        ):
            receipt = self.apply(plan, observer=observer)
        capture.assert_called_once()
        write.assert_called_once()
        for (transform, proof), old in zip(calls, (b"old", b"oldx", b"oldxy"), strict=True):
            transform.assert_called_once_with(old)
            proof.assert_called_once_with(b"oldxyz")
        (entry,) = journal.load(self.state, receipt).entries
        self.assertEqual(len(entry["claims"]), 3)
        self.assertEqual(
            backup.payload_path(self.state, receipt, entry["before"]["backup"]).read_bytes(), b"old"
        )
        self.assertEqual(self.path.read_bytes(), b"oldxyz")
        self.assertNotIn("oldxyz", str(entry))
        if POSIX:
            self.assertEqual(self.mode(self.path), 0o640)
        owned = {("example", r.kind.value, r.key) for r in (A, B, C)}
        self.assertEqual(journal.owned_items(self.state), owned)
        self.assertEqual(journal.tables(self.state)[journal.BASELINE].keys(), owned)
        undo.undo(self.env)
        self.assertEqual(self.path.read_bytes(), b"old")
        self.assertFalse(journal.owned_items(self.state))
        self.assertFalse(journal.tables(self.state)[journal.BASELINE])

    def test_raw_creation_absence_modes_and_cleanup(self):
        for mode, sensitive in ((None, False), (None, True), (0o644, True)):
            path = self.home / "deep" / "child" / "New"
            first = self.edit(A, path=path, mode=mode)
            start = mock.Mock(wraps=first.transform)
            second = self.edit(B, b"2", path=path, mode=mode, sensitive=sensitive)
            receipt = self.apply(Plan([replace(first, transform=start), second]))
            start.assert_called_once_with(None)
            (entry,) = journal.load(self.state, receipt).entries
            self.assertEqual(entry["before"], {"state": "absent"})
            self.assertEqual(entry["created_dirs"], [str(path.parent), str(path.parent.parent)])
            self.assertFalse((journal.op_dir(self.state, receipt) / "files").exists())
            self.assertEqual(path.read_bytes(), b"12")
            if POSIX:
                default = self.mode(self.write(self.home / "default", b""))
                self.assertEqual(self.mode(path), mode or (0o600 if sensitive else default))
            undo.undo(self.env)
            self.assertFalse(path.parent.parent.exists())

    def test_an_external_parent_created_after_append_survives_undo_and_rollback(self):
        append = journal.Operation.append
        for rollback in (False, True):
            with self.subTest(rollback=rollback):
                external = self.home / ("rollback" if rollback else "undo")
                target = external / "settings"
                edits = [self.edit(A, path=target), self.edit(B, path=target)]
                if rollback:
                    edits.append(EditFile(self.home / "later", lambda old: 0, None, "fail"))
                plan = self.prepare(*edits)

                def race(operation, entry):
                    append(operation, entry)
                    if entry["seq"] == 1:
                        external.mkdir()

                with mock.patch.object(journal.Operation, "append", race):
                    if rollback:
                        with self.assertRaises(ApplyError) as raised:
                            self.apply(plan)
                        self.assertTrue(raised.exception.reverted)
                        receipt = raised.exception.op_id
                    else:
                        receipt = self.apply(plan)
                        self.assertEqual(target.read_bytes(), b"11")
                if not rollback:
                    undo.undo(self.env)
                self.assertTrue(external.is_dir())
                self.assertFalse(target.exists())
                entry = journal.load(self.state, receipt).entries[0]
                self.assertEqual(entry["status"], journal.ENTRY_DONE)
                self.assertEqual(entry["created_dirs"], [])
                self.assertFalse(journal.find_unfinished(self.state))

    def test_partial_mkdir_and_failed_write_clean_up_only_successful_creations(self):
        parent = self.home / "parent"
        child = parent / "child"
        target = child / "settings"
        plan = self.prepare(self.edit(A, path=target), self.edit(B, path=target))
        create = fsops.make_pinned_dir

        def refuse_child(directory):
            if directory == child:
                raise PermissionError
            return create(directory)

        for mkdir, expected in ((refuse_child, [str(parent)]), (create, [str(child), str(parent)])):
            with self.subTest(created=expected):
                with (
                    mock.patch.object(fsops, "make_pinned_dir", mkdir),
                    mock.patch.object(apply, "atomic_write", side_effect=PermissionError) as write,
                    self.assertRaises(ApplyError) as raised,
                ):
                    self.apply(plan)
                self.assertEqual(write.called, mkdir is create)
                self.assertTrue(raised.exception.reverted)
                (entry,) = journal.load(self.state, raised.exception.op_id).entries
                self.assertEqual(entry["created_dirs"], expected)
                self.assertEqual(entry["effect"], "none")
                self.assertFalse(parent.exists())

    def test_a_link_that_wins_the_mkdir_race_is_neither_used_nor_removed(self):
        if not can_make_dir_link(self.root):
            self.skipTest("directory links unavailable")
        other = self.root / "other"
        other.mkdir()
        parent = self.home / "parent"
        target = parent / "child" / "settings"
        plan = self.prepare(self.edit(A, path=target), self.edit(B, path=target))
        create = fsops.make_pinned_dir

        def race(directory):
            fsops.create_dir_link(directory, other)
            return create(directory)

        with (
            mock.patch.object(fsops, "make_pinned_dir", race),
            self.assertRaises(ApplyError) as raised,
        ):
            self.apply(plan)
        self.assertTrue(raised.exception.stale)
        self.assertTrue(raised.exception.reverted)
        self.assertEqual(fsops.link_kind(parent), fsops.native_link_kind())
        self.assertEqual(list(other.iterdir()), [])
        (entry,) = journal.load(self.state, raised.exception.op_id).entries
        self.assertEqual(entry["created_dirs"], [])

    def test_recovery_removes_a_directory_only_after_its_creation_was_saved(self):
        save = journal.Operation.save
        for saved in (False, True):
            with self.subTest(saved=saved):
                parent = self.home / ("recorded" if saved else "unrecorded")
                target = parent / "settings"
                plan = self.prepare(self.edit(A, path=target), self.edit(B, path=target))

                def interrupt(operation):
                    if operation.entries and operation.entries[-1]["created_dirs"]:
                        if saved:
                            save(operation)
                        raise Crash
                    save(operation)

                with (
                    mock.patch.object(journal.Operation, "save", interrupt),
                    mock.patch.object(apply._Run, "_fail_entry", return_value=None),
                    mock.patch.object(apply, "_fail_run", side_effect=Crash),
                    self.assertRaises(Crash),
                ):
                    self.apply(plan)
                self.assertTrue(parent.is_dir())
                self.assertFalse(target.exists())
                (receipt,) = journal.find_unfinished(self.state)
                (planned,) = journal.load(self.state, receipt).entries
                self.assertEqual(planned["status"], journal.ENTRY_PLANNED)
                self.assertEqual(planned["created_dirs"], [str(parent)] if saved else [])
                self.assertEqual(apply.recover_operation(self.env), [receipt])
                self.assertEqual(parent.exists(), not saved)

    @skipUnless(POSIX, "POSIX file modes")
    def test_explicit_mode_requires_owner_read_on_creation_only(self):
        for mode in (0, 0o200, 0o077):
            self.refused(self.edit(A, mode=mode), self.edit(B, mode=mode))
        self.write(self.path, b"original", 0o600)
        self.apply(Plan([self.edit(A, mode=0), self.edit(B, mode=0)]))
        self.assertEqual(self.mode(self.path), 0o600)

    def test_equal_bytes_still_move_ownership_and_empty_is_not_absent(self):
        self.write(self.path, b"")
        first = self.edit(A, b"")
        transform = mock.Mock(wraps=first.transform)
        plan = self.prepare(replace(first, transform=transform), first)
        transform.assert_called_once_with(b"")
        self.assertEqual(plan.work[0].claims, (A,))
        with self.assertRaises(StaleError):
            plan.work[0].transform(None)
        observer = replace(self.fake.observer, member=lambda ref: b"")
        with mock.patch.object(apply, "atomic_write") as write:
            receipt = self.apply(replace(plan, wanted={A: ""}), observer=observer)
        write.assert_not_called()
        (entry,) = journal.load(self.state, receipt).entries
        self.assertEqual(entry.get("effect"), "none")
        self.assertEqual(self.path.read_bytes(), b"")
        owned = {("example", "mcp", "a")}
        self.assertEqual(journal.owned_items(self.state), owned)
        self.assertEqual(journal.tables(self.state)[journal.BASELINE].keys(), owned)
        self.path.write_bytes(b"external")
        undo.undo(self.env)
        self.assertEqual(self.path.read_bytes(), b"external")
        self.assertFalse(journal.owned_items(self.state))
        self.assertFalse(journal.tables(self.state)[journal.BASELINE])

    def test_incompatible_edits_never_run_a_subset(self):
        callback = mock.Mock(side_effect=broken)
        first, second = replace(self.edit(A), transform=callback), self.edit(B)
        for changes in (
            dict(postcondition=None),
            dict(claims=()),
            dict(mode=0o600),
            dict(releases=(A,)),
            dict(releases=(C, C)),
            dict(claims=(replace(B, tool="other"),)),
            dict(affected=(("other", Kind.SKILLS),)),
            dict(claims=(replace(B, kind=Kind.INSTRUCTIONS),)),
        ):
            with self.subTest(changes=changes):
                self.refused(first, replace(second, **changes), self.edit(C))
        self.refused(replace(first, releases=(C,)), replace(second, releases=(C,)))
        source = self.env.config_dir / "source"
        self.refused(replace(first, path=source), replace(second, path=source))
        with self.assertRaises(PlaceError):
            preflight.show_refusals(
                self.env, Plan([replace(op, claims=()) for op in (first, second)])
            )
        callback.assert_not_called()

    def test_stale_precedes_modes_refs_and_callbacks(self):
        check = mock.Mock(side_effect=broken)
        first = replace(self.edit(A), transform=check)
        for old in (None, fingerprint(b"one")):
            with self.assertRaises(StaleError):
                self.prepare(
                    replace(first, expect_sha256=old),
                    replace(
                        self.edit(B), mode=0, releases=(A,), expect_sha256=fingerprint(b"other")
                    ),
                )
        second = self.edit(B)
        self.write(self.path, b"")
        with self.assertRaises(StaleError):
            self.apply(Plan([first, second]))
        check.assert_not_called()
        self.assertFalse(journal.list_operations(self.state))

    def test_exact_dependencies_checked_before_a_failed_edit_can_drop_out(self):
        first, second = self.edit(A), self.edit(B)
        link = self.home / "demo"
        consumer = WantedLink(link, self.env.config_dir, B)
        for other in (
            replace(second, path=self.home / "elsewhere", claims=(), releases=(B,)),
            self.fake.step(["do"], ["undo"], "change", item=B),
            Link(link, self.env.config_dir, "link", consumers=(consumer,)),
            Transfer(link, self.env.config_dir, "transfer", consumers=(consumer,)),
            RecordBaseline(((B, "example", "absent"),)),
        ):
            batch = [replace(first, transform=broken), other, second]
            self.refused(*batch)
            shown = preflight.show_refusals(self.env, Plan(batch))
            self.assertFalse(shown.work)
            self.assertEqual({c.subject for c in shown.conflicts}, {A, B})
        for good in (True, False):
            plan = self.prepare(first if good else replace(first, transform=broken), second)
            for field in ("adopt", "disown"):
                with self.assertRaises(PlanError):
                    self.apply(plan, **{field: (B,)})
        self.assertFalse(journal.list_operations(self.state))

    def test_failures_are_masked_and_a_direct_apply_cannot_silently_reduce(self):
        refs = [replace(A, key="ghp_" + ch * 36) for ch in "ab"]
        first, second = self.edit(refs[0]), self.edit(refs[1], b"2")
        independent = self.edit(C, path=self.home / "other")
        for bad in (
            replace(second, transform=broken),
            replace(second, transform=lambda old: None),
            replace(second, postcondition=broken),
            replace(second, postcondition=lambda final: False),
            replace(second, transform=lambda old: b"2"),
        ):
            plan = self.prepare(first, independent, bad)
            self.assertEqual(plan.work, [independent])
            self.assertEqual([c.subject for c in plan.conflicts], refs)
            self.assertEqual(len({c.key for c in plan.conflicts}), 1)
            self.assertEqual(len({c.reason for c in plan.conflicts}), 2)
            self.assertNotIn(SENTINEL, render_plan(plan))
            self.assertNotIn(refs[0].key, render_plan(plan))
            with self.assertRaises(PlaceError) as raised:
                self.apply(Plan([first, independent, bad]))
            self.assertEqual(raised.exception.ops, (first, bad))
            self.assertFalse(journal.list_operations(self.state))
        receipt = self.apply(plan)
        self.assertNotIn(SENTINEL, str(journal.load(self.state, receipt).data))
        self.assertFalse(self.path.exists())
        self.assertTrue(independent.path.exists())

    def test_delete_authority_is_still_exact_and_verified(self):
        self.write(self.path, b"old")
        remove = replace(
            self.edit(A),
            claims=(),
            releases=(A,),
            transform=lambda data: b"",
            postcondition=lambda data: b"old" not in data,
        )
        plan = self.prepare(remove, self.edit(B, b"new"))
        grant = DeleteAuthority(A, fingerprint(b"old"), preflight.place(remove))
        observer = replace(
            self.fake.observer,
            member=lambda ref: b"old" if b"old" in self.path.read_bytes() else None,
        )
        for grants in ((), (grant, grant)):
            with self.assertRaises(PlanError):
                self.apply(plan, delete_authority=grants, observer=observer)
        self.assertFalse(journal.list_operations(self.state))
        with self.assertRaises(ApplyError):
            self.apply(
                plan,
                delete_authority=[grant],
                observer=replace(observer, member=lambda ref: b"old"),
            )
        self.assertEqual(self.path.read_bytes(), b"old")
        self.apply(plan, delete_authority=[grant], observer=observer)
        self.assertEqual(self.path.read_bytes(), b"new")
        self.assertEqual(journal.owned_items(self.state), {("example", "skills", "a")})
        undo.undo(self.env)
        self.assertFalse(journal.owned_items(self.state))
        self.assertEqual(self.path.read_bytes(), b"old")

    def test_stale_before_lock_and_after_capture(self):
        self.write(self.path, b"old")
        plan = self.prepare(self.edit(A), self.edit(B))
        self.path.write_bytes(b"changed")
        with self.assertRaises(StaleError):
            self.apply(plan)
        self.assertFalse(journal.list_operations(self.state))
        self.path.write_bytes(b"old")
        capture = backup.capture

        def race(*args):
            state = capture(*args)
            self.path.write_bytes(b"external")
            return state

        with mock.patch.object(backup, "capture", race), self.assertRaises(ApplyError) as raised:
            self.apply(plan)
        self.assertTrue(raised.exception.stale)
        self.assertTrue(raised.exception.reverted)
        self.assertEqual(self.path.read_bytes(), b"external")

    def test_stale_dangling_file_link_after_confirmation(self):
        if not can_make_file_link(self.root):
            self.skipTest("file symlinks unavailable")
        real = self.write(self.root / "real", b"old")
        os.symlink(real, self.path)
        edits = [self.edit(A), self.edit(B)]
        plan = self.prepare(*edits)
        real.unlink()
        with self.assertRaises(PlaceError):
            self.prepare(*edits)
        with self.assertRaises(StaleError) as raised:
            self.apply(plan)
        self.assertEqual(resolve._stop_for(mock.Mock(env=self.env), raised.exception).code, 4)
        self.assertFalse(journal.list_operations(self.state))
        self.assertTrue(self.path.is_symlink())
        self.assertFalse(real.exists())

    def test_stale_hash_during_capture_but_not_storage_errors(self):
        self.write(self.path, b"old")
        plan = self.prepare(self.edit(A), self.edit(B))
        for error in (BackupError("cannot capture"), PermissionError(), OSError()):
            with (
                mock.patch.object(backup, "capture", side_effect=error),
                self.assertRaises(ApplyError) as raised,
            ):
                self.apply(plan)
            self.assertTrue(raised.exception.reverted)
            self.assertFalse(raised.exception.stale)
            self.assertEqual(resolve._stop_for(mock.Mock(env=self.env), raised.exception).code, 1)
            self.assertEqual(self.path.read_bytes(), b"old")

        capture = backup.capture

        def race(state_dir, op_id, path, slot):
            before = backup.describe(path)
            path.write_bytes(b"external")
            return capture(state_dir, op_id, path, slot, current=before)

        with mock.patch.object(backup, "capture", race), self.assertRaises(ApplyError) as raised:
            self.apply(plan)
        self.assertTrue(raised.exception.reverted)
        self.assertTrue(raised.exception.stale)
        self.assertEqual(resolve._stop_for(mock.Mock(env=self.env), raised.exception).code, 4)
        (failed,) = journal.load(self.state, raised.exception.op_id).entries
        self.assertEqual(failed["effect"], "none")
        self.assertNotIn("before", failed)
        self.assertEqual(self.path.read_bytes(), b"external")
        self.assertFalse(journal.find_unfinished(self.state))

    def test_disappearance_at_each_required_target_read_is_stale_and_reverts(self):
        earlier = self.edit(C, path=self.home / "earlier")
        read = Path.read_bytes
        replace_file = os.replace

        def busy_target(src, dst):
            if dst == self.path:
                raise PermissionError("busy")
            return replace_file(src, dst)

        # Once the earlier edit has run, the only reads of this path are for the composed edit.
        phases = ("describe", "capture", "transform input", "atomic", "replace", "retry")
        for phase in phases:
            with self.subTest(phase=phase):
                self.write(self.path, b"old")
                plan = self.prepare(earlier, self.edit(A), self.edit(B))
                reads = iter(phases)

                def disappear(path):
                    if path == self.path and earlier.path.exists() and next(reads) == phase:
                        path.unlink()
                    return read(path)

                with (
                    mock.patch.object(Path, "read_bytes", disappear),
                    mock.patch.object(atomic, "sys", platform="win32"),
                    mock.patch.object(atomic.os, "replace", busy_target),
                    self.assertRaises(ApplyError) as raised,
                ):
                    self.apply(plan)
                error = raised.exception
                self.assertFalse(self.path.exists())
                self.assertTrue(error.reverted)
                self.assertTrue(error.stale)
                self.assertEqual(resolve._stop_for(mock.Mock(env=self.env), error).code, 4)
                self.assertFalse(earlier.path.exists())
                self.assertFalse(journal.find_unfinished(self.state))
                self.assertFalse(journal.owned_items(self.state))
                first, failed = journal.load(self.state, error.op_id).entries
                self.assertTrue(first["reverted"])
                self.assertEqual(failed["effect"], "none")
                self.assertFalse(list(self.home.glob(".Settings.*.tmp")))

    def test_disappearance_while_describing_the_file_at_preflight_opens_no_journal(self):
        self.write(self.path, b"old")
        plan = self.prepare(self.edit(A), self.edit(B))
        read = Path.read_bytes

        def disappear_before_stat(path):
            data = read(path)
            if path == self.path:
                path.unlink()
            return data

        with (
            mock.patch.object(Path, "read_bytes", disappear_before_stat),
            self.assertRaises(StaleError),
        ):
            self.apply(plan)
        self.assertFalse(self.path.exists())
        self.assertFalse(journal.list_operations(self.state))

    def test_disappearance_during_readback_is_safe_only_without_replacement(self):
        describe = backup.describe
        read = Path.read_bytes
        for changed in (False, True):
            with self.subTest(changed=changed):
                self.write(self.path, b"old")
                marker = b"1" if changed else b""
                plan = self.prepare(self.edit(A, marker), self.edit(B, marker))

                def disappear(path):
                    if path == self.path and appended.called:
                        path.unlink()
                    return read(path)

                # The replacement, when needed, also reads the target for its hash.
                # Arm the deletion only inside the verification description.
                def verify(path):
                    with mock.patch.object(Path, "read_bytes", disappear):
                        return describe(path)

                with (
                    mock.patch.object(
                        journal.Operation, "append", autospec=True, side_effect=journal.Operation.append
                    ) as appended,
                    mock.patch.object(backup, "describe", verify),
                    self.assertRaises(ApplyError) as raised,
                ):
                    self.apply(plan)
                error = raised.exception
                self.assertFalse(self.path.exists())
                self.assertEqual(error.reverted, not changed)
                code = resolve._stop_for(mock.Mock(env=self.env), error).code
                self.assertEqual(code, 5 if changed else 4)
                pending = [error.op_id] if changed else []
                self.assertEqual(journal.find_unfinished(self.state), pending)

    def test_missing_backup_payload_destination_is_an_error_not_stale(self):
        self.write(self.path, b"old")
        plan = self.prepare(self.edit(A), self.edit(B))
        with (
            mock.patch.object(backup, "atomic_write", side_effect=FileNotFoundError),
            self.assertRaises(ApplyError) as raised,
        ):
            self.apply(plan)
        self.assertTrue(raised.exception.reverted)
        self.assertFalse(raised.exception.stale)
        self.assertEqual(resolve._stop_for(mock.Mock(env=self.env), raised.exception).code, 1)
        self.assertEqual(self.path.read_bytes(), b"old")
        self.assertFalse(journal.find_unfinished(self.state))

    def test_pinned_parent_disappearance_is_stale_but_other_parent_errors_are_not(self):
        target = self.home / "folder" / "settings"
        earlier = self.edit(C, path=self.home / "earlier")
        write = apply.atomic_write
        for problem in (FileNotFoundError, PermissionError, OSError):
            with self.subTest(problem=problem):
                missing = problem is FileNotFoundError
                self.write(target, b"old")
                plan = self.prepare(earlier, self.edit(A, path=target), self.edit(B, path=target))

                def race(path, data, **kwargs):
                    if path != target:
                        return write(path, data, **kwargs)
                    if missing:
                        target.unlink()
                        target.parent.rmdir()
                        return write(path, data, **kwargs)
                    with mock.patch.object(atomic.os.path, "realpath", side_effect=problem):
                        return write(path, data, **kwargs)

                with (
                    mock.patch.object(apply, "atomic_write", race),
                    self.assertRaises(ApplyError) as raised,
                ):
                    self.apply(plan)
                error = raised.exception
                self.assertTrue(error.reverted)
                self.assertEqual(error.stale, missing)
                code = resolve._stop_for(mock.Mock(env=self.env), error).code
                self.assertEqual(code, 4 if missing else 1)
                if missing:
                    self.assertFalse(target.parent.exists())
                else:
                    self.assertEqual(target.read_bytes(), b"old")
                self.assertFalse(earlier.path.exists())
                self.assertFalse(journal.owned_items(self.state))
                self.assertFalse(journal.find_unfinished(self.state))

    def test_unreadable_readback_requires_recovery_only_after_replacement(self):
        self.write(self.path, b"old")
        earlier = self.edit(C, path=self.home / "earlier")
        append, describe = journal.Operation.append, backup.describe
        for changed in (False, True):
            with self.subTest(changed=changed):
                marker = b"1" if changed else b""
                plan = self.prepare(earlier, self.edit(A, marker), self.edit(B, marker))
                planned = None

                def arm(operation, entry):
                    nonlocal planned
                    append(operation, entry)
                    if entry["path"] == str(self.path):
                        planned = journal.load(self.state, operation.id).entries[-1]

                def unreadable(path):
                    if path == self.path and planned is not None:
                        raise PermissionError
                    return describe(path)

                with (
                    mock.patch.object(journal.Operation, "append", arm),
                    mock.patch.object(backup, "describe", unreadable),
                    self.assertRaises(ApplyError) as raised,
                ):
                    self.apply(plan)
                error = raised.exception
                code = resolve._stop_for(mock.Mock(env=self.env), error).code
                self.assertEqual(code, 5 if changed else 1)
                self.assertEqual(error.reverted, not changed)
                self.assertFalse(error.stale)
                self.assertEqual(planned["status"], journal.ENTRY_PLANNED)
                self.assertEqual(planned.get("effect"), None if changed else "none")
                self.assertFalse(journal.owned_items(self.state))
                if changed:
                    self.assertEqual(self.path.read_bytes(), b"old11")
                    self.assertEqual(journal.find_unfinished(self.state), [error.op_id])
                    self.assertEqual(apply.recover_operation(self.env), [error.op_id])
                self.assertFalse(earlier.path.exists())
                self.assertEqual(self.path.read_bytes(), b"old")
                self.assertFalse(journal.find_unfinished(self.state))

    def test_stale_readback_without_replacement_preserves_external_bytes(self):
        self.write(self.path, b"old")
        earlier = self.edit(C, path=self.home / "earlier")
        plan = self.prepare(earlier, self.edit(A, b""), self.edit(B, b""))
        append = journal.Operation.append

        def race(operation, entry):
            append(operation, entry)
            if entry["path"] == str(self.path):
                self.path.write_bytes(b"external")

        with (
            mock.patch.object(journal.Operation, "append", race),
            self.assertRaises(ApplyError) as raised,
        ):
            self.apply(plan)
        self.assertTrue(raised.exception.reverted)
        self.assertTrue(raised.exception.stale)
        self.assertEqual(resolve._stop_for(mock.Mock(env=self.env), raised.exception).code, 4)
        failed = journal.load(self.state, raised.exception.op_id).entries[-1]
        self.assertEqual(failed["effect"], "none")
        self.assertFalse(earlier.path.exists())
        self.assertEqual(self.path.read_bytes(), b"external")
        self.assertFalse(journal.owned_items(self.state))
        self.assertFalse(journal.find_unfinished(self.state))

    def test_later_failure_rolls_back_or_leaves_recoverable_operation(self):
        self.write(self.path, b"old")
        later = EditFile(self.home / "later", lambda old: 0, None, "fail")
        plan = self.prepare(self.edit(A), self.edit(B), later)
        with self.assertRaises(ApplyError) as raised:
            self.apply(plan)
        self.assertTrue(raised.exception.reverted)
        self.assertEqual(self.path.read_bytes(), b"old")
        with (
            mock.patch.object(backup, "restore", side_effect=OSError),
            self.assertRaises(ApplyError) as raised,
        ):
            self.apply(plan)
        self.assertFalse(raised.exception.reverted)
        self.assertEqual(journal.find_unfinished(self.state), [raised.exception.op_id])
        apply.recover_operation(self.env)
        self.assertEqual(self.path.read_bytes(), b"old")
        self.assertFalse(journal.owned_items(self.state))

    def test_a_new_leaf_symlink_at_atomic_write_is_stale_and_reverts_earlier_work(self):
        if not can_make_file_link(self.root):
            self.skipTest("file symlinks unavailable")
        self.write(self.path, b"old")
        other = self.write(self.root / "other", b"old")
        earlier = EditFile(self.home / "early", lambda old: b"early", None, "early")
        plan = self.prepare(earlier, self.edit(A), self.edit(B))
        original = apply.atomic_write

        def race(path, *args, **kwargs):
            if path == self.path.resolve():
                path.unlink()
                os.symlink(other, path)
            original(path, *args, **kwargs)

        with (
            mock.patch.object(apply, "atomic_write", race),
            self.assertRaises(ApplyError) as raised,
        ):
            self.apply(plan)
        self.assertEqual(other.read_bytes(), b"old")
        self.assertTrue(self.path.is_symlink())
        self.assertTrue(self.path.samefile(other))
        self.assertTrue(raised.exception.stale)
        self.assertTrue(raised.exception.reverted)
        self.assertFalse(earlier.path.exists())
        self.assertFalse(journal.find_unfinished(self.state))
        self.assertFalse(journal.owned_items(self.state))
        failed = journal.load(self.state, raised.exception.op_id).entries[-1]
        self.assertEqual(failed["effect"], "none")

    def test_an_unrecognized_readback_needs_recovery_without_overwriting_it(self):
        self.write(self.path, b"old")
        plan = self.prepare(self.edit(A), self.edit(B))
        original = apply.atomic_write

        def race(path, *args, **kwargs):
            original(path, *args, **kwargs)
            path.write_bytes(b"external")

        with (
            mock.patch.object(apply, "atomic_write", race),
            self.assertRaises(ApplyError) as raised,
        ):
            self.apply(plan)
        self.assertFalse(raised.exception.reverted)
        self.assertEqual(journal.find_unfinished(self.state), [raised.exception.op_id])
        self.assertEqual(self.path.read_bytes(), b"external")

    def test_interrupts_during_preparation_do_not_become_conflicts(self):
        for field in ("transform", "postcondition"):
            interrupted = replace(self.edit(B), **{field: mock.Mock(side_effect=KeyboardInterrupt)})
            with self.assertRaises(KeyboardInterrupt):
                self.prepare(self.edit(A), interrupted)
        self.assertFalse(journal.list_operations(self.state))

    def test_unreadable_nonregular_and_stale_groups_stop_before_callbacks(self):
        callback = mock.Mock()
        first, second = replace(self.edit(A), transform=callback), self.edit(B)
        path = self.home / "another"
        other = [self.edit(replace(C, key=name), path=path) for name in ("x", "y")]
        self.write(path, b"late")
        with self.assertRaises(StaleError):
            self.prepare(first, *other, second)
        with mock.patch("pathlib.Path.read_bytes", side_effect=PermissionError):
            self.refused(first, second)
        self.path.mkdir()
        self.refused(first, second)
        callback.assert_not_called()

    def alias(self):
        if not can_make_dir_link(self.root):
            self.skipTest("directory links unavailable")
        self.write(self.path, b"old")
        alias = self.root / "alias"
        fsops.create_dir_link(alias, self.home)
        return alias / self.path.name

    def retarget(self, path, data):
        other = self.write(self.root / "other" / path.name, data)
        fsops.remove_link(path.parent)
        fsops.create_dir_link(path.parent, other.parent)
        return other

    def test_absorbed_route_is_checked_before_lock_and_after_an_earlier_effect(self):
        alias = self.alias()
        first, second = self.edit(A), self.edit(B, path=alias)
        plan = self.prepare(first, second)
        other = self.retarget(alias, b"old")
        with self.assertRaises(StaleError):
            self.apply(plan)
        self.assertFalse(journal.list_operations(self.state))
        fsops.remove_link(alias.parent)
        fsops.create_dir_link(alias.parent, self.home)
        earlier = EditFile(self.home / "early", lambda old: b"early", None, "early")
        plan = self.prepare(earlier, first, second)
        original = apply.atomic_write

        def write(path, *args, **kwargs):
            original(path, *args, **kwargs)
            if path == earlier.path:
                self.retarget(alias, b"old")

        with (
            mock.patch.object(apply, "atomic_write", write),
            self.assertRaises(ApplyError) as raised,
        ):
            self.apply(plan)
        self.assertTrue(raised.exception.stale)
        self.assertTrue(raised.exception.reverted)
        self.assertFalse(earlier.path.exists())
        self.assertEqual((self.path.read_bytes(), other.read_bytes()), (b"old", b"old"))

    def test_refused_route_after_journaling_keeps_an_externally_created_directory(self):
        alias = self.alias().parent
        target = self.home / "child" / "settings"
        other = self.root / "other"
        other.mkdir()
        plan = self.prepare(
            self.edit(A, path=target), self.edit(B, path=alias / "child" / "settings")
        )
        append = journal.Operation.append

        def race(operation, entry):
            append(operation, entry)
            planned = journal.load(self.state, operation.id).entries[-1]
            self.assertEqual(planned["created_dirs"], [])
            target.parent.mkdir()
            fsops.remove_link(alias)
            fsops.create_dir_link(alias, other)

        with (
            mock.patch.object(journal.Operation, "append", race),
            self.assertRaises(ApplyError) as raised,
        ):
            self.apply(plan)
        self.assertTrue(raised.exception.stale)
        self.assertTrue(raised.exception.reverted)
        self.assertTrue(target.parent.is_dir())
        self.assertFalse(target.exists())
        self.assertFalse((other / "child" / "settings").exists())
        (failed,) = journal.load(self.state, raised.exception.op_id).entries
        self.assertEqual(failed["created_dirs"], [])

    def test_redirected_physical_parent_blocks_undo_even_with_identical_bytes_and_force(self):
        if not can_make_dir_link(self.root):
            self.skipTest("directory links unavailable")
        real, moved = self.home / "real", self.home / "moved"
        target = self.write(real / "settings", b"old")
        other = self.write(self.home / "other" / "settings", b"old12")
        receipt = self.apply(self.prepare(self.edit(A, path=target), self.edit(B, b"2", target)))
        real.rename(moved)
        fsops.create_dir_link(real, other.parent)
        staged, _ = fsops.swap_siblings(other, receipt)
        staged.write_bytes(b"external")
        for force in (False, True):
            with self.assertRaises(RevertError):
                undo.undo(self.env, force=force)
            self.assertEqual(other.read_bytes(), b"old12")
            self.assertEqual(staged.read_bytes(), b"external")
            self.assertEqual((moved / "settings").read_bytes(), b"old12")
            self.assertEqual(len(journal.list_operations(self.state)), 1)
            self.assertFalse(journal.find_unfinished(self.state))
        fsops.remove_link(real)
        moved.rename(real)
        undo.undo(self.env)
        self.assertEqual(target.read_bytes(), b"old")
        self.assertEqual(other.read_bytes(), b"old12")

    def test_redirected_created_directory_or_parent_blocks_rollback_until_repaired(self):
        if not can_make_dir_link(self.root):
            self.skipTest("directory links unavailable")
        save = journal.Operation.save
        for leaf in (False, True):
            with self.subTest(leaf=leaf):
                base = self.home / ("leaf" if leaf else "ancestor")
                real = base / "real"
                real.mkdir(parents=True)
                target = real / "child" / "settings"
                external = base / "other" / "child"
                external.mkdir(parents=True)
                route = target.parent if leaf else real
                moved = base / "moved"
                plan = self.prepare(self.edit(A, path=target), self.edit(B, path=target))

                def redirect(operation):
                    save(operation)
                    if operation.entries and operation.entries[-1]["created_dirs"] and not moved.exists():
                        route.rename(moved)
                        fsops.create_dir_link(route, external if leaf else external.parent)

                with (
                    mock.patch.object(journal.Operation, "save", redirect),
                    self.assertRaises(ApplyError) as raised,
                ):
                    self.apply(plan)
                self.assertFalse(raised.exception.reverted)
                receipt = raised.exception.op_id
                self.assertEqual(journal.find_unfinished(self.state), [receipt])
                for force in (False, True):
                    with self.assertRaises(RevertError):
                        apply.recover_operation(self.env, force=force)
                    self.assertTrue(external.is_dir())
                    self.assertEqual(fsops.link_kind(route), fsops.native_link_kind())
                fsops.remove_link(route)
                moved.rename(route)
                self.assertEqual(apply.recover_operation(self.env), [receipt])
                self.assertFalse(target.parent.exists())
                self.assertTrue(external.is_dir())
                self.assertFalse(journal.find_unfinished(self.state))

    def test_redirect_during_restore_cannot_replace_or_settle_external_files(self):
        if not can_make_dir_link(self.root):
            self.skipTest("directory links unavailable")
        real, moved = self.home / "real", self.home / "moved"
        target = self.write(real / "settings", b"old")
        other = self.write(self.home / "other" / "settings", b"old12")
        receipt = self.apply(self.prepare(self.edit(A, path=target), self.edit(B, b"2", target)))
        staged, _ = fsops.swap_siblings(other, receipt)
        staged.write_bytes(b"external")
        rename = fsops.rename_entry

        def redirect(src, dst, **kwargs):
            if dst == target:
                real.rename(moved)
                fsops.create_dir_link(real, other.parent)
            rename(src, dst, **kwargs)

        with mock.patch.object(fsops, "rename_entry", redirect), self.assertRaises(RevertError):
            undo.undo(self.env)
        (pending,) = journal.find_unfinished(self.state)
        for force in (False, True):
            with self.assertRaises(RevertError):
                undo.undo(self.env, force=force)
            self.assertEqual(other.read_bytes(), b"old12")
            self.assertEqual(staged.read_bytes(), b"external")
            self.assertEqual((moved / "settings").read_bytes(), b"old12")
        fsops.remove_link(real)
        moved.rename(real)
        self.assertEqual(undo.undo(self.env).recovered, [pending])
        self.assertEqual(target.read_bytes(), b"old")
        self.assertFalse(fsops.swap_siblings(target, receipt)[0].exists())
        self.assertEqual(staged.read_bytes(), b"external")
        self.assertFalse(journal.find_unfinished(self.state))

    def test_interrupted_undo_retries_directory_cleanup_even_when_file_is_already_gone(self):
        if not can_make_dir_link(self.root):
            self.skipTest("directory links unavailable")
        real, moved = self.home / "real", self.home / "moved"
        real.mkdir()
        target = real / "child" / "settings"
        external = self.home / "other" / "child"
        external.mkdir(parents=True)
        self.apply(self.prepare(self.edit(A, path=target), self.edit(B, path=target)))
        remove = fsops.remove_empty_dirs

        def redirect(dirs, **kwargs):
            real.rename(moved)
            fsops.create_dir_link(real, external.parent)
            remove(dirs, **kwargs)

        with mock.patch.object(fsops, "remove_empty_dirs", redirect), self.assertRaises(RevertError):
            undo.undo(self.env)
        (pending,) = journal.find_unfinished(self.state)
        self.assertTrue(external.is_dir())
        self.assertEqual(list((moved / "child").iterdir()), [])
        with self.assertRaises(RevertError):
            undo.undo(self.env, force=True)
        fsops.remove_link(real)
        moved.rename(real)
        self.assertEqual(undo.undo(self.env).recovered, [pending])
        self.assertFalse(target.parent.exists())
        self.assertTrue(external.is_dir())
        self.assertFalse(journal.find_unfinished(self.state))

    def test_undo_allows_a_genuinely_missing_pinned_parent(self):
        target = self.home / "real" / "settings"
        self.apply(self.prepare(self.edit(A, path=target), self.edit(B, path=target)))
        target.unlink()
        target.parent.rmdir()
        undo.undo(self.env)
        self.assertFalse(target.parent.exists())
        self.write(target, b"original")
        self.apply(self.prepare(self.edit(A, path=target), self.edit(B, path=target)))
        target.unlink()
        target.parent.rmdir()
        undo.undo(self.env, force=True)
        self.assertEqual(target.read_bytes(), b"original")

    def test_undo_uses_real_spelling_after_retarget_for_existing_and_new_files(self):
        alias = self.alias()
        for present in (True, False):
            if not present:
                self.path.unlink()
                fsops.remove_link(alias.parent)
                fsops.create_dir_link(alias.parent, self.home)
            plan = self.prepare(self.edit(A, path=alias), self.edit(B))
            receipt = self.apply(plan)
            (entry,) = journal.load(self.state, receipt).entries
            self.assertEqual(entry["path"], str(alias))
            self.assertEqual(entry["real_path"], str(self.path))
            final = self.path.read_bytes()
            other = self.retarget(alias, final)
            undo.undo(self.env)
            self.assertEqual(other.read_bytes(), final)
            self.assertEqual(
                self.path.read_bytes() if present else self.path.exists(),
                b"old" if present else False,
            )

    def test_link_transfer_and_cli_dependencies_on_absorbed_paths(self):
        alias = self.alias()
        first, second = self.edit(A), self.edit(B, path=alias)
        for op in (
            Link(alias.parent, self.home, "link"),
            Transfer(alias.parent, self.home, "keep"),
            self.fake.step(["do", str(alias)], ["undo"], "cli"),
            self.fake.step(["do"], ["undo"], "cli", storage=alias),
        ):
            self.refused(first, op, second)

        outer = self.root / "outer"
        fsops.create_dir_link(outer, alias.parent)
        self.refused(
            first, Link(alias.parent, self.home, "link"), replace(second, path=outer / alias.name)
        )

    def test_a_source_boundary_that_moves_after_preview_is_rechecked(self):
        alias = self.alias()
        plan = self.prepare(self.edit(A), self.edit(B, path=alias))
        self.env.config_dir.rmdir()
        fsops.create_dir_link(self.env.config_dir, self.home)
        with self.assertRaises(StaleError):
            self.apply(plan)
        self.assertFalse(journal.list_operations(self.state))

    def test_final_symlink_survives_but_distinct_names_and_source_are_refused(self):
        if not can_make_file_link(self.root):
            self.skipTest("file symlinks unavailable")
        target = self.write(self.root / "real" / "file", b"old")
        os.symlink(target, self.path)
        first, second = self.edit(A), self.edit(B)
        self.refused(first, second, self.edit(C, path=target))
        self.refused(first, second, Link(target.parent, self.home, "link"))
        self.apply(self.prepare(first, second))
        self.assertTrue(self.path.is_symlink())
        self.assertEqual(target.read_bytes(), b"old11")
        undo.undo(self.env)
        self.assertEqual(target.read_bytes(), b"old")
        self.path.unlink()
        source = self.write(self.env.config_dir / "real", b"old")
        os.symlink(source, self.path)
        self.refused(first, second)
        source.unlink()
        self.refused(first, second)
