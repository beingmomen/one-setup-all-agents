"""Format 2 of the ledger and the journals (docs/decisions/0027, part 16b): when the upgrade
happens, what still reads format 1, and what an operation of version 0.1.2 can still do."""

import contextlib
import json
import unittest
from unittest import mock

import _bootstrap  # noqa: F401  (adds src/ to sys.path)
from adapter_contract import snapshot
from engine_support import EngineCase
from format1_support import Format1, versions
from one_setup_all_agents.engine import journal, undo
from one_setup_all_agents.engine.apply import apply_plan, recover_operation
from one_setup_all_agents.engine.errors import (
    JournalError,
    NewerFormatError,
    OpenOperationError,
    PlanError,
    RevertError,
    recovery_command,
)
from one_setup_all_agents.model import EditFile, ItemRef, Kind, Plan
from status_support import StatusCase

DEMO = ItemRef("example", Kind.MCP, "demo")
OWNED = {"example": {"mcp": ["demo"]}}
DELTA = {"added": [["example", "mcp", "demo"]], "removed": []}
DO, UNDO = ["tool", "do"], ["tool", "undo"]


class Format1Case(EngineCase):
    def setUp(self) -> None:
        super().setUp()
        self.file = self.write(self.home / "a.txt", b"before\r\n")

    def old_run(self, op_id="20261106T101500Z-00aa", code=0) -> Format1:
        """0.1.2 edited a file and ran one tool command."""
        old = Format1(self.env, op_id)
        old.edit(self.file, b"after 0.1.2")
        old.cli(DO, UNDO, "add demo", claims=(DEMO,), code=code)
        return old

    def done(self) -> str:
        return self.old_run().write(owned=OWNED, owned_delta=DELTA)

    def new_edit(self, name="b.txt", expect=None) -> Plan:
        return Plan([EditFile(self.home / name, lambda _old: b"b", expect, f"write {name}")])

    def stored(self) -> dict:
        return snapshot(self.state)


class UpgradeTests(Format1Case):
    def test_the_first_write_upgrades_the_ledger_and_keeps_what_it_says(self):
        op_id = self.done()
        old_journal = journal.journal_path(self.state, op_id).read_bytes()
        apply_plan(self.env, self.new_edit(), label="sync")
        self.assertEqual(versions(self.state), (2, [1, 2]))
        self.assertEqual(journal.owned(self.state), OWNED)
        self.assertIn(op_id, [op["id"] for op in journal.list_operations(self.state)])
        self.assertEqual(journal.journal_path(self.state, op_id).read_bytes(), old_journal)

    def test_an_undo_counts_as_a_first_write(self):
        self.done()
        undo.undo(self.env, run_cli=self.tool())
        self.assertEqual(versions(self.state), (2, [1, 2]))

    def test_a_refused_run_does_not_upgrade(self):
        self.done()
        before = self.stored()
        with self.assertRaises(PlanError):
            apply_plan(self.env, self.new_edit("a.txt", "0" * 64), label="sync")
        after = self.stored()
        self.assertEqual({k: v for k, v in after.items() if k != "lock"}, before)

    def test_nothing_is_written_while_a_format_1_operation_is_unfinished(self):
        op_id = self.old_run(code=1).write("failed")
        before = self.stored()
        with self.assertRaises(OpenOperationError) as ctx:
            apply_plan(self.env, self.new_edit(), label="sync")
        hint = ctx.exception.recovery_hint(self.env)
        self.assertIn(recovery_command(self.env, op_id), hint)
        after = self.stored()
        self.assertEqual({k: v for k, v in after.items() if k != "lock"}, before)

    def test_the_process_dies_between_the_upgrade_and_the_new_journal(self):
        self.done()
        write = journal._write_json

        def dies(path, doc):
            if path.name == "journal.json":
                raise KeyboardInterrupt
            write(path, doc)

        with mock.patch.object(journal, "_write_json", dies), self.assertRaises(KeyboardInterrupt):
            apply_plan(self.env, self.new_edit(), label="sync")
        self.assertEqual(versions(self.state), (2, [1]))
        self.assertEqual(journal.find_unfinished(self.state), [])
        self.assertEqual(journal.owned(self.state), OWNED)
        apply_plan(self.env, self.new_edit(), label="sync")
        self.assertEqual(versions(self.state), (2, [1, 2]))

    def test_a_new_state_directory_starts_with_format_2(self):
        apply_plan(self.env, self.new_edit(), label="sync")
        self.assertEqual(versions(self.state), (2, [2]))


