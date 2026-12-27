"""One preview per composed file across sync, status and resolve (0041)."""

import json
from dataclasses import replace
from unittest import mock

import _bootstrap  # noqa: F401
from one_setup_all_agents.adapters.codex import CodexAdapter
from one_setup_all_agents.commands import _decide, resolve, status, sync
from one_setup_all_agents.engine.errors import StaleError
from one_setup_all_agents.model import EditFile, Kind
from resolve_support import NEW, OLD
from test_resolve_spread import SpreadCase

ORIGINAL = CodexAdapter.plan_mcp
PRIVATE = "private-demo-value"


def repeat(adapter, env, scope, desired, owned):
    """An independent proof of the same claim. Both editors saw the original digest."""
    ops = ORIGINAL(adapter, env, scope, desired, owned)
    for op in list(ops):
        if isinstance(op, EditFile) and op.claims:
            ops.append(
                replace(op, transform=lambda data: data, releases=(), description="second proof")
            )
    return ops


def fail(_raw):
    raise ValueError(PRIVATE)


def failing(adapter, env, scope, desired, owned):
    ops = []
    for name, server in desired.items():
        for op in ORIGINAL(adapter, env, scope, {name: server}, owned.intersection([name])):
            if name == "bad" and isinstance(op, EditFile):
                op = replace(op, postcondition=fail)
            ops.append(op)
    return ops


class ComposedCommands(SpreadCase):
    @mock.patch.object(CodexAdapter, "plan_mcp", repeat)
    def test_one_preview_apply_and_empty_replan(self):
        self.source(text=None, servers={"new": NEW})
        code, out, err = self.run_command("sync", "--tool", "codex", "--dry-run")
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(out.count("second proof"), 1)
        self.assertIn("1 change(s)", out)
        self.assertFalse(self.operations())
        self.yes("--tool", "codex")
        self.assertEqual(len(self.last().entries), 1)
        self.assertIn("Nothing to do", self.yes("--tool", "codex"))
        self.assertEqual(len(self.operations()), 1)
        self.assertIn(("codex", "mcp", "new"), self.baselines())
        self.undo()
        self.assertFalse(self.paths("codex").mcp.exists())

    @mock.patch.object(CodexAdapter, "plan_mcp", failing)
    def test_failed_file_leaves_other_sync_work_and_status_identifies_both_items(self):
        self.source(servers={"bad": NEW, "other": OLD})
        for flag in ("--dry-run", "--yes"):
            code, out, err = self.run_command("sync", "--tool", "codex", flag)
            self.assertEqual(code, 3, out + err)
            self.assertNotIn(PRIVATE, out + err)
            self.assertFalse(self.paths("codex").mcp.exists())
        self.assertTrue(self.paths("codex").instructions.exists())
        self.assertNotIn(PRIVATE, str(self.last().data))
        code, data = self.status("--tool", "codex", "--details")
        self.assertEqual(code, 2)
        rows = {row["name"]: row["blockers"] for row in data["changes"]}
        self.assertIn("edit could not be verified", " ".join(rows["bad"]))
        self.assertIn("another edit", " ".join(rows["other"]))
        self.assertNotIn(PRIVATE, json.dumps(data))

    def test_stale_at_each_command_boundary(self):
        self.source(text=None, servers={"new": NEW})
        stale = StaleError("changed. Run the command again")
        for method in ("finalize", "apply_plan"):
            with mock.patch.object(sync, method, side_effect=stale):
                code, _, err = self.run_command("sync", "--yes", "--tool", "codex")
                self.assertEqual(code, 1)
                self.assertIn("again", err)
        with mock.patch.object(status, "show_refusals", side_effect=stale):
            code, document = self.status()
            self.assertEqual((code, document["schema"], document["changes"]), (1, 1, []))
        with mock.patch.object(resolve, "show_refusals", side_effect=stale):
            self.assertEqual(self.preview("codex", expect=4)["state"], "error")
        self.assertFalse(self.operations())
        original = sync.finalize

        def later(env, plan):
            if self.operations():
                raise stale
            return original(env, plan)

        with mock.patch.object(sync, "finalize", later):
            code, out, err = self.run_command("sync", "--yes", "--tool", "codex")
        self.assertEqual(code, 1)
        self.assertIn("applied operation", out)
        self.assertIn("were applied", err)
        self.assertNotIn("nothing was written", err.lower())

    def test_repeated_claim_uses_final_member_and_counts_lost_comment_once(self):
        self.synced(change=OLD)
        path = self.paths("codex").mcp
        path.write_bytes(
            path.read_bytes().replace(b'command = "old"', b'command = "old" # demo-note')
        )
        self.source(text=None, servers={"change": NEW})
        with mock.patch.object(CodexAdapter, "plan_mcp", repeat):
            shown = self.act("codex", "change", "apply-shared")
        self.assertEqual(shown.count("demo-note"), 1)
        self.assertIn("second proof", shown)

    def test_widened_failure_is_a_blocker_before_grants_and_confirmation(self):
        self.source(text=None, servers={"new": NEW})
        original = _decide.plan_items

        def reject(env, adapter, kind, *args, **kwargs):
            part = original(env, adapter, kind, *args, **kwargs)
            if adapter.id == "codex" and kind is Kind.MCP:
                for op in list(part.executable):
                    part.ops.append(replace(op, postcondition=fail, transform=lambda data: data))
            return part

        with mock.patch.object(_decide, "plan_items", reject):
            shown = self.run_spread("claude", "new", "install", spread=("all", ""), confirm="n")
        self.assertIn("could not be verified", shown)
        self.assertNotIn(PRIVATE, shown)
        self.assertEqual(len(self.asked(shown)), 2)
        self.assertFalse(self.operations())

    def test_failed_selected_removal_produces_no_grant_or_settlement(self):
        self.user_server("codex", "mine")
        original = _decide.plan_items

        def reject(env, adapter, kind, *args, **kwargs):
            part = original(env, adapter, kind, *args, **kwargs)
            for op in list(part.executable):
                if op.releases:
                    extra = replace(op.releases[0], key="extra")
                    part.ops.append(replace(op, claims=(extra,), releases=(), postcondition=fail))
            return part

        before = self.everything()
        with (
            mock.patch.object(_decide, "plan_items", reject),
            mock.patch.object(_decide, "DeleteAuthority") as grants,
        ):
            reason = self.reasons("codex", "mine", "delete-local")
        grants.assert_not_called()
        self.assertIn("another edit", reason)
        self.assertNotIn(PRIVATE, reason)
        self.assertEqual(self.everything(), before)

    @mock.patch.object(CodexAdapter, "plan_mcp", failing)
    def test_batch_failure_prompts_again_before_confirmation(self):
        self.source(text=None, servers={"bad": NEW, "other": OLD})
        code, out, err = self.resolve("codex", answers=["all", "2", "1", "", "1", "y"])
        self.assertEqual(code, 0, out + err)
        self.assertIn("Choose again", out)
        self.assertEqual(out.count("Do this?"), 1)
        self.assertEqual(self.commands("codex"), {"other": "old"})
        self.assertNotIn(PRIVATE, out + err)
