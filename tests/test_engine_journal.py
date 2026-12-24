"""engine/journal.py: the state layout, operation ids, statuses, entries and the ledger (ADR 0005)."""

import json
import re
import unittest
from datetime import datetime, timezone
from unittest import mock

import _bootstrap  # noqa: F401  (adds src/ to sys.path)
from engine_support import POSIX, EngineCase
from one_setup_all_agents.engine import journal
from one_setup_all_agents.engine.errors import JournalError

ID_FORMAT = re.compile(r"^\d{8}T\d{6}Z-[0-9a-f]{4}$")
CLOCK = datetime(2026, 11, 6, 10, 15, 0, tzinfo=timezone.utc)


class JournalTests(EngineCase):
    def test_begin_creates_the_layout_of_adr_0005(self):
        op = journal.begin(self.state, "first", now=CLOCK)
        self.assertRegex(op.id, ID_FORMAT)
        self.assertTrue(op.id.startswith("20261106T101500Z-"))
        self.assertTrue((self.state / "ledger.json").is_file())
        self.assertTrue((self.state / "ops" / op.id / "journal.json").is_file())
        doc = json.loads((self.state / "ops" / op.id / "journal.json").read_text("utf-8"))
        self.assertEqual(doc["format"], "one-setup-all-agents/journal")
        self.assertEqual(doc["version"], 2)
        self.assertEqual((doc["id"], doc["label"], doc["status"]), (op.id, "first", "open"))
        self.assertEqual(doc["entries"], [])
        self.assertEqual(doc["created"], "2026-11-06T10:15:00Z")

    def test_ledger_format_and_the_operation_index(self):
        op = journal.begin(self.state, "first", now=CLOCK)
        ledger = json.loads((self.state / "ledger.json").read_text("utf-8"))
        self.assertEqual(ledger["format"], "one-setup-all-agents/ledger")
        self.assertEqual(ledger["version"], 2)
        self.assertEqual(ledger["owned"], {})
        self.assertEqual(
            ledger["operations"],
            [
                {
                    "id": op.id,
                    "label": "first",
                    "created": "2026-11-06T10:15:00Z",
                    "status": "open",
                    "kind": "apply",
                    "undoes": None,
                }
            ],
        )

    def test_ids_are_unique_even_with_a_frozen_clock(self):
        ids = {journal.begin(self.state, "x", now=CLOCK).id for _ in range(40)}
        self.assertEqual(len(ids), 40)

    def test_ids_sort_by_time_and_the_listing_is_newest_first(self):
        later = datetime(2026, 11, 7, 8, 0, 0, tzinfo=timezone.utc)
        a = journal.begin(self.state, "a", now=CLOCK)
        b = journal.begin(self.state, "b", now=later)
        self.assertLess(a.id, b.id)
        self.assertEqual([o["id"] for o in journal.list_operations(self.state)], [b.id, a.id])

    def test_status_changes_reach_the_journal_and_the_index(self):
        op = journal.begin(self.state, "x")
        for status in ("done", "undone"):
            op.set_status(status)
            self.assertEqual(journal.load(self.state, op.id).status, status)
            self.assertEqual(journal.list_operations(self.state)[0]["status"], status)
        with self.assertRaises(JournalError):
            op.set_status("exploded")

    def test_an_entry_is_on_disk_before_append_returns(self):
        op = journal.begin(self.state, "x")
        entry = {
            "seq": 1,
            "type": "edit_file",
            "status": "planned",
            "before": {"state": "absent"},
            "after": {"state": "file", "sha256": "abc", "mode": None},
        }
        op.append(entry)
        on_disk = journal.load(self.state, op.id).entries
        self.assertEqual(on_disk, [entry])
        entry["status"] = "done"
        op.save()
        self.assertEqual(journal.load(self.state, op.id).entries[0]["status"], "done")

    def test_every_write_goes_through_the_atomic_write(self):
        with mock.patch.object(journal, "atomic_write", wraps=journal.atomic_write) as writer:
            op = journal.begin(self.state, "x")
            op.set_status("done")
        written = {call.args[0].name for call in writer.call_args_list}
        self.assertEqual(written, {"journal.json", "ledger.json"})
        self.assertEqual([p.name for p in self.state.rglob("*.tmp")], [])

    def test_files_are_private_on_posix(self):
        if not POSIX:
            self.skipTest("permission bits are a POSIX concept")
        op = journal.begin(self.state, "x")
        op.set_status("done")
        for directory in (self.state, self.state / "ops", self.state / "ops" / op.id):
            self.assertEqual(self.mode(directory), 0o700, directory.name)
        for name in (self.state / "ledger.json", self.state / "ops" / op.id / "journal.json"):
            self.assertEqual(self.mode(name), 0o600, name.name)

    def test_a_file_in_another_format_is_refused(self):
        journal.begin(self.state, "x")
        (self.state / "ledger.json").write_text('{"format": "something-else"}', "utf-8")
        with self.assertRaises(JournalError):
            journal.read_ledger(self.state)
        (self.state / "ledger.json").write_text("not json", "utf-8")
        with self.assertRaises(JournalError):
            journal.owned(self.state)

    def test_no_ledger_means_nothing_owned(self):
        self.assertEqual(journal.owned(self.state), {})
        self.assertEqual(journal.owned_for(self.state, "example", "mcp"), frozenset())
        self.assertFalse(self.state.exists(), "reading must not create the state directory")

    def test_op_with_init_label_and_pinned_false_is_not_pinned(self):
        op = journal.begin(self.state, "initial sync of docs", pinned=False, now=CLOCK)
        self.assertFalse(op.pinned)
        ledger = journal.read_ledger(self.state)
        op_entry = ledger["operations"][0]
        self.assertFalse(bool(op_entry.get("pinned", False)))

    def test_prune_ignores_bad_op_ids_in_ledger_without_resolving_outside_ops(self):
        # Create decoy directory outside ops/
        decoy_dir = self.state / "decoy"
        decoy_dir.mkdir(parents=True, exist_ok=True)
        decoy_file = decoy_dir / "secret.txt"
        decoy_file.write_text("survives", encoding="utf-8")

        # Plant valid operations
        op1 = journal.begin(self.state, "op1")
        op1.set_status(journal.DONE)
        op2 = journal.begin(self.state, "op2")
        op2.set_status(journal.DONE)

        # Plant bad operation IDs in ledger
        def inject_bad_ops(led: dict) -> None:
            led["operations"].insert(0, {"id": "../decoy", "status": "done", "label": "bad1"})
            led["operations"].insert(0, {"id": "..", "status": "undone", "label": "bad2"})
            led["operations"].insert(0, {"id": "", "status": "done", "label": "bad3"})
            led["operations"].insert(
                0, {"id": "invalid-regex", "status": "failed", "label": "bad4"}
            )

        journal.update_ledger(self.state, inject_bad_ops)

        # Prune with keep=1
        res = journal.prune(self.state, keep=1)
        self.assertTrue(decoy_dir.is_dir())
        self.assertTrue(decoy_file.is_file())
        self.assertEqual(decoy_file.read_text(encoding="utf-8"), "survives")
        self.assertNotIn("../decoy", res.pruned)
        self.assertNotIn("..", res.pruned)
        self.assertNotIn("", res.pruned)
        self.assertNotIn("invalid-regex", res.pruned)