class RecoveryTests(Format1Case):
    def test_a_targeted_recovery_finishes_a_format_1_operation_without_an_upgrade(self):
        op_id = self.old_run(code=1).write("failed")
        tool = self.tool()
        with self.assertRaisesRegex(RevertError, "outcome of the forward command"):
            undo.undo(self.env, run_cli=tool, recover_id=op_id)
        self.assertEqual(self.file.read_bytes(), b"after 0.1.2")
        undo.undo(self.env, run_cli=tool, recover_id=op_id, force=True)
        self.assertEqual(tool.calls, [])
        self.assertEqual(self.file.read_bytes(), b"before\r\n")
        self.assertEqual(journal.find_unfinished(self.state), [])
        self.assertEqual(versions(self.state), (1, [1]))
        apply_plan(self.env, self.new_edit(), label="sync")
        self.assertEqual(versions(self.state), (2, [1, 2]))

    def test_a_format_1_operation_that_the_ledger_never_knew_is_finished_in_format_1(self):
        op_id = self.old_run(code=None).write("open", in_ledger=False)
        recover_operation(self.env, run_cli=self.tool(), force=True)
        self.assertEqual(journal.load(self.state, op_id).status, journal.FAILED)
        self.assertEqual(versions(self.state), (1, [1]))

    def test_a_missing_ledger_is_not_upgraded_by_a_format_1_recovery(self):
        op_id = self.old_run(code=None).write("open")
        journal.ledger_path(self.state).unlink()
        recover_operation(self.env, run_cli=self.tool(), force=True)
        self.assertEqual(journal.load(self.state, op_id).status, journal.FAILED)
        self.assertEqual(versions(self.state), (1, [1]))

    def test_the_empty_journal_of_an_old_version_that_lost_the_race_runs_nothing(self):
        """0.1.2 waited for the lock while this version upgraded. It opens its journal, then the
        ledger refuses it, so an open journal without entries stays behind."""
        apply_plan(self.env, self.new_edit(), label="sync")
        ledger = journal.ledger_path(self.state).read_bytes()
        stub = Format1(self.env).write("open", in_ledger=False)
        journal.ledger_path(self.state).write_bytes(ledger)
        self.assertEqual(journal.find_unfinished(self.state), [stub])
        with self.assertRaises(OpenOperationError):
            apply_plan(self.env, self.new_edit("c.txt"), label="sync")
        home, tool = self.listing(self.home), self.tool()
        undo.undo(self.env, run_cli=tool, recover_id=stub)
        self.assertEqual((self.listing(self.home), tool.calls), (home, []))
        self.assertEqual(journal.find_unfinished(self.state), [])
        self.assertEqual(versions(self.state), (2, [1, 2]))
        self.assertEqual(len(journal.list_undoable(self.state)), 1, "the real run is still there")


class Format1UndoTests(Format1Case):
    def test_it_undoes_as_before_with_one_warning(self):
        old = self.old_run()
        old.cli(["tool", "do", "more"], ["tool", "undo", "more"], "add more")
        op_id = old.write(owned=OWNED, owned_delta=DELTA)
        tool, warnings = self.tool(), []
        with mock.patch.object(journal, "revert_owned", wraps=journal.revert_owned) as reverted:
            undo.undo(self.env, run_cli=tool, warn=warnings.append)  # no observer is needed
        self.assertEqual(tool.calls, [["tool", "undo", "more"], UNDO])
        self.assertEqual(self.file.read_bytes(), b"before\r\n")
        self.assertEqual((journal.owned(self.state), reverted.call_count), ({}, 1))
        self.assertEqual(journal.load(self.state, op_id).status, journal.UNDONE)
        (warning,) = warnings
        self.assertIn(op_id, warning)
        self.assertIn("older version", warning)

    def test_there_is_no_warning_without_a_tool_command(self):
        old = Format1(self.env)
        old.edit(self.file, b"after 0.1.2")
        old.write()
        warnings = []
        undo.undo(self.env, run_cli=self.tool(), warn=warnings.append)
        self.assertEqual((warnings, self.file.read_bytes()), ([], b"before\r\n"))

    def test_the_start_of_its_inverse_is_on_disk_first(self):
        op_id = self.done()
        seen = []

        def runner(_argv):
            path = journal.journal_path(self.state, op_id)
            seen.append(json.loads(path.read_text("utf-8"))["entries"][1].get("inverse_started"))
            raise KeyboardInterrupt

        with contextlib.suppress(KeyboardInterrupt):
            undo.undo(self.env, run_cli=runner)
        self.assertEqual(seen, [True])
        tool = self.tool()
        with self.assertRaisesRegex(RevertError, "outcome of the inverse command"):
            undo.undo(self.env, run_cli=tool)
        undo.undo(self.env, run_cli=tool, force=True)
        self.assertEqual(tool.calls, [], "an interrupted inverse is never sent again")
        self.assertEqual((self.file.read_bytes(), journal.owned(self.state)), (b"before\r\n", {}))


    def test_an_inverse_whose_program_is_missing_is_tried_again_without_force(self):
        for recover in (False, True):
            with self.subTest(recover=recover):
                self.setUp()
                op_id = self.done()
                tool = self.tool()
                tool.not_found = [UNDO]
                with self.assertRaisesRegex(RevertError, "the program tool was not found") as ctx:
                    undo.undo(self.env, run_cli=tool)
                self.assertFalse(ctx.exception.inspection_required)
                self.assertNotIn("inverse_started", journal.load(self.state, op_id).entries[1])
                self.assertEqual(self.file.read_bytes(), b"after 0.1.2")
                tool.not_found = []
                (unfinished,) = journal.find_unfinished(self.state)
                undo.undo(self.env, run_cli=tool, recover_id=unfinished if recover else None)
                self.assertEqual(tool.calls, [UNDO])
                self.assertEqual(self.file.read_bytes(), b"before\r\n")
                self.assertEqual(journal.owned(self.state), {})

    def test_force_still_skips_an_inverse_whose_program_is_gone_for_good(self):
        """0018: the way out when the tool was uninstalled. Nothing checks a step of format 1."""
        self.done()
        tool = self.tool()
        tool.not_found = [UNDO]
        result = undo.undo(self.env, run_cli=tool, force=True)
        self.assertEqual([e["description"] for e in result.skipped_cli], ["add demo"])
        self.assertEqual(self.file.read_bytes(), b"before\r\n")

    def test_a_real_exit_code_127_of_its_inverse_stays_ambiguous(self):
        self.done()
        with self.assertRaisesRegex(RevertError, "exited with code 127"):
            undo.undo(self.env, run_cli=lambda _argv: 127)
        with self.assertRaisesRegex(RevertError, "outcome of the inverse command"):
            undo.undo(self.env, run_cli=self.tool())


