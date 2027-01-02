"""What an operation changes in the ledger, and how that is reversed (docs/decisions/0027).

`crashes` runs an action and keeps a copy of the disk from before every write of a journal or the
ledger: each copy is what a killed process leaves behind.
"""

import json
import shutil
import unittest
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from unittest import mock

import _bootstrap  # noqa: F401  (adds src/ to sys.path)
from engine_support import EngineCase, can_make_dir_link
from format1_support import Format1
from one_setup_all_agents.engine import fsops, journal
from one_setup_all_agents.engine.apply import apply_plan, recover_operation
from one_setup_all_agents.engine.baseline import holds, record
from one_setup_all_agents.engine.errors import ApplyError, JournalError, PlanError, RevertError
from one_setup_all_agents.engine.revert import revert_operation
from one_setup_all_agents.engine.undo import undo
from one_setup_all_agents.model import (
    UNKNOWN,
    EditFile,
    ItemRef,
    Kind,
    Link,
    Observation,
    OwnedView,
    Plan,
    RecordBaseline,
    Transfer,
    WantedLink,
)
from status_support import StatusCase

ONE, TWO, NEW = (ItemRef("codex", Kind.MCP, name) for name in ("one", "two", "new"))
LEAVES, STAYS = (ItemRef(tool, Kind.SKILLS, "demo") for tool in ("codex", "opencode"))
BASIS = "fake/1"


def triple(ref: ItemRef) -> tuple[str, str, str]:
    return ref.tool, ref.kind.value, ref.key


def baseline(value: bytes | None) -> dict[str, str]:
    return record(BASIS, value)


class LedgerCase(EngineCase):
    """`one` and `two` are owned, and only `two` has a baseline, which is out of date."""

    def setUp(self) -> None:
        super().setUp()
        self.fake = self.tool()
        self.fake.items = {ONE: b"1", TWO: b"2"}
        self.wanted = {ONE: "1", TWO: "2", NEW: "n"}
        journal.set_owned(self.state, "codex", "mcp", ["one", "two"])
        journal.update_ledger(
            self.state,
            lambda ledger: ledger.update(baseline={"codex": {"mcp": {"two": baseline(b"old")}}}),
        )
        self.before = journal.tables(self.state)
        self.file = self.write(self.home / "file.txt", b"old")

    def tables(self) -> dict:
        return journal.tables(self.state)

    def backfill(self) -> RecordBaseline:
        rows = [(ONE, b"1"), (TWO, b"2")]
        return RecordBaseline(tuple((ref, BASIS, baseline(v)["view"]) for ref, v in rows))

    def edit(self) -> EditFile:
        """A write that makes the new item, as the fake tool then reports it."""

        def transform(_old: bytes | None) -> bytes:
            self.fake.put(NEW, b"n")
            return b"new"

        sha = "cba06b5736faf67e54b07b561eae94395e774c517a7d910a54369e1263ccfbd4"  # of b"old"
        return EditFile(self.file, transform, sha, "write", claims=(NEW,))

    def apply(self, *ops, **kw) -> str | None:
        plan = Plan(list(ops), wanted=self.wanted)
        kw = {"label": "sync", "run_cli": self.fake, "observer": self.fake.observer, **kw}
        return apply_plan(self.env, plan, **kw)

    def undo(self, **kw):
        return undo(self.env, run_cli=self.fake, observer=self.fake.observer, **kw)

    def set_view(self, ref: ItemRef, value: dict | None) -> None:
        def mutate(ledger: dict) -> None:
            table = ledger["baseline"].setdefault("codex", {}).setdefault("mcp", {})
            table.pop(ref.key, None)
            if value:
                table[ref.key] = value

        journal.update_ledger(self.state, mutate)

    # -- crashes -----------------------------------------------------------------------------------

    def crashes(self, action: Callable[[], object]) -> list[Path]:
        copies: list[Path] = []
        real = journal._write_json
        base = self.root / f"copies-{len(list(self.root.iterdir()))}"

        def write(path, doc):
            copy = base / str(len(copies))
            shutil.copytree(self.state, copy / "state", ignore=lambda *_: ["lock"])
            shutil.copytree(self.home, copy / "home", symlinks=True)
            copies.append(copy)
            real(path, doc)

        with mock.patch.object(journal, "_write_json", write):
            action()
        self.assertTrue(copies)
        return copies

    def crash(self, copy: Path) -> None:
        """The disk as the killed process left it."""
        for name, folder in (("state", self.state), ("home", self.home)):
            shutil.rmtree(folder)
            shutil.copytree(copy / name, folder)

    def assert_never_half(self, copies: list[Path], before: dict, after: dict) -> set[str]:
        """Recover every crash. Returns which of the two ledger states the crashes had."""
        seen = set()
        for copy in copies:
            with self.subTest(copy=copy.name):
                self.crash(copy)
                now = self.tables()
                self.assertIn(now, (before, after), "one write changes all tables")
                if not journal.find_unfinished(self.state):
                    continue
                seen.add("before" if now == before else "after")
                again = self.crashes(self.undo)  # the recovery can be killed too
                self.assertEqual(self.tables(), self.before)
                self.assertEqual(self.file.read_bytes(), b"old")
                self.assertEqual(journal.find_unfinished(self.state), [])
                for second in again:
                    self.crash(second)
                    while journal.find_unfinished(self.state):
                        self.undo()
                    if self.tables() != self.before:  # killed before anything was recovered
                        self.assertEqual(self.tables(), after)
                        self.undo()
                    self.assertEqual(self.tables(), self.before)
        return seen