class OwnedTests(EngineCase):
    def test_set_and_read_owned_per_tool_and_kind(self):
        journal.set_owned(self.state, "example", "mcp", ["b", "a"])
        journal.set_owned(self.state, "example", "skills", ["s"])
        journal.set_owned(self.state, "other", "mcp", ["z"])
        self.assertEqual(journal.owned_for(self.state, "example", "mcp"), {"a", "b"})
        self.assertEqual(journal.owned_for(self.state, "other", "mcp"), {"z"})
        self.assertEqual(journal.owned_for(self.state, "other", "skills"), frozenset())
        self.assertEqual(
            journal.owned(self.state),
            {"example": {"mcp": ["a", "b"], "skills": ["s"]}, "other": {"mcp": ["z"]}},
        )
        journal.set_owned(self.state, "example", "mcp", [])
        self.assertEqual(journal.owned_for(self.state, "example", "mcp"), frozenset())
        self.assertEqual(journal.owned_for(self.state, "example", "skills"), {"s"})

    def test_reverting_a_delta_is_exact_and_safe_to_repeat(self):
        journal.set_owned(self.state, "example", "mcp", ["kept", "added"])
        delta = {
            "added": [["example", "mcp", "added"]],
            "removed": [["example", "mcp", "gone"]],
        }
        journal.revert_owned(self.state, delta)
        journal.revert_owned(self.state, delta)
        self.assertEqual(journal.owned_for(self.state, "example", "mcp"), {"kept", "gone"})
        journal.revert_owned(self.state, None)

    def test_unfinished_operations_are_found_by_scanning_the_folders(self):
        done = journal.begin(self.state, "done")
        done.set_status("done")
        crashed = journal.begin(self.state, "crashed")
        half = journal.begin(self.state, "half-reverted")
        half.set_status("failed", pending_revert=True)
        clean = journal.begin(self.state, "failed-and-reverted")
        clean.set_status("failed", pending_revert=False)
        self.assertEqual(set(journal.find_unfinished(self.state)), {crashed.id, half.id})
        self.assertEqual(journal.find_unfinished(self.root / "nowhere"), [])


