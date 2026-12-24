"""Recovery after a tool process changes its configuration but never reports success."""

from __future__ import annotations

import io
import json
import re
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import _bootstrap  # noqa: F401  (adds src/ to sys.path)
from claude_support import FakeClaudeCli, make_fake_binary
from engine_support import EngineCase, FakeRunner
from format1_support import Format1
from one_setup_all_agents._core.jsonc import loads as load_jsonc
from one_setup_all_agents.cli import main
from one_setup_all_agents.config_source import MCP_NAME, SOURCE_CONFIG_NAME
from one_setup_all_agents.context import CommandContext
from one_setup_all_agents.engine import journal
from one_setup_all_agents.engine.errors import BackupError, recovery_command

TESTS = Path(__file__).resolve().parent

_FAKE_CLAUDE = """
import sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from claude_support import FakeClaudeCli

code = FakeClaudeCli(Path(sys.argv[2]))(sys.argv[4:])
if code:
    sys.exit(code)
print('private child output')
sys.exit(int(sys.argv[3]))
"""

_HARD_EXIT = """
import os
import subprocess
import sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from test_cmd_recovery import _FAKE_CLAUDE, TESTS, main, CommandContext
from engine_support import make_env

env = make_env(Path(sys.argv[2]))
env.environ.update(PATH=str(TESTS / 'no-bin'), ALL_AGENTS_CLAUDE_BIN=sys.argv[3])

def run_cli(argv):
    subprocess.run(
        [sys.executable, '-c', _FAKE_CLAUDE, str(TESTS), str(env.home / '.claude.json'), '0',
         *argv],
        check=True, capture_output=True, timeout=10,
    )
    os._exit(75)

sys.exit(main(['sync', '--yes'], context=CommandContext(env=env, run_cli=run_cli)))
"""


