"""CLI steps with a subject (docs/decisions/0027, part 16b): the checks before and after every
command and every inverse, the journal fields, manual recovery, and a crash at every durable step.

The tool is `FakeTool`: its items are in memory and no program is started.
"""

import contextlib
import hashlib
import json
import unittest
from dataclasses import replace
from unittest import mock

import _bootstrap  # noqa: F401  (adds src/ to sys.path)
from engine_support import EngineCase, FakeTool, can_make_dir_link
from one_setup_all_agents.engine import backup, clistep, fsops, journal, undo
from one_setup_all_agents.engine import revert as revert_module
from one_setup_all_agents.engine.apply import apply_plan
from one_setup_all_agents.engine.errors import (
    ApplyError,
    PlanError,
    RevertError,
    recovery_command,
    undo_command,
)
from one_setup_all_agents.model import UNKNOWN, EditFile, ItemRef, Kind, Plan

ONE, TWO = (ItemRef("example", Kind.MCP, name) for name in ("one", "two"))
REMOVE, READD = ["tool", "remove", "one"], ["tool", "add", "one", "old"]
ADD, UNADD = ["tool", "add", "one", "new"], ["tool", "remove", "one", "new"]
OTHER, UNOTHER = ["tool", "add", "two"], ["tool", "remove", "two"]


class StepCase(EngineCase):
    def setUp(self) -> None:
        super().setUp()
        self.fake = self.tool()
        self.fake.items[ONE] = b"old"
        self.file = self.write(self.home / "a.txt", b"original\r\n")
        self.state.mkdir()
        journal.set_owned(self.state, "example", "mcp", ["one"])

    def chain(self) -> list:
        """The replacement of item one: old, then absent, then new."""
        remove = self.fake.step(REMOVE, READD, "remove one", item=ONE, old="old", new=None)
        return [remove, self.fake.step(ADD, UNADD, "add one", item=ONE, claims=(ONE,))]

    def other(self):
        return self.fake.step(OTHER, UNOTHER, "add two", item=TWO, claims=(TWO,))

    def edit(self) -> EditFile:
        before = hashlib.sha256(self.file.read_bytes()).hexdigest()
        return EditFile(self.file, lambda _old: b"changed", before, "edit a.txt")

    def apply(self, *ops, observer="own") -> str:
        observer = self.fake.observer if observer == "own" else observer
        plan = Plan(list(ops))
        return apply_plan(self.env, plan, label="test", run_cli=self.fake, observer=observer)

    def undo(self, *, observer="own", **options):
        observer = self.fake.observer if observer == "own" else observer
        return undo.undo(self.env, run_cli=self.fake, observer=observer, **options)

    def entries(self, op_id: str | None = None) -> list[dict]:
        """The entries of `op_id`, or of the newest operation that is not an undo."""
        applied = [op["id"] for op in journal.list_operations(self.state) if op["kind"] == "apply"]
        op_id = op_id or applied[0]
        return journal.load(self.state, op_id).entries

    def refused(self, says: str, **options) -> RevertError:
        """An undo that changes nothing: no item, no file, no inverse command."""
        items, calls, content = dict(self.fake.items), len(self.fake.calls), self.file.read_bytes()
        with self.assertRaises(RevertError) as ctx:
            self.undo(**options)
        self.assertIn(says, str(ctx.exception))
        self.assertEqual(self.fake.items, items)
        self.assertEqual(len(self.fake.calls), calls)
        self.assertEqual(self.file.read_bytes(), content)
        return ctx.exception

    def assert_initial(self) -> None:
        self.assertEqual(self.fake.items, {ONE: b"old"})
        self.assertEqual(self.file.read_bytes(), b"original\r\n")
        self.assertEqual(journal.owned_items(self.state), {("example", "mcp", "one")})
        self.assertEqual(journal.find_unfinished(self.state), [])