class UnknownVersionTests(Format1Case):
    def test_only_a_newer_format_names_the_newer_version(self):
        path = self.state / "ledger.json"
        for version in (3, 99, 0, -1, True, "2", None, 2.0):
            with self.subTest(version=version):
                self.done()
                document = json.loads(path.read_text("utf-8")) | {"version": version}
                path.write_text(json.dumps(document), "utf-8")
                with self.assertRaises(JournalError) as ctx:
                    journal.read_ledger(self.state)
                newer = type(version) is int and version > 2
                self.assertEqual(isinstance(ctx.exception, NewerFormatError), newer)
                self.assertEqual("reinitialise" in ctx.exception.advice(), not newer)


class CommandTests(StatusCase):
    """The commands on a state directory that 0.1.2 left behind."""

    def setUp(self) -> None:
        super().setUp()
        self.source()
        self.sync()
        self.source(text="# Changed\n")
        for path in self.env.state_dir.rglob("*.json"):
            document = json.loads(path.read_text("utf-8")) | {"version": 1}
            path.write_text(json.dumps(document, indent=2) + "\n", "utf-8")

    def test_reading_and_previewing_never_upgrade(self):
        before = snapshot(self.env.state_dir)
        runs = (["status"], ["status", "--json"], ["sync", "--dry-run"], ["undo", "--list"], ["sync"])
        for argv in runs:  # the last one is a `sync` that nobody confirms
            with self.subTest(argv=argv):
                self.run_command(*argv)
                self.assertEqual(snapshot(self.env.state_dir), before)

    def test_a_confirmed_sync_upgrades(self):
        self.sync()
        self.assertEqual(versions(self.env.state_dir), (2, [1, 2]))

    def test_a_newer_state_directory_is_refused_in_plain_words(self):
        for name in ("ledger.json", "journal.json"):
            with self.subTest(name=name):
                (path,) = self.env.state_dir.rglob(name)
                good = path.read_bytes()
                path.write_text(json.dumps(json.loads(good) | {"version": 3}), "utf-8")
                before = snapshot(self.env.home), snapshot(self.env.state_dir)
                for argv in (["status"], ["sync", "--yes"], ["undo"], ["undo", "--force"]):
                    code, _out, err = self.run_command(*argv)
                    self.assertEqual(code, 1, argv)
                    self.assertIn("written by a newer version of all-agents", err, argv)
                    self.assertNotIn("reinitialise", err)
                    self.assertNotIn("Traceback", err)
                self.assertEqual(snapshot(self.env.home), before[0])
                state = {k: v for k, v in snapshot(self.env.state_dir).items() if k != "lock"}
                self.assertEqual(state, {k: v for k, v in before[1].items() if k != "lock"})
                path.write_bytes(good)


if __name__ == "__main__":
    unittest.main()