class CrashTests(LedgerCase):
    """An operation that is killed at any moment is recovered to the ledger of before it."""

    def check(self, *ops, **kw) -> None:
        copies = self.crashes(lambda: self.apply(*ops, **kw))
        after = self.tables()
        self.assertNotEqual(after, self.before)
        self.assertEqual(self.assert_never_half(copies, self.before, after), {"before", "after"})

    def check_undo(self, *ops, **kw) -> None:
        self.apply(*ops, **kw)
        after = self.tables()
        copies = self.crashes(self.undo)
        self.assertEqual(self.tables(), self.before)
        self.assertEqual(self.assert_never_half(copies, after, self.before), {"before", "after"})

    def test_a_backfill(self):
        self.check(self.backfill())

    def test_the_undo_of_a_backfill(self):
        self.check_undo(self.backfill())

    def test_a_file_and_the_ledger(self):
        self.check(self.edit(), self.backfill())

    def test_the_undo_of_a_file_and_the_ledger(self):
        self.check_undo(self.edit(), self.backfill())

    def test_an_adoption(self):
        self.fake.put(NEW, b"n")
        self.check(adopt=(NEW,))

    def test_a_disown(self):
        self.fake.put(TWO, None)
        self.check(disown=(TWO,))

    def test_the_undo_of_a_disown(self):
        self.fake.put(TWO, None)
        self.check_undo(disown=(TWO,))


class DeltaTests(LedgerCase):
    def row(self, ref: ItemRef, before: object, after: object) -> dict:
        return {"item": list(triple(ref)), "before": before, "after": after}

    def test_what_the_journal_holds(self):
        op = journal.load(self.state, self.apply(self.edit(), self.backfill()))
        self.assertNotIn("owned_delta", op.data)
        self.assertEqual(
            op.data["tables"],
            {
                "owned": [self.row(NEW, None, True)],
                "baseline": [
                    self.row(NEW, None, baseline(b"n")),
                    self.row(ONE, None, baseline(b"1")),
                    self.row(TWO, baseline(b"old"), baseline(b"2")),
                ],
            },
        )
        self.assertEqual(op.data["affected"], [{"tool": "codex", "kind": "mcp"}])
        self.assertEqual(self.tables()["baseline"][triple(TWO)], baseline(b"2"))

    def test_a_write_that_does_not_leave_both_sides_equal_records_nothing(self):
        self.wanted[NEW] = "something else"
        self.apply(self.edit())
        self.assertIn(triple(NEW), self.tables()["owned"])
        self.assertNotIn(triple(NEW), self.tables()["baseline"])

    def test_the_ledger_changes_in_one_write(self):
        real, ledgers = journal._write_json, []

        def write(path, doc):
            if path == journal.ledger_path(self.state):
                ledgers.append((doc["owned"], doc["baseline"]))
            real(path, json.loads(json.dumps(doc)))

        with mock.patch.object(journal, "_write_json", write):
            self.apply(self.edit(), self.backfill())
        states = []
        for state in ledgers:
            if state not in states:
                states.append(state)
        self.assertEqual(len(states), 2, "before and after, nothing in between")

    def test_an_operation_that_changes_nothing_in_the_ledger(self):
        def transform(_old):
            return b"new"

        op_id = self.apply(EditFile(self.file, transform, self.edit().expect_sha256, "write"))
        self.assertEqual(journal.load(self.state, op_id).data["tables"], {})
        self.undo()
        self.assertEqual((self.tables(), self.file.read_bytes()), (self.before, b"old"))

    def test_a_failure_puts_the_ledger_back(self):
        real = journal.apply_tables

        def fails(*args):
            real(*args)
            raise OSError("after the ledger was written")

        with mock.patch.object(journal, "apply_tables", fails):
            with self.assertRaises(ApplyError) as caught:
                self.apply(self.edit(), self.backfill())
        self.assertTrue(caught.exception.reverted)
        self.assertEqual((self.tables(), self.file.read_bytes()), (self.before, b"old"))

    def test_a_ledger_that_changed_during_the_run_is_not_overwritten(self):
        def transform(_old):
            self.set_view(TWO, baseline(b"other"))
            return b"new"

        edit = EditFile(self.file, transform, self.edit().expect_sha256, "write")
        with self.assertRaises(ApplyError) as caught:
            self.apply(edit, self.backfill())
        self.assertIn("the ledger changed while the operation ran", str(caught.exception))
        self.assertEqual(self.file.read_bytes(), b"new", "the revert stops for an inspection")
        self.assertFalse(caught.exception.reverted)
        self.assertEqual(self.tables()["baseline"], {triple(TWO): baseline(b"other")})