class ForwardTests(StepCase):
    def test_the_journal_holds_the_contract_fields_and_only_hashes(self):
        op_id = self.apply(*self.chain(), self.edit())
        first, second, _edit = self.entries(op_id)
        old, new = (hashlib.sha256(m).hexdigest() for m in (b"old", b"new"))
        storage = clistep.storage_id(self.fake.storage)
        for entry, states in ((first, (old, "absent")), (second, ("absent", new))):
            self.assertEqual(entry["subject"], {"tool": "example", "kind": "mcp", "key": "one"})
            self.assertEqual(entry["storage"], storage)
            self.assertEqual((entry["before_fingerprint"], entry["after_fingerprint"]), states)
            self.assertNotIn("effect", entry)
            self.assertNotIn("inverse_started", entry)
        text = journal.journal_path(self.state, op_id).read_text("utf-8")
        self.assertNotIn(self.fake.storage.name, text)

    def test_a_raw_member_never_reaches_the_disk_or_a_message(self):
        secret = "FAKE-MEMBER-SECRET-ccc333"
        self.fake.items[ONE] = secret.encode()
        step = self.fake.step(ADD, UNADD, "replace one", item=ONE, old=secret, new="new")
        op_id = self.apply(step)
        self.fake.put(ONE, secret.encode() + b"!")
        error = self.refused("in another state")
        self.assertNotIn(secret, str(error))
        self.assertNotIn(secret, journal.journal_path(self.state, op_id).read_text("utf-8"))

    def test_a_plan_with_a_step_is_refused_without_an_observer(self):
        with self.assertRaisesRegex(PlanError, "cannot be read"):
            self.apply(*self.chain(), observer=None)
        self.assertEqual((self.fake.calls, journal.list_operations(self.state)), ([], []))

    def test_unknown_matches_nothing_not_even_unknown(self):
        look = replace(self.fake.observer, member=lambda _ref: UNKNOWN)
        fails = replace(self.fake.observer, member=mock.Mock(side_effect=ValueError))
        nowhere = replace(self.fake.observer, storage=lambda _ref: None)
        step = self.chain()[0]
        for observer in (look, fails, nowhere):
            for before in ("unknown", step.before, None):
                with self.subTest(before=before), self.assertRaises(PlanError):
                    self.apply(replace(step, before=before), observer=observer)
        with self.assertRaisesRegex(PlanError, "expected state of its item is not known"):
            self.apply(replace(step, before="unknown"))
        self.assertEqual((self.fake.calls, journal.list_operations(self.state)), ([], []))

    def test_a_step_in_another_storage_is_refused(self):
        moved = replace(self.fake.observer, storage=lambda _ref: self.home / "moved.json")
        with self.assertRaisesRegex(PlanError, "in another place now"):
            self.apply(*self.chain(), observer=moved)
        self.assertEqual((self.fake.calls, journal.list_operations(self.state)), ([], []))

    def changing_after(self, argv: list[str], change):
        """Runs `change` when the command `argv` has finished, before the next look."""

        def put(ref, member, put=self.fake.put):
            put(ref, member)
            if self.fake.calls[-1] == argv:
                change()

        self.enterContext(mock.patch.object(self.fake, "put", put))

    def test_a_mismatch_right_before_a_launch_has_no_effect_and_reverts_the_run(self):
        steps = [self.other(), *self.chain()]
        self.changing_after(OTHER, lambda: self.fake.items.__setitem__(ONE, b"somebody"))
        with self.assertRaises(ApplyError) as ctx:
            self.apply(*steps, self.edit())
        self.assertTrue(ctx.exception.reverted, "a step that was never launched is not ambiguous")
        self.assertTrue(ctx.exception.stale)
        self.assertIn("was not run", str(ctx.exception))
        self.assertEqual(self.fake.calls, [OTHER, UNOTHER])
        skipped = self.entries()[-1]
        self.assertEqual((skipped["status"], skipped["effect"]), ("failed", "none"))
        self.assertNotIn("result", skipped)
        self.assertEqual(self.fake.items, {ONE: b"somebody"})
        self.assertEqual(self.file.read_bytes(), b"original\r\n")
        self.assertEqual(journal.find_unfinished(self.state), [])
        self.assertIsNone(self.undo(), "nothing is left to undo")

    def test_a_command_whose_program_is_missing_has_no_effect_and_reverts_the_run(self):
        self.fake.not_found = [ADD]
        with self.assertRaises(ApplyError) as ctx:
            self.apply(self.other(), *self.chain(), self.edit())
        self.assertTrue(ctx.exception.reverted)
        self.assertFalse(ctx.exception.stale)
        self.assertIn("the program tool was not found", str(ctx.exception))
        self.assertEqual(self.fake.calls, [OTHER, REMOVE, READD, UNOTHER])
        entry = self.entries()[-1]
        self.assertEqual((entry["status"], entry["effect"]), ("failed", "none"))
        self.assertNotIn("result", entry)
        self.assert_initial()

    def test_a_program_that_disappears_during_the_run_needs_no_inspection(self):
        self.fake.not_found = [ADD, READD]
        with self.assertRaises(ApplyError) as ctx:
            self.apply(self.other(), *self.chain())
        self.assertFalse(ctx.exception.reverted)
        (op_id,) = journal.find_unfinished(self.state)
        self.assertIn(f"Run `{recovery_command(self.env, op_id)}` to resume", str(ctx.exception))
        self.assertEqual(self.fake.calls, [OTHER, REMOVE])
        self.fake.not_found = []
        self.undo()
        self.assertEqual(self.fake.calls, [OTHER, REMOVE, READD, UNOTHER])
        self.assert_initial()

    def test_a_storage_that_moves_while_a_command_runs_stops_the_run(self):
        steps = self.chain()
        places = {"now": self.fake.storage}
        observer = replace(self.fake.observer, storage=lambda _ref: places["now"])
        self.changing_after(OTHER, lambda: places.update(now=self.home / "moved.json"))
        with self.assertRaises(ApplyError) as ctx:
            self.apply(self.other(), *steps, observer=observer)
        # The readback of the first step already misses it, so that step is not verified.
        self.assertFalse(ctx.exception.reverted)
        self.assertEqual(self.fake.calls, [OTHER])

    def test_a_storage_link_that_leads_elsewhere_after_the_preflight_stops_the_step(self):
        """The item is the same in both places, so only the place itself tells them apart."""
        if not can_make_dir_link(self.root):
            self.skipTest("this machine cannot create a directory link")
        first, second, link = (self.home / name for name in ("first", "second", "tool"))
        first.mkdir()
        second.mkdir()
        fsops.create_dir_link(link, first)
        self.fake.storage = link / "servers.json"

        def begin(*args, begin=journal.begin, **options):
            fsops.remove_link(link)
            fsops.create_dir_link(link, second)
            return begin(*args, **options)

        with mock.patch.object(journal, "begin", begin), self.assertRaises(ApplyError) as ctx:
            self.apply(*self.chain())
        self.assertIn("another place than in the plan", str(ctx.exception))
        self.assertTrue(ctx.exception.reverted)
        self.assertEqual(self.entries()[-1]["effect"], "none")
        self.assertEqual(self.fake.calls, [])
        self.assert_initial()

    def test_a_chained_step_starts_from_the_state_the_last_one_left(self):
        remove, add = self.chain()
        op_id = self.apply(remove, replace(add, before="unknown"))
        self.assertEqual(self.entries(op_id)[1]["before_fingerprint"], "absent")

    def test_a_nonzero_exit_stays_ambiguous_although_nothing_changed(self):
        self.fake.fail_on.append(ADD)
        with self.assertRaises(ApplyError) as ctx:
            self.apply(*self.chain())
        self.assertFalse(ctx.exception.reverted)
        self.assertEqual(self.fake.calls, [REMOVE, ADD], "no inverse runs")
        self.assertNotIn("effect", self.entries()[-1])
        self.assertEqual(len(journal.find_unfinished(self.state)), 1)

    def test_a_readback_that_is_not_as_wanted_is_not_verified(self):
        keeps = replace(self.chain()[1], keeps=lambda member: b"kept" in member)
        cases = {
            "not as wanted": (self.chain()[1], b"something else"),
            "is not there": (self.chain()[1], None),
            "lost fields": (keeps, b"new"),
            "cannot be compared": (replace(keeps, keeps=lambda _m: 1 / 0), b"new"),
            "still there": (self.chain()[0], b"old"),
        }
        for says, (step, left) in cases.items():
            with self.subTest(says=says):
                self.setUp()
                self.fake.effects = {}
                step = replace(step, storage=self.fake.storage)
                before = b"old" if step.wanted is None else None
                self.fake.put(ONE, before)
                self.fake.effects = {tuple(step.argv): (ONE, left)}
                with self.assertRaises(ApplyError) as ctx:
                    self.apply(step)
                self.assertIn(says, str(ctx.exception))
                self.assertFalse(ctx.exception.reverted)
                self.assertEqual(self.fake.calls, [list(step.argv)])

    def test_an_item_that_cannot_be_read_back_is_not_verified(self):
        looks = iter([b"old", b"old", UNKNOWN])
        observer = replace(self.fake.observer, member=lambda _ref: next(looks, UNKNOWN))
        with self.assertRaises(ApplyError) as ctx:
            self.apply(self.chain()[0], observer=observer)
        self.assertIn("cannot be read", str(ctx.exception))
        self.assertEqual(self.entries()[0]["after_fingerprint"], "unknown")
        self.assertEqual(self.fake.calls, [REMOVE])