class JournalKindAndUndoableTests(EngineCase):
    def test_begin_records_kind_and_undoes_in_journal_and_index(self):
        op1 = journal.begin(self.state, "normal-apply", now=CLOCK)
        self.assertEqual(op1.kind, "apply")
        self.assertIsNone(op1.undoes)

        op2 = journal.begin(self.state, "undo-op", kind="undo", undoes=op1.id, now=CLOCK)
        self.assertEqual(op2.kind, "undo")
        self.assertEqual(op2.undoes, op1.id)

        loaded1 = journal.load(self.state, op1.id)
        self.assertEqual(loaded1.kind, "apply")
        self.assertIsNone(loaded1.undoes)

        loaded2 = journal.load(self.state, op2.id)
        self.assertEqual(loaded2.kind, "undo")
        self.assertEqual(loaded2.undoes, op1.id)

        ledger = journal.read_ledger(self.state)
        op_by_id = {o["id"]: o for o in ledger["operations"]}
        self.assertEqual(op_by_id[op1.id]["kind"], "apply")
        self.assertIsNone(op_by_id[op1.id]["undoes"])
        self.assertEqual(op_by_id[op2.id]["kind"], "undo")
        self.assertEqual(op_by_id[op2.id]["undoes"], op1.id)

    def test_list_undoable_returns_done_and_non_undo_newest_first(self):
        self.assertEqual(journal.list_undoable(self.state), [])

        t1 = datetime(2026, 11, 6, 10, 0, 0, tzinfo=timezone.utc)
        t2 = datetime(2026, 11, 6, 11, 0, 0, tzinfo=timezone.utc)
        t3 = datetime(2026, 11, 6, 12, 0, 0, tzinfo=timezone.utc)
        t4 = datetime(2026, 11, 6, 13, 0, 0, tzinfo=timezone.utc)

        op1 = journal.begin(self.state, "op1", now=t1)
        op1.set_status(journal.DONE)

        op2 = journal.begin(self.state, "op2", now=t2)
        op2.set_status(journal.FAILED)

        op3 = journal.begin(self.state, "op3", now=t3)
        op3.set_status(journal.DONE)

        op4 = journal.begin(self.state, "undo-op3", kind="undo", undoes=op3.id, now=t4)
        op4.set_status(journal.DONE)

        undoable = journal.list_undoable(self.state)
        self.assertEqual([o["id"] for o in undoable], [op3.id, op1.id])

    def rows(self) -> dict[str, dict]:
        return {row["id"]: row for row in journal.list_operations(self.state)}

    def strip(self, *op_ids: str) -> None:
        """The rows as the recovery of an older version wrote them."""
        def mutate(ledger: dict) -> None:
            for row in ledger["operations"]:
                if row["id"] in op_ids:
                    for name in row.keys() - {"id", "status"}:
                        del row[name]

        journal.update_ledger(self.state, mutate)

    def test_an_operation_that_was_stopped_before_its_row_gets_a_whole_one(self):
        done = journal.begin(self.state, "sync", now=CLOCK)
        done.set_status(journal.DONE)
        with mock.patch.object(journal, "update_ledger", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                journal.begin(self.state, "undo it", kind="undo", undoes=done.id)
        (op_id,) = journal.find_unfinished(self.state)
        self.assertNotIn(op_id, self.rows())
        op = journal.load(self.state, op_id)
        op.set_status(journal.DONE)
        self.assertEqual(
            self.rows()[op_id],
            {
                "id": op_id,
                "status": "done",
                "label": "undo it",
                "created": op.data["created"],
                "kind": "undo",
                "undoes": done.id,
            },
        )
        self.assertEqual([row["id"] for row in journal.list_undoable(self.state)], [done.id])

    def test_a_pinned_operation_keeps_its_pin_in_a_new_row(self):
        with mock.patch.object(journal, "update_ledger", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                journal.begin(self.state, "init", pinned=True)
        (op_id,) = journal.find_unfinished(self.state)
        journal.load(self.state, op_id).set_status(journal.DONE)
        self.assertIs(self.rows()[op_id]["pinned"], True)

    def test_a_row_without_its_kind(self):
        """The journal says whether it is an undo. Without a journal nobody offers it."""
        applied = journal.begin(self.state, "sync")
        undone = journal.begin(self.state, "undo", kind="undo", undoes=applied.id)
        lost = journal.begin(self.state, "sync")
        for op in (applied, undone, lost):
            op.set_status(journal.DONE)
        self.strip(applied.id, undone.id, lost.id)
        journal.journal_path(self.state, lost.id).unlink()
        self.assertEqual([row["id"] for row in journal.list_undoable(self.state)], [applied.id])

    def test_prune_does_not_count_an_undo_without_its_kind_as_an_apply(self):
        first = journal.begin(self.state, "sync")
        first.set_status(journal.DONE)
        undone = journal.begin(self.state, "undo", kind="undo", undoes="gone")
        undone.set_status(journal.DONE)
        self.strip(undone.id)
        journal.prune(self.state, keep=1)
        self.assertIn(first.id, self.rows())


if __name__ == "__main__":
    unittest.main()