class DriftTests(LedgerCase):
    """A ledger that is neither as before nor as after the operation stops the reversal."""

    def refused(self, **kw) -> RevertError:
        before = self.tables()
        with self.assertRaises(RevertError) as caught:
            self.undo(**kw)
        self.assertEqual(self.tables(), before)
        self.assertEqual(caught.exception.drifted, [journal.ledger_path(self.state)])
        return caught.exception

    def test_an_unrelated_value(self):
        self.apply(self.edit(), self.backfill())
        self.set_view(TWO, baseline(b"other"))
        error = self.refused()
        self.assertIn("its records of codex mcp 'two'", str(error))
        self.assertEqual(self.file.read_bytes(), b"new", "nothing was reverted")
        self.assertEqual(len(journal.list_operations(self.state)), 1, "no undo was opened")
        self.undo(force=True)
        self.assertEqual((self.tables(), self.file.read_bytes()), (self.before, b"old"))

    def test_a_transition_that_was_made_for_one_item_only(self):
        self.apply(self.backfill())
        self.set_view(ONE, None)  # as before the operation, while `two` is as after it
        self.assertIn("'one'", str(self.refused()))

    def test_a_value_that_is_reversed_already(self):
        self.apply(self.backfill())
        self.set_view(ONE, None)
        self.set_view(TWO, baseline(b"old"))
        self.undo()
        self.assertEqual(self.tables(), self.before)

    def test_the_recovery_of_an_undo_without_entries_names_the_undo(self):
        self.apply(self.backfill())
        with mock.patch.object(journal, "revert_tables", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                self.undo()
        (undo_id,) = journal.find_unfinished(self.state)
        self.set_view(TWO, baseline(b"other"))
        error = self.refused()
        self.assertEqual(error.recovery_id, undo_id)
        self.refused(recover_id=undo_id)
        self.undo(recover_id=undo_id, force=True)
        self.assertEqual(self.tables(), self.before)

    def test_an_undo_that_stopped_after_it_put_the_files_back(self):
        """The files alone do not show that the operation is reversed."""
        self.apply(self.edit(), self.backfill())
        with mock.patch.object(journal, "revert_tables", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                self.undo()
        self.assertEqual(self.file.read_bytes(), b"old")
        self.set_view(TWO, baseline(b"other"))
        self.assertIn("'two'", str(self.refused()))
        self.undo(force=True)
        self.assertEqual(self.tables(), self.before)

    def test_what_is_recorded_as_reversed_is_not_reversed_again(self):
        self.apply(self.backfill())
        (op,) = journal.list_operations(self.state)
        for copy in self.crashes(self.undo):
            self.crash(copy)
            if journal.load(self.state, op["id"]).status == journal.UNDONE:
                break
        self.set_view(TWO, baseline(b"other"))
        now = self.tables()
        self.undo()
        self.assertEqual((self.tables(), journal.find_unfinished(self.state)), (now, []))

    def test_a_table_of_a_newer_version_stops_everything(self):
        self.apply(self.backfill())
        op = journal.load(self.state, journal.list_operations(self.state)[0]["id"])
        op.data["tables"]["future_table"] = [self.row_of_a_later_version()]
        op.save()
        before = self.tables()
        with self.assertRaisesRegex(JournalError, "this version does not know"):
            self.undo(force=True)
        self.assertEqual(self.tables(), before)

    @staticmethod
    def row_of_a_later_version() -> dict:
        return {"item": ["codex", "mcp", "one"], "before": None, "after": {}}


class OlderJournalTests(LedgerCase):
    """An `owned_delta` alone is reversed as the ownership change, whatever the format."""

    def older(self, version: int, status: str) -> str:
        op = journal.begin(self.state, "sync")
        op.data["owned_delta"] = {"added": [list(triple(TWO))], "removed": [list(triple(NEW))]}
        op.data["version"] = version
        op.save()
        if status == journal.DONE:
            op.set_status(status)
        return op.id

    def test_undo_and_recovery(self):
        for version in (journal.LEGACY_VERSION, journal.JOURNAL_VERSION):
            for status in (journal.DONE, journal.OPEN):
                with self.subTest(version=version, status=status):
                    self.older(version, status)
                    real = journal.revert_owned
                    with mock.patch.object(journal, "revert_owned", wraps=real) as spy:
                        self.undo()
                    self.assertEqual(spy.call_count, 1)
                    owned = journal.owned_for(self.state, "codex", "mcp")
                    self.assertEqual(owned, {"one", "new"})
                    self.assertEqual(self.tables()["baseline"], {}, "an unowned item has none")
                    journal.set_owned(self.state, "codex", "mcp", ["one", "two"])

    def test_the_tables_win_over_an_owned_delta(self):
        """Ownership is reversed once: by the rows when there are any."""
        op_id = self.apply(self.backfill())
        op = journal.load(self.state, op_id)
        op.data["owned_delta"] = {"added": [list(triple(ONE))], "removed": []}
        op.save()
        self.undo()
        self.assertEqual(self.tables(), self.before)

    def test_an_operation_of_0_1_2(self):
        shutil.rmtree(self.state)
        old = Format1(self.env)
        old.edit(self.file, b"new", claims=(ONE,))
        delta = {"added": [list(triple(ONE))], "removed": []}
        old.write(owned={"codex": {"mcp": ["one"]}}, owned_delta=delta)
        self.undo()
        self.assertEqual(self.file.read_bytes(), b"old")
        self.assertEqual(self.tables(), {"owned": {}, "baseline": {}})


class RecordCheckTests(LedgerCase):
    def test_what_is_recorded_is_read_again_under_the_lock(self):
        for change in (b"other", None):
            self.fake.put(ONE, change)
            with self.assertRaisesRegex(PlanError, "changed since it was planned"):
                self.apply(self.backfill())
        self.fake.put(ONE, b"1")
        with self.assertRaisesRegex(PlanError, "changed since it was planned"):
            self.apply(self.backfill(), observer=None)
        self.assertEqual((self.tables(), journal.list_operations(self.state)), (self.before, []))

    def test_what_is_recorded_is_read_again_at_the_end_of_the_run(self):
        """Another op of the same run took its time. Its work stays, and the item that is not as
        it was gets no new record. The next run looks at it again."""
        edit = self.edit()

        def transform(old: bytes | None) -> bytes:
            self.fake.put(ONE, b"other")
            return edit.transform(old)

        self.set_view(ONE, baseline(b"earlier"))
        self.apply(replace(edit, transform=transform), self.backfill())
        self.assertEqual(self.file.read_bytes(), b"new")
        self.assertEqual(
            self.tables()["baseline"],
            {
                triple(ONE): baseline(b"earlier"),
                triple(TWO): baseline(b"2"),
                triple(NEW): baseline(b"n"),
            },
        )

    def test_an_adopted_item_that_changes_during_the_run(self):
        shown = {ONE: Observation(b"1", OwnedView(BASIS, b"1", None))}
        edit = self.edit()

        def transform(old: bytes | None) -> bytes:
            self.fake.put(ONE, b"other")
            return edit.transform(old)

        plan = Plan([replace(edit, transform=transform)], observed=shown, wanted=self.wanted)
        with self.assertRaisesRegex(ApplyError, "an item of codex changed"):
            apply_plan(self.env, plan, label="init", adopt=(ONE,), observer=self.fake.observer)
        self.assertEqual((self.file.read_bytes(), self.tables()), (b"old", self.before))

    def test_a_baseline_that_changed_after_the_plan(self):
        plan = Plan(
            [self.backfill()],
            wanted=self.wanted,
            owned=frozenset(self.before["owned"]),
            baselines={},
        )
        with self.assertRaisesRegex(PlanError, "the ledger changed for an item of codex"):
            apply_plan(self.env, plan, label="sync", observer=self.fake.observer)

    def test_an_adopted_item_that_changed_after_the_question(self):
        self.fake.put(NEW, b"n")
        shown = {NEW: Observation(b"n", OwnedView(BASIS, b"n", None))}
        self.fake.put(NEW, b"changed")
        plan = Plan([], observed=shown, wanted=self.wanted)
        with self.assertRaisesRegex(PlanError, "an item of codex changed"):
            apply_plan(
                self.env, plan, label="init", adopt=(NEW,), observer=self.fake.observer
            )
        self.assertEqual(self.tables(), self.before)

    def test_an_adopted_server_that_differs_leaves_no_hash(self):
        """It can hold a secret. A text or a link that differs is recorded as the tool has it."""
        text, skill = ItemRef("codex", Kind.INSTRUCTIONS, "instructions"), LEAVES
        for ref in (NEW, text, skill):
            self.fake.put(ref, b"mine")
        self.wanted = {ref: "shared" for ref in (NEW, text, skill)}
        self.apply(adopt=(NEW, text, skill))
        after = self.tables()
        self.assertTrue({triple(ref) for ref in (NEW, text, skill)} <= after["owned"].keys())
        self.assertNotIn(triple(NEW), after["baseline"])
        for ref in (text, skill):
            self.assertEqual(after["baseline"][triple(ref)], baseline(b"mine"))


class OwnedLinkTests(EngineCase):
    """What was compared with the baseline must still be there when the link goes."""

    def setUp(self) -> None:
        super().setUp()
        if not can_make_dir_link(self.root):
            self.skipTest("this machine cannot create a directory link")
        self.fake = self.tool()
        self.target, self.other = self.home / "source" / "demo", self.home / "other" / "demo"
        for folder in (self.target, self.other):
            self.write(folder / "SKILL.md", b"demo\n")
        self.entry = self.home / "skills" / "demo"
        self.entry.parent.mkdir()
        fsops.create_dir_link(self.entry, self.target)
        journal.set_owned(self.state, "codex", "skills", ["demo"])
        self.member: object = b"as planned"
        self.observer = replace(self.fake.observer, member=lambda _ref: self.member)
        self.op = Link(self.entry, None, "remove", releases=(LEAVES,))

    def change(self, member: object) -> None:
        fsops.remove_link(self.entry)
        fsops.create_dir_link(self.entry, self.other)
        self.member = member

    def apply(self, *ops, seen: object = b"as planned") -> None:
        observed = {LEAVES: Observation(seen, OwnedView(BASIS, seen, None))}
        plan = Plan([*ops], observed=observed)
        apply_plan(self.env, plan, label="sync", run_cli=self.fake, observer=self.observer)

    def test_it_changed_before_the_operation_opens(self):
        self.change(b"changed")
        with self.assertRaisesRegex(PlanError, "changed since it was planned"):
            self.apply(self.op)
        self.assertEqual(journal.list_operations(self.state), [])
        self.assertTrue(fsops.same_target(self.entry, self.other))

    def test_nobody_can_read_it(self):
        self.member = UNKNOWN
        with self.assertRaisesRegex(PlanError, "changed since it was planned"):
            self.apply(self.op, seen=UNKNOWN)

    def test_it_changes_during_the_run(self):
        def earlier(_old):
            self.change(b"changed")
            return b"x"

        edit = EditFile(self.home / "file", earlier, None, "an op that runs first")
        with self.assertRaisesRegex(ApplyError, "changed since it was planned"):
            self.apply(edit, self.op)
        self.assertTrue(fsops.same_target(self.entry, self.other))
        self.assertEqual(journal.owned_for(self.state, "codex", "skills"), {"demo"})

    def test_the_records_of_a_link_that_is_replaced(self):
        """Only its owners get one, and none that the write itself did not bring to agreement."""
        def member(_ref: ItemRef) -> bytes:
            return str(fsops.read_link(self.entry)).encode()

        observer = replace(self.observer, member=member, storage=lambda _ref: self.entry.parent)
        shown = member(STAYS)
        old = baseline(shown)
        journal.set_owned(self.state, "opencode", "skills", ["demo"])
        rows = {tool: {"skills": {"demo": old}} for tool in ("codex", "opencode")}
        journal.update_ledger(self.state, lambda ledger: ledger.update(baseline=rows))
        before = journal.tables(self.state)
        op = Link(self.entry, self.other, "replace", claims=(STAYS,), releases=(LEAVES,))
        seen = Observation(shown, OwnedView(BASIS, shown, None))
        plan = Plan([op], observed={LEAVES: seen, STAYS: seen}, wanted={STAYS: "not like that"})
        apply_plan(self.env, plan, label="sync", run_cli=self.fake, observer=observer)
        self.assertNotEqual(member(STAYS), shown)
        self.assertEqual(
            journal.tables(self.state),
            {"owned": {triple(STAYS): True}, "baseline": {triple(STAYS): old}},
        )
        undo(self.env, run_cli=self.fake, observer=observer)  # the journal says the same
        self.assertEqual(journal.tables(self.state), before)
        self.assertEqual(member(STAYS), shown)

    def test_another_owner_that_cannot_be_read_afterwards_keeps_its_record(self):
        def member(ref: ItemRef) -> object:
            gone = ref == STAYS and fsops.same_target(self.entry, self.other)
            return UNKNOWN if gone else b"as planned"

        observer = replace(self.observer, member=member, storage=lambda _ref: self.entry.parent)
        old = baseline(b"as planned")
        journal.set_owned(self.state, "opencode", "skills", ["demo"])
        rows = {tool: {"skills": {"demo": old}} for tool in ("codex", "opencode")}
        journal.update_ledger(self.state, lambda ledger: ledger.update(baseline=rows))
        seen = Observation(b"as planned", OwnedView(BASIS, b"as planned", None))
        op = Link(self.entry, self.other, "replace", claims=(LEAVES,))
        plan = Plan([op], observed={LEAVES: seen}, wanted={LEAVES: "as planned"})
        apply_plan(self.env, plan, label="sync", run_cli=self.fake, observer=observer)
        self.assertEqual(journal.tables(self.state)["baseline"][triple(STAYS)], old)

    def test_nothing_is_proven_when_the_tool_cannot_be_asked(self):
        broken = replace(self.observer, view=mock.Mock(side_effect=OSError))
        self.assertTrue(holds(self.observer, LEAVES, baseline(b"as planned")))
        for observer in (broken, None):
            self.assertFalse(holds(observer, LEAVES, baseline(b"as planned")))

    def test_a_transfer_whose_folder_becomes_another_place_during_the_run(self):
        """The entry there is as wanted too, but it is not the one that was shown."""

        def earlier(_old):
            self.entry.parent.rename(self.home / "moved")
            fsops.create_dir_link(self.entry.parent, self.home / "moved")
            return b"x"

        edit = EditFile(self.home / "file", earlier, None, "an op that runs first")
        want = WantedLink(self.entry, self.target, STAYS)
        op = Transfer(self.entry, self.target, "keep", (STAYS,), (LEAVES,), consumers=(want,))
        with self.assertRaisesRegex(ApplyError, "another place"):
            self.apply(edit, op)
        self.assertEqual(journal.owned_for(self.state, "codex", "skills"), {"demo"})


class TransferCrashTests(EngineCase):
    def test_a_transfer_is_recovered_and_the_entry_is_never_touched(self):
        if not can_make_dir_link(self.root):
            self.skipTest("this machine cannot create a directory link")
        target = self.home / "source" / "demo"
        self.write(target / "SKILL.md", b"demo\n")
        entry = self.home / "skills" / "demo"
        entry.parent.mkdir()
        fsops.create_dir_link(entry, target)
        journal.set_owned(self.state, "codex", "skills", ["demo"])
        before = journal.tables(self.state)
        op = Transfer(
            entry,
            target,
            "keep",
            claims=(STAYS,),
            releases=(LEAVES,),
            consumers=(WantedLink(entry, target, STAYS),),
        )
        listing = self.listing()
        real = journal.apply_tables
        for after_the_write in (False, True):
            with self.subTest(after_the_write=after_the_write):

                def killed(*args, after_the_write=after_the_write):
                    if after_the_write:
                        real(*args)
                    raise KeyboardInterrupt

                with (
                    mock.patch.object(journal, "apply_tables", killed),
                    mock.patch("one_setup_all_agents.engine.apply._fail_run", side_effect=SystemExit),
                    self.assertRaises(SystemExit),
                ):
                    apply_plan(self.env, Plan([op]), label="sync")
                self.assertEqual(journal.tables(self.state) != before, after_the_write)
                self.assertEqual(len(recover_operation(self.env)), 1)
                self.assertEqual((journal.tables(self.state), self.listing()), (before, listing))
        op_id = apply_plan(self.env, Plan([op]), label="sync")
        self.assertEqual(set(journal.tables(self.state)["owned"]), {triple(STAYS)})
        revert_operation(self.env, op_id)
        self.assertEqual((journal.tables(self.state), self.listing()), (before, listing))


class StatusTests(StatusCase):
    """`status` says what an unfinished operation without entries affects."""

    def stopped(self, action: str) -> None:
        self.source(servers={"a": {"command": "a"}})
        self.sync()
        journal.update_ledger(
            self.env.state_dir, lambda ledger: ledger["baseline"].pop("codex")
        )
        if action == "undo":
            self.assertEqual(self.run_command("sync", "--yes")[0], 0)
        name = "apply_tables" if action == "sync" else "revert_tables"
        with (
            mock.patch.object(journal, name, side_effect=SystemExit),
            mock.patch("one_setup_all_agents.engine.apply._fail_run", side_effect=SystemExit),
            self.assertRaises(SystemExit),
        ):
            self.run_command(action, *(["--yes"] if action == "sync" else []))

    def test_a_stopped_backfill_and_a_stopped_undo_of_it(self):
        for action in ("sync", "undo"):
            with self.subTest(action=action):
                self.stopped(action)
                code, data = self.status()
                self.assertEqual(code, 2)
                (unfinished,) = data["unfinished_operations"]
                pairs = [{"tool": "codex", "kind": kind} for kind in ("instructions", "mcp")]
                self.assertEqual((unfinished["affected"], unfinished["unknown_scope"]), (pairs, False))
                code, _out, err = self.run_command("sync", "--yes")
                self.assertEqual(code, 1)
                self.assertIn(f"undo --recover {unfinished['id']}", err)
                self.assertEqual(self.run_command("undo", "--recover", unfinished["id"])[0], 0)
                self.assertEqual(self.status()[0], 0)

    def test_an_operation_that_stops_before_it_knows_its_changes(self):
        self.source(servers={"a": {"command": "a"}})
        self.sync()
        journal.update_ledger(self.env.state_dir, lambda ledger: ledger.pop("baseline"))
        with (
            mock.patch(
                "one_setup_all_agents.engine.apply._Run.finish", side_effect=SystemExit
            ),
            mock.patch("one_setup_all_agents.engine.apply._fail_run", side_effect=SystemExit),
            self.assertRaises(SystemExit),
        ):
            self.run_command("sync", "--yes")
        (unfinished,) = self.status()[1]["unfinished_operations"]
        self.assertFalse(unfinished["unknown_scope"])
        self.assertIn({"tool": "agy", "kind": "mcp"}, unfinished["affected"])

    def test_a_stopped_change_of_the_shared_config(self):
        """`init` writes the shared config: its entries say so with the scope `source`."""
        self.paths("codex").instructions.write_text("# Mine\n", "utf-8")
        self.user_server("codex", "mine")
        with (
            mock.patch(
                "one_setup_all_agents.engine.apply._Run.finish", side_effect=SystemExit
            ),
            mock.patch("one_setup_all_agents.engine.apply._fail_run", side_effect=SystemExit),
            self.assertRaises(SystemExit),
        ):
            self.run_command("init", "--yes")
        code, out, _err = self.run_command("status")
        self.assertEqual(code, 2)
        self.assertIn("source/instructions, source/mcp", out)


if __name__ == "__main__":
    unittest.main()