class UndoTests(StepCase):
    def test_a_chain_is_undone_in_reverse_and_the_file_gets_its_exact_bytes(self):
        op_id = self.apply(*self.chain(), self.edit())
        self.assertEqual((self.fake.items, self.file.read_bytes()), ({ONE: b"new"}, b"changed"))
        self.fake.calls.clear()
        self.undo()
        self.assertEqual(self.fake.calls, [UNADD, READD])
        self.assert_initial()
        self.assertEqual(journal.load(self.state, op_id).status, journal.UNDONE)

    def test_a_changed_item_stops_the_undo_before_any_path_is_restored(self):
        # "Absent" is also the state before the add: there `--force` may acknowledge the add.
        for member, forces in ((b"somebody", (False, True)), (None, (False,))):
            with self.subTest(member=member):
                self.setUp()
                self.apply(*self.chain(), self.edit())
                self.fake.put(ONE, member)
                for force in forces:
                    self.refused("its item is in another state", force=force)
                self.assertEqual(len(journal.list_operations(self.state)), 1, "no undo was opened")
                self.fake.put(ONE, b"new")
                self.undo()
                self.assert_initial()

    def test_an_item_nobody_can_read_stops_the_undo_also_under_force(self):
        self.apply(*self.chain(), self.edit())
        unknown = replace(self.fake.observer, member=lambda _ref: UNKNOWN)
        moved = replace(self.fake.observer, storage=lambda _ref: self.home / "moved.json")
        cases = ((None, "cannot be read"), (unknown, "cannot be read"), (moved, "another place"))
        for observer, says in cases:
            for force in (False, True):
                with self.subTest(says=says, force=force):
                    self.refused(says, observer=observer, force=force)

    def test_a_damaged_entry_is_not_taken_for_one_of_an_older_version(self):
        op_id = self.apply(self.other())
        for field, broken in (("subject", None), ("after_fingerprint", "unknown")):
            with self.subTest(field=field):
                op = journal.load(self.state, op_id)
                good = op.entries[0][field]
                op.entries[0][field] = broken
                op.save()
                for force in (False, True):
                    self.refused("cannot be undone", force=force)
                op.entries[0][field] = good
                op.save()

    def test_a_change_between_the_check_and_the_inverse_stops_the_inverse(self):
        self.apply(*self.chain(), self.edit())
        self.fake.calls.clear()
        real = backup.restore

        def restore(*args):
            real(*args)
            self.fake.put(ONE, b"somebody")

        with mock.patch.object(revert_module.backup, "restore", restore):
            with self.assertRaises(RevertError) as ctx:
                self.undo()
        self.assertTrue(ctx.exception.partial, "the file was put back before the item changed")
        self.assertEqual((self.fake.calls, self.fake.items), ([], {ONE: b"somebody"}))
        self.assertNotIn("inverse_started", self.entries()[1])
        for force in (False, True):
            self.refused("its item is in another state", force=force)
        self.fake.put(ONE, b"new")
        self.undo()
        self.assert_initial()

    def test_inverse_started_is_on_disk_before_every_inverse(self):
        self.apply(self.other(), *self.chain())
        seen = []

        def runner(argv):
            target = next(
                json.loads(path.read_text("utf-8"))
                for path in (self.state / "ops").glob("*/journal.json")
                if json.loads(path.read_text("utf-8"))["kind"] == "apply"
            )
            seen.append([e["seq"] for e in target["entries"] if e.get("inverse_started")])
            return self.fake(argv)

        undo.undo(self.env, run_cli=runner, observer=self.fake.observer)
        self.assertEqual(seen, [[3], [2], [1]])
        self.assert_initial()

    def test_an_inverse_whose_program_is_missing_is_tried_again_without_force(self):
        for how in ("undo", "recover", "force"):
            with self.subTest(how=how):
                self.setUp()
                self.apply(self.other(), *self.chain(), self.edit())
                self.fake.calls.clear()
                self.fake.not_found = [READD]
                for _ in range(2):  # still missing: the same answer again
                    with self.assertRaises(RevertError) as ctx:
                        self.undo(force=how == "force")
                    self.assertIn("the program tool was not found", str(ctx.exception))
                    self.assertFalse(ctx.exception.inspection_required)
                    self.assertFalse(ctx.exception.manual_recovery)
                    entry = self.entries()[1]
                    self.assertNotIn("inverse_started", entry)
                    self.assertFalse(entry.get("reverted"))
                self.assertEqual(self.fake.calls, [UNADD])
                self.fake.not_found = []
                (op_id,) = journal.find_unfinished(self.state)
                self.undo(recover_id=op_id if how == "recover" else None)
                self.assertEqual(self.fake.calls, [UNADD, READD, UNOTHER])
                self.assert_initial()

    def test_a_crash_right_before_an_inverse_is_launched_stays_ambiguous(self):
        self.apply(self.other())

        def dies(_argv):
            raise Crash

        with self.assertRaises(Crash):
            undo.undo(self.env, run_cli=dies, observer=self.fake.observer)
        self.assertTrue(self.entries()[0]["inverse_started"])
        self.refused("outcome of the inverse command")
        self.refused("outcome of the inverse command", force=True)
        self.fake.put(TWO, None)
        self.undo(force=True)
        self.assertEqual(self.fake.calls, [OTHER])
        self.assert_initial()

    def test_an_inverse_that_leaves_another_state_is_not_verified(self):
        self.apply(self.other(), self.edit())
        self.fake.calls.clear()
        self.fake.effects[tuple(UNOTHER)] = (TWO, b"left over")
        with self.assertRaises(RevertError) as ctx:
            self.undo()
        self.assertIn("exited with code 0, but its item is in another state", str(ctx.exception))
        self.assertTrue(ctx.exception.inspection_required)
        self.assertTrue(self.entries()[0]["inverse_started"])
        for force in (False, True):  # and it never runs again
            self.refused("outcome of the inverse command", force=force)
        self.fake.put(TWO, None)
        self.refused("outcome of the inverse command")
        self.undo(force=True)
        self.assertEqual(self.fake.calls, [UNOTHER])
        self.assert_initial()

    def test_force_does_not_skip_an_inverse_that_failed(self):
        """Not even when it reached the state from before: its exit code says something is wrong."""
        self.apply(self.other(), self.edit())
        with self.assertRaises(RevertError) as ctx:
            undo.undo(
                self.env,
                run_cli=lambda argv: self.fake(argv) or 1,
                observer=self.fake.observer,
                force=True,
            )
        self.assertIn("exited with code 1", str(ctx.exception))
        self.assertNotIn("revert_skipped", self.entries()[0])
        self.undo(force=True)
        self.assert_initial()

    def test_an_item_put_back_by_hand_does_not_excuse_a_changed_file(self):
        self.apply(self.other(), self.edit())
        self.fake.put(TWO, None)
        self.file.write_bytes(b"somebody")
        error = self.refused("these paths changed since it ran", force=True)
        self.assertEqual((error.drifted, error.resume), ([self.file], undo_command(self.env, "--force")))
        self.assertEqual(len(journal.list_operations(self.state)), 1, "no undo was opened")
        self.file.write_bytes(b"changed")
        self.undo(force=True)
        self.assert_initial()

    def test_ownership_is_reversed_exactly_once(self):
        self.apply(*self.chain(), self.other())
        self.assertEqual(len(journal.owned_items(self.state)), 2)
        with mock.patch.object(journal, "revert_tables", wraps=journal.revert_tables) as spy:
            self.undo()
        self.assertEqual(spy.call_count, 1)
        self.assert_initial()