class CliRecoveryTests(EngineCase):
    def setUp(self):
        super().setUp()
        self.binary = make_fake_binary(self.root / "bin", "fake-claude.exe")
        self.env.environ.update(PATH=str(self.root / "empty-path"), ALL_AGENTS_CLAUDE_BIN=str(self.binary))
        self.claude_file = self.home / ".claude.json"
        self.claude = FakeClaudeCli(self.claude_file)
        self.initial = {"mcpServers": {"independent": {"command": "other-demo"}}}
        self.claude_file.write_text(json.dumps(self.initial), encoding="utf-8")
        code, _, err = self.call("init", "--yes")
        self.assertEqual(code, 0, err)
        self.init_id = journal.list_undoable(self.state)[0]["id"]

    def call(self, *args, runner=None):
        out, err = io.StringIO(), io.StringIO()
        ctx = CommandContext(env=self.env, run_cli=runner or self.claude, out=out, err=err)
        return main(args, context=ctx), out.getvalue(), err.getvalue()

    def change_source(self, command, name="demo-server"):
        source_file = self.env.config_dir / MCP_NAME
        doc = load_jsonc(source_file.read_text(encoding="utf-8"))
        doc["servers"][name] = {"command": command}
        source_file.write_text(json.dumps(doc), encoding="utf-8")

    def document(self):
        return json.loads(self.claude_file.read_text(encoding="utf-8"))

    def run_child(self, argv, *, code=0):
        return subprocess.run(
            [
                sys.executable,
                "-c",
                _FAKE_CLAUDE,
                str(TESTS),
                str(self.claude_file),
                str(code),
                *argv,
            ],
            capture_output=True,
            check=False,
            timeout=10,
        )

    def check_pending(self, op_id, *, key="demo-server"):
        code, human, _ = self.call("status")
        self.assertEqual(code, 2)
        self.assertIn(f"Unfinished operation {op_id}: needs_inspection (claude/mcp)", human)

        code, out, _ = self.call("status", "--json")
        self.assertEqual(code, 2)
        data = json.loads(out)
        unfinished = data["unfinished_operations"]
        self.assertEqual(unfinished, [{
            "id": op_id,
            "state": "needs_inspection",
            "affected": [{"tool": "claude", "kind": "mcp"}],
            "unknown_scope": False,
        }])
        self.assertNotIn(key, json.dumps(unfinished))
        tool = next(t for t in data["tools"] if t["id"] == "claude")
        self.assertEqual(tool["state"], "needs_inspection")
        self.assertEqual(tool["kinds"]["mcp"]["state"], "needs_inspection")

        code, out, err = self.call("status", "--quiet")
        self.assertEqual((code, out), (0, ""))
        self.assertEqual(len(err.splitlines()), 1)
        self.assertIn(op_id, err)
        self.assertIn(recovery_command(self.env, op_id), err)

        code, out, err = self.call("sync", "--dry-run")
        self.assertEqual((code, out), (1, ""))
        self.assertIn(op_id, err)

        calls_before = len(self.claude.calls)
        code, _, err = self.call("undo")
        self.assertEqual(code, 1)
        self.assertIn(op_id, err)
        self.assertIn("child process has stopped", err)
        self.assertIn(recovery_command(self.env, op_id, force=True), err)
        self.assertEqual(len(self.claude.calls), calls_before)
        suspect = journal.load(self.state, op_id).entries[-1]
        self.assertFalse(suspect.get("reverted"))

    def test_child_nonzero_stays_pending_even_when_sync_would_be_a_noop(self):
        self.change_source("prior-command", name="prior-demo")
        code, _, err = self.call("sync", "--yes")
        self.assertEqual(code, 0, err)
        previous_id = journal.list_undoable(self.state)[0]["id"]

        self.change_source("first-demo")
        code, _, err = self.call(
            "sync", "--yes", runner=lambda argv: self.run_child(argv, code=127).returncode,
        )
        self.assertEqual(code, 1)
        self.assertIn("exited with code 127", err)
        (op_id,) = journal.find_unfinished(self.state)
        before = self.document()
        self.assertIn("demo-server", before["mcpServers"])
        self.check_pending(op_id)

        # The user has replaced the failed add's entry with a same-name entry of their own.
        before["mcpServers"]["demo-server"] = {"command": "independent-demo"}
        self.claude_file.write_text(json.dumps(before), encoding="utf-8")
        calls_before = len(self.claude.calls)
        code, out, err = self.call("undo", "--force")
        self.assertEqual((code, out), (1, ""))
        self.assertIn("its item is in another state", err)
        self.assertEqual(self.document(), before)
        self.assertEqual(journal.find_unfinished(self.state), [op_id])

        # The entry of the user is put aside: the item is as it was before the failed step.
        del before["mcpServers"]["demo-server"]
        self.claude_file.write_text(json.dumps(before), encoding="utf-8")
        code, out, err = self.call("undo", "--force")
        self.assertEqual(code, 0, err)
        self.assertIn(f"acknowledged manual recovery for operation {op_id}, CLI entry", out)
        self.assertIn("2 more can be undone", out)
        self.assertNotIn("Nothing to undo", out)
        self.assertEqual(self.document(), before)
        self.assertEqual(len(self.claude.calls), calls_before)
        suspect = journal.load(self.state, op_id).entries[-1]
        self.assertTrue(suspect["reverted"])
        self.assertIn("no inverse executed", suspect["revert_note"])
        self.assertEqual(
            journal.owned_for(self.state, "claude", "mcp"), {"independent", "prior-demo"},
        )
        self.assertEqual(
            [op["id"] for op in journal.list_undoable(self.state)], [previous_id, self.init_id],
        )
        self.assertEqual(journal.find_unfinished(self.state), [])
        code, out, err = self.call("undo")
        self.assertEqual(code, 0, err)
        self.assertIn(f"undone operation {previous_id}", out)
        del before["mcpServers"]["prior-demo"]
        self.assertEqual(self.document(), before)

    def test_hard_exit_leaves_planned_cli_pending_without_ledger_index(self):
        self.change_source("first-demo")
        crashed = subprocess.run(
            [sys.executable, "-c", _HARD_EXIT, str(TESTS), str(self.root), str(self.binary)],
            capture_output=True, check=False, timeout=20,
        )
        self.assertEqual(crashed.returncode, 75, crashed.stderr)
        (op_id,) = journal.find_unfinished(self.state)
        self.assertEqual(journal.load(self.state, op_id).entries[-1]["status"], journal.ENTRY_PLANNED)
        # Simulate loss of the index entry while retaining the write-ahead journal.
        def forget_operation(ledger):
            ledger["operations"] = [op for op in ledger["operations"] if op["id"] != op_id]

        journal.update_ledger(self.state, forget_operation)
        self.check_pending(op_id)
        self.assertIn("demo-server", self.document()["mcpServers"])

    def test_timeout_during_replace_add_leaves_manual_recovery_then_restores_old_entry(self):
        self.change_source("old-demo")
        code, _, err = self.call("sync", "--yes", runner=lambda argv: self.run_child(argv).returncode)
        self.assertEqual(code, 0, err)
        original = self.document()
        saved_undo_ids = [op["id"] for op in journal.list_undoable(self.state)]
        self.change_source("new-demo")

        def timeout_after_add(argv):
            completed = self.run_child(argv)
            self.assertEqual(completed.returncode, 0)
            if argv[2] == "add-json":
                # Deterministically exercise the timeout path after a real child write.
                raise subprocess.TimeoutExpired(
                    ["private exception argument"], 1, output=completed.stdout,
                )
            return completed.returncode

        code, _, err = self.call("sync", "--yes", runner=timeout_after_add)
        self.assertEqual(code, 1)
        self.assertIn("TimeoutExpired", err)
        (op_id,) = journal.find_unfinished(self.state)
        op = journal.load(self.state, op_id)
        self.assertNotIn("private exception argument", err + json.dumps(op.data))
        self.assertNotIn("private child output", err + json.dumps(op.data))
        self.check_pending(op_id)

        # The manual step puts the config back to its state just after the verified removal.
        current = self.document()
        self.assertEqual(current["mcpServers"].pop("demo-server")["command"], "new-demo")
        self.claude_file.write_text(json.dumps(current), encoding="utf-8")
        self.claude.calls.clear()
        code, out, err = self.call("undo", "--force")
        self.assertEqual(code, 0, err)
        self.assertIn("acknowledged manual recovery", out)
        self.assertEqual([argv[2] for argv in self.claude.calls], ["add-json"])
        self.assertEqual(self.document(), original)
        self.assertEqual([op["id"] for op in journal.list_undoable(self.state)], saved_undo_ids)

    def test_replace_remove_provenance_is_visible_when_disabled_or_source_is_missing(self):
        self.change_source("old-demo")
        code, _, err = self.call("sync", "--yes")
        self.assertEqual(code, 0, err)
        original = self.document()
        self.change_source("new-demo")
        self.assertEqual(
            self.call("sync", "--yes", runner=lambda argv: self.run_child(argv, code=1).returncode)[0],
            1,
        )
        (op_id,) = journal.find_unfinished(self.state)
        entry = journal.load(self.state, op_id).entries[-1]
        self.assertEqual(entry["releases"], [])
        self.assertEqual(entry["claims"], [])
        self.check_pending(op_id)

        source = self.env.config_dir / SOURCE_CONFIG_NAME
        source.write_text('version = 1\n[tools."claude"]\nenabled = false\n', encoding="utf-8")
        code, out, _ = self.call("status", "--json")
        self.assertEqual(code, 2)
        tool = next(t for t in json.loads(out)["tools"] if t["id"] == "claude")
        self.assertEqual(tool["kinds"]["mcp"]["previous_state"], "disabled")

        source.write_text("version = 999\n", encoding="utf-8")
        code, out, _ = self.call("status", "--json")
        self.assertEqual(code, 1)
        self.assertEqual(json.loads(out)["unfinished_operations"][0]["id"], op_id)

        source.unlink()
        code, out, _ = self.call("status", "--json")
        self.assertEqual(code, 1)
        self.assertEqual(json.loads(out)["unfinished_operations"][0]["id"], op_id)
        code, _, err = self.call("sync", "--yes")
        self.assertEqual(code, 1)
        self.assertIn(op_id, err)

        self.claude_file.write_text(json.dumps(original), encoding="utf-8")
        self.claude.calls.clear()
        code, _, err = self.call("undo", "--force")
        self.assertEqual(code, 0, err)
        self.assertEqual(self.claude.calls, [])
        self.assertEqual(self.document(), original)

    def test_status_uses_pending_target_entries_for_interrupted_undo(self):
        self.change_source("first-demo")
        code, _, err = self.call("sync", "--yes")
        self.assertEqual(code, 0, err)
        target_id = journal.list_undoable(self.state)[0]["id"]
        code, _, _ = self.call("undo", runner=FakeRunner(fail_always=True))
        self.assertEqual(code, 1)
        (undo_id,) = journal.find_unfinished(self.state)
        undo_op = journal.load(self.state, undo_id)
        self.assertEqual(undo_op.undoes, target_id)
        self.assertFalse(undo_op.entries)

        code, out, _ = self.call("status", "--json")
        self.assertEqual(code, 2)
        (unfinished,) = json.loads(out)["unfinished_operations"]
        self.assertEqual(unfinished["id"], undo_id)
        self.assertEqual(unfinished["affected"], [{"tool": "claude", "kind": "mcp"}])
        code, out, _ = self.call("status")
        self.assertEqual(code, 2)
        self.assertIn(recovery_command(self.env, undo_id), out)
        self.assertNotIn(recovery_command(self.env, target_id), out)

    def test_acknowledgement_keeps_drift_and_verified_inverse_checks(self):
        """A format-1 operation: only there can a file edit come before a failed CLI step."""
        path = self.write(self.home / "demo.txt", b"original")
        old = Format1(self.env)
        old.edit(path, b"changed")
        old.cli(["tool", "do"], ["tool", "undo"], "verified CLI step")
        old.cli(["tool", "fail"], ["tool", "unsafe"], "unverified CLI step", code=1)
        op_id = old.write("failed")
        self.assertEqual(journal.find_unfinished(self.state), [op_id])
        code, out, _ = self.call("status", "--json")
        self.assertEqual(code, 2)
        (unfinished,) = json.loads(out)["unfinished_operations"]
        self.assertEqual(unfinished["id"], op_id)
        self.assertEqual(unfinished["affected"], [])
        self.assertTrue(unfinished["unknown_scope"])

        path.write_bytes(b"user edit")
        inverse = FakeRunner(fail_always=True)
        code, _, err = self.call("undo", "--force", runner=inverse)
        self.assertEqual(code, 1)
        self.assertIn("Restore the drifted paths", err)
        self.assertIn("Inspect the affected CLI step", err)
        self.assertIn(f"`{recovery_command(self.env, op_id, force=True)}`", err)
        self.assertNotIn(f"`{recovery_command(self.env, op_id)}`", err)
        self.assertEqual(path.read_bytes(), b"user edit")
        self.assertEqual(inverse.calls, [])

        path.write_bytes(b"changed")
        code, _, err = self.call("undo", "--force", runner=inverse)
        self.assertEqual(code, 1)
        self.assertIn("inverse command", err)
        self.assertEqual(inverse.calls, [["tool", "undo"]])
        self.assertEqual(journal.find_unfinished(self.state), [op_id])
        self.assertTrue(journal.load(self.state, op_id).entries[-1]["revert_acknowledged"])

        code, _, err = self.call("undo", "--recover", op_id, runner=inverse)
        self.assertEqual(code, 1)
        self.assertIn("outcome of the inverse command", err)
        self.assertEqual(inverse.calls, [["tool", "undo"]])

        # Persist both acknowledgements, but leave the file change pending after a restore error.
        with patch("one_setup_all_agents.engine.backup.restore", side_effect=BackupError("busy")):
            code, _, err = self.call("undo", "--recover", op_id, "--force", runner=inverse)
        self.assertEqual(code, 1, err)
        self.assertIn("busy", err)

        path.write_bytes(b"user edit")
        code, _, err = self.call("undo", "--recover", op_id, runner=inverse)
        self.assertEqual(code, 1)
        self.assertIn("Restore the drifted paths", err)
        self.assertIn(f"`{recovery_command(self.env, op_id)}`", err)
        self.assertNotIn("--force", err)
        self.assertEqual(path.read_bytes(), b"user edit")

        path.write_bytes(b"changed")
        code, out, err = self.call("undo", "--recover", op_id, runner=inverse)
        self.assertEqual(code, 0, err)
        self.assertIn(f"acknowledged manual recovery for operation {op_id}", out)
        self.assertIn("CLI entry 2 (inverse)", out)
        self.assertIn("CLI entry 3 (forward)", out)
        self.assertEqual(inverse.calls, [["tool", "undo"]])
        self.assertEqual(path.read_bytes(), b"original")

    def prepare_failed_replace(self):
        self.change_source("old-demo")
        code, _, err = self.call("sync", "--yes")
        self.assertEqual(code, 0, err)
        original = self.document()
        self.change_source("new-demo")

        def fail_add(argv):
            return self.run_child(argv, code=int(argv[2] == "add-json")).returncode

        code, _, err = self.call("sync", "--yes", runner=fail_add)
        self.assertEqual(code, 1, err)
        (op_id,) = journal.find_unfinished(self.state)
        after_remove = self.document()
        del after_remove["mcpServers"]["demo-server"]
        self.claude_file.write_text(json.dumps(after_remove), encoding="utf-8")
        return op_id, original

    def test_inverse_child_changes_file_then_fails_or_is_interrupted(self):
        for mode in ("nonzero", "exception", "interrupted"):
            with self.subTest(mode=mode):
                op_id, original = self.prepare_failed_replace()
                recover = ("undo", "--recover", op_id)
                calls = []

                def inverse(argv):
                    calls.append(argv[2])
                    entry = journal.load(self.state, op_id).entries[-2]
                    self.assertTrue(entry["inverse_started"])
                    self.assertFalse(entry.get("reverted"))
                    result = self.run_child(argv, code=int(mode == "nonzero"))
                    if mode == "exception":
                        raise subprocess.TimeoutExpired(argv, 1, output=result.stdout)
                    return result.returncode

                if mode == "interrupted":
                    save = journal.Operation.save

                    def crash_before_reverted(op):
                        if op.id == op_id and op.entries[-2].get("reverted"):
                            raise SystemExit(75)
                        save(op)

                    with patch.object(journal.Operation, "save", crash_before_reverted):
                        with self.assertRaises(SystemExit):
                            self.call(*recover, "--force", runner=inverse)
                else:
                    code, _, err = self.call(*recover, "--force", runner=inverse)
                    self.assertEqual(code, 1, err)
                    self.assertIn("outcome of the inverse command", err)
                    self.assertIn(recovery_command(self.env, op_id, force=True), err)

                self.assertEqual(self.document(), original)
                self.assertEqual(journal.find_unfinished(self.state), [op_id])
                entry = journal.load(self.state, op_id).entries[-2]
                self.assertTrue(entry["inverse_started"])
                self.assertFalse(entry.get("reverted"))
                self.assertFalse(entry.get("revert_acknowledged"))

                code, _, err = self.call(*recover, runner=inverse)
                self.assertEqual(code, 1, err)
                self.assertIn("original forward step", err)
                code, out, err = self.call(*recover, "--force", runner=inverse)
                self.assertEqual(code, 0, err)
                self.assertIn("(forward)", out)
                self.assertIn("(inverse)", out)
                self.assertEqual(calls, ["add-json"])
                self.assertEqual(journal.find_unfinished(self.state), [])
                acknowledged = journal.load(self.state, op_id).entries[-2]
                self.assertEqual(acknowledged["revert_acknowledged"], "inverse")
                self.assertNotIn("inverse_started", acknowledged)
                self.assertEqual(self.document(), original)

    def test_active_sync_recovery_hint_cannot_undo_the_completed_sync(self):
        self.change_source("first-demo")
        commands = []

        def observe_active_sync(argv):
            for args, expected in [
                (("status",), 2),
                (("status", "--quiet"), 0),
                (("sync", "--yes"), 1),
            ]:
                code, out, err = self.call(*args)
                self.assertEqual(code, expected, err)
                match = re.search(r"`all-agents [^`]*(undo --recover [^\s`]+)`", out + err)
                self.assertIsNotNone(match, out + err)
                commands.append(match.group(1).split())
            code, _, err = self.call(*commands[0], "--force")
            self.assertEqual(code, 1, err)
            self.assertIn("lock", err)
            return self.run_child(argv).returncode

        code, _, err = self.call("sync", "--yes", runner=observe_active_sync)
        self.assertEqual(code, 0, err)
        self.assertEqual(len(commands), 3)
        before = self.document()
        undoable = journal.list_undoable(self.state)
        for command in commands:
            code, _, err = self.call(*command)
            self.assertEqual(code, 1, err)
            self.assertIn("no longer unfinished", err)
        self.assertIn("demo-server", before["mcpServers"])
        self.assertEqual(self.document(), before)
        self.assertEqual(journal.list_undoable(self.state), undoable)

    def test_targeted_recovery_checks_id_and_recovers_only_selected_operation(self):
        first = journal.begin(self.state, "first")
        second = journal.begin(self.state, "second")
        code, _, err = self.call("undo", "--recover", self.init_id, "--force")
        self.assertEqual(code, 1, err)
        code, _, err = self.call("undo", "--recover", "missing")
        self.assertEqual(code, 1, err)
        self.assertCountEqual(journal.find_unfinished(self.state), [first.id, second.id])

        code, out, err = self.call("undo", "--recover", second.id)
        self.assertEqual(code, 0, err)
        self.assertIn(second.id, out)
        self.assertNotIn(first.id, out)
        self.assertEqual(journal.find_unfinished(self.state), [first.id])
        self.assertEqual(journal.list_undoable(self.state)[0]["id"], self.init_id)