class ManualRecoveryTests(StepCase):
    def setUp(self) -> None:
        super().setUp()
        self.fake.fail_on.append(ADD)
        with self.assertRaises(ApplyError):
            self.apply(self.other(), *self.chain(), self.edit())
        self.fake.calls.clear()

    def test_the_before_state_and_the_storage_are_verified(self):
        self.refused("outcome of the forward command")
        self.fake.put(ONE, b"new")  # the failed command did write
        self.refused("in another state", force=True)
        self.fake.put(ONE, None)
        moved = replace(self.fake.observer, storage=lambda _ref: self.home / "moved.json")
        self.refused("another place", force=True, observer=moved)
        self.refused("cannot be read", force=True, observer=None)
        self.refused("outcome of the forward command")  # still only with `--force`
        self.undo(force=True)
        self.assertEqual(self.fake.calls, [READD, UNOTHER], "the failed step has no inverse")
        self.assert_initial()

    def test_the_check_of_all_steps_refuses_before_the_first_one_is_touched(self):
        """`check_cli` alone, without the second look that comes right before each inverse."""
        op = journal.load(self.state, journal.find_unfinished(self.state)[0])
        self.fake.put(ONE, b"new")
        with self.assertRaisesRegex(RevertError, "in another state"):
            revert_module.check_cli(self.env, op, self.fake.observer, force=True)
        self.fake.put(ONE, None)
        self.assertEqual(revert_module.check_cli(self.env, op, self.fake.observer, force=True), {3})
        op.entries[2]["effect"] = "none"
        self.assertIsNone(revert_module._ambiguous_cli(op.entries[2]))
        self.assertEqual(revert_module.check_cli(self.env, op, self.fake.observer), set())

    def test_the_earlier_verified_steps_are_checked_first(self):
        self.fake.put(TWO, b"somebody")
        self.refused("CLI entry 1 (add two) cannot be undone", force=True)
        self.fake.put(TWO, b"new")
        self.undo(force=True)
        self.assert_initial()

    def test_an_item_put_back_too_far_is_not_the_before_state(self):
        """The state before the failed add is "absent", not the state before the whole operation."""
        self.fake.put(ONE, b"old")
        self.refused("in another state", force=True)

    def test_a_verified_step_that_the_user_reversed_is_acknowledged_with_force_only(self):
        self.fake.put(TWO, None)
        self.refused("outcome of the forward command")
        self.undo(force=True)
        self.assertEqual(self.fake.calls, [READD], "no inverse for what was put back by hand")
        self.assert_initial()


class Crash(BaseException):
    """The process dies: nothing may catch it and clean up."""


class Mortal:
    """Makes the process die at one of its durable steps: before or after a write of a journal or
    of the ledger, and before or after a tool command took effect."""

    def __init__(self, tool: FakeTool, at: int) -> None:
        self.tool, self.left, self.dead = tool, at, False
        self.write = journal._write_json

    def step(self, effect):
        for before in (True, False):
            if not before:
                result = effect()
            self.left -= 1
            if self.dead or self.left < 0:
                self.dead = True
                raise Crash
        return result

    def __call__(self, argv):
        return self.step(lambda: self.tool(argv))

    @contextlib.contextmanager
    def running(self):
        """Yields; `dead` tells afterwards whether the process died or finished the work."""
        with mock.patch.object(
            journal, "_write_json", lambda path, doc: self.step(lambda: self.write(path, doc))
        ):
            with contextlib.suppress(Crash):
                yield


class InterruptionTests(StepCase):
    """Whatever the moment of the crash, `undo` brings the first state back. A command that was
    interrupted is never reversed by a command: the user puts the item back and says so."""

    MEMBERS = {clistep.fingerprint(m): m for m in (None, b"old", b"new")}

    def run_apply(self, runner) -> None:
        ops = [*self.chain(), self.other(), self.edit()]
        apply_plan(
            self.env, Plan(ops), label="t", run_cli=runner, observer=self.fake.observer
        )

    def run_undo(self, runner, **options):
        return undo.undo(self.env, run_cli=runner, observer=self.fake.observer, **options)

    def uncertain(self) -> dict:
        """The one step whose outcome nobody knows."""
        (entry,) = [
            e
            for op in journal.list_operations(self.state) or []
            for e in self.entries(op["id"])
            if e["type"] == "run_cli"
            and not e.get("reverted")
            and e.get("effect") != "none"
            and (e.get("inverse_started") or e["status"] != "done")
        ]
        return entry

    def put_right(self, runner) -> None:
        """What a person does after a crash: undo, and put an uncertain item back when asked."""
        force = False
        while True:
            calls = len(self.fake.calls)
            try:
                done = self.run_undo(runner, force=force)
            except RevertError as exc:
                self.assertTrue(exc.inspection_required, str(exc))
                self.assertFalse(force, "the item is back, so this must finish")
                self.assertEqual(len(self.fake.calls), calls, "an inverse ran on a guess")
                entry = self.uncertain()
                ref = ItemRef("example", Kind.MCP, entry["subject"]["key"])
                self.fake.put(ref, self.MEMBERS[entry["before_fingerprint"]])
                force = True
                continue
            force = False
            if done is None:
                return

    def crash_everywhere(self, prepare, act) -> int:
        """Run `act` again and again, and let it die one step later each time."""
        for at in range(500):
            with self.subTest(at=at):
                self.setUp()
                prepare()
                mortal = Mortal(self.fake, at)
                with mortal.running():
                    act(mortal)
                if not mortal.dead:
                    self.assertGreater(at, 10, "too few steps: the crash did not happen")
                    return at
                self.put_right(self.fake)
                self.assert_initial()
                inverses = [c for c in self.fake.calls if c in (UNADD, READD, UNOTHER)]
                self.assertEqual(len(inverses), len({*map(tuple, inverses)}), "an inverse ran twice")
        raise AssertionError("the action never finished")

    def test_an_apply_that_dies_at_any_step(self):
        self.crash_everywhere(lambda: None, self.run_apply)

    def test_an_undo_that_dies_at_any_step(self):
        self.crash_everywhere(lambda: self.run_apply(self.fake), self.run_undo)

    def test_a_recovery_that_dies_at_any_step(self):
        def prepare() -> None:
            self.fake.fail_on.append(OTHER)
            with self.assertRaises(ApplyError):
                self.run_apply(self.fake)
            self.fake.fail_on.clear()
            self.fake.put(TWO, None)

        self.crash_everywhere(prepare, lambda runner: self.run_undo(runner, force=True))

    def test_an_interrupted_forward_command_is_not_reversed_by_a_snapshot(self):
        """The crash comes right after the add took effect; the journal still says "planned"."""

        def dies(argv):
            self.fake(argv)
            if argv == ADD:
                raise Crash

        with (
            mock.patch("one_setup_all_agents.engine.apply._fail_run", side_effect=Crash),
            mock.patch("one_setup_all_agents.engine.apply._Run._fail_entry"),
            self.assertRaises(Crash),
        ):
            self.run_apply(dies)
        self.assertEqual(self.uncertain()["status"], "planned")
        for force in (False, True):
            self.refused("outcome of the forward command", force=force)
        self.put_right(self.fake)
        self.assert_initial()


if __name__ == "__main__":
    unittest.main()
