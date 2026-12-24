"""engine/preflight.py (docs/decisions/0027, part 16b): the order of a batch, the identity of its
paths, and the check of the whole batch under the lock before an operation is opened."""

import hashlib
import io
import json
import os
import shutil
import unittest
from dataclasses import replace
from pathlib import Path
from unittest import mock

import _bootstrap  # noqa: F401  (adds src/ to sys.path)
from adapter_contract import snapshot
from engine_support import WINDOWS, EngineCase, can_make_dir_link
from one_setup_all_agents import adapters
from one_setup_all_agents.cli import main
from one_setup_all_agents.config_source import INSTRUCTIONS_NAME
from one_setup_all_agents.context import CommandContext
from one_setup_all_agents.engine import fsops, journal, preflight, undo
from one_setup_all_agents.engine.apply import apply_plan
from one_setup_all_agents.engine.errors import ApplyError, PlaceError, PlanError
from one_setup_all_agents.model import EditFile, ItemRef, Kind, Link, Plan, Scope
from status_support import StatusCase

ONE, TWO = (ItemRef("example", Kind.MCP, name) for name in ("one", "two"))
SKILL = ItemRef("example", Kind.SKILLS, "demo")
DO, UNDO = ["tool", "do"], ["tool", "undo"]


def can_make_file_link(root: Path) -> bool:
    """Symlinks to files need a privilege on Windows."""
    target, link = root / "probe-file", root / "probe-file-link"
    target.write_bytes(b"")
    try:
        os.symlink(target, link)
    except (OSError, NotImplementedError):
        return False
    link.unlink()
    return True


class PreflightCase(EngineCase):
    def setUp(self) -> None:
        super().setUp()
        self.fake = self.tool()
        self.target = self.write(self.home / "source" / "demo" / "SKILL.md", b"demo\n").parent

    def edit(self, path: Path, data=b"new", **options) -> EditFile:
        before = hashlib.sha256(path.read_bytes()).hexdigest() if path.exists() else None
        return EditFile(path, lambda _old: data, before, f"write {path.name}", **options)

    def link(self, path: Path, target="own", **options) -> Link:
        return Link(path, self.target if target == "own" else target, "link", **options)

    def step(self, **options):
        return self.fake.step(DO, UNDO, "do one", item=ONE, claims=(ONE,), **options)

    def plan(self, *ops) -> Plan:
        """The plan as the preview shows it."""
        return preflight.finalize(self.env, Plan(list(ops), owned=journal.owned_items(self.state)))

    def apply(self, plan: Plan, **options):
        options.setdefault("observer", self.fake.observer)
        return apply_plan(self.env, plan, label="test", run_cli=self.fake, **options)

    def needs_links(self) -> None:
        if not can_make_dir_link(self.root):
            self.skipTest("this machine cannot create a directory link")


class OrderTests(PreflightCase):
    def test_commands_then_source_files_then_tool_files_and_links(self):
        self.needs_links()
        tool_file = self.edit(self.home / "a.txt")
        link = self.link(self.home / "skills" / "demo")
        source_file = self.edit(self.env.config_dir / "deep" / "b.txt")
        step = self.step()
        second = replace(tool_file, path=self.home / "c.txt")
        plan = self.plan(tool_file, link, source_file, second, step)
        self.assertEqual(plan.ops, [step, source_file, tool_file, link, second])
        op_id = self.apply(Plan([tool_file, link, source_file, second, step]))
        entries = journal.load(self.state, op_id).entries
        self.assertEqual(
            [e["type"] for e in entries], ["run_cli", "edit_file", "edit_file", "link", "edit_file"]
        )
        self.assertEqual(entries[1]["path"], str(source_file.path))

    def test_a_folder_that_only_starts_like_the_shared_config_is_not_the_source(self):
        near = self.edit(self.env.config_dir.with_name("config-other") / "b.txt")
        source = self.edit(self.env.config_dir / "b.txt")
        self.assertEqual(self.plan(near, source).ops, [source, near])

    def test_a_first_command_that_fails_leaves_zero_file_edits(self):
        for failure in ({"fail_on": [DO]}, {"raise_on": ["do"]}):
            with self.subTest(failure=failure):
                self.fake = self.tool(**failure)
                before = self.listing()
                with self.assertRaises(ApplyError):
                    self.apply(self.plan(self.edit(self.home / "a.txt"), self.step()))
                self.assertEqual(self.listing(), before)
                (op_id,) = journal.find_unfinished(self.state)
                self.assertEqual(len(journal.load(self.state, op_id).entries), 1)
                undo.undo(self.env, run_cli=self.fake, observer=self.fake.observer, force=True)
                self.assertEqual(journal.find_unfinished(self.state), [])


class PlaceTests(PreflightCase):
    def refused(self, *ops, says: str) -> PlaceError:
        before = self.listing()
        for order in (ops, ops[::-1]):
            with self.assertRaises(PlaceError) as ctx:
                self.plan(*order)
            self.assertIn(says, str(ctx.exception))
            self.assertEqual(set(map(id, ctx.exception.ops)), set(map(id, ops)))
            with self.assertRaises(PlanError):
                self.apply(Plan(list(order)))
        self.assertEqual((self.listing(), self.fake.calls), (before, []))
        self.assertFalse(journal.ops_dir(self.state).exists(), "no operation was opened")
        return ctx.exception

    def test_two_edits_of_one_file(self):
        path = self.write(self.home / "a.txt", b"old")
        self.refused(self.edit(path, b"1"), self.edit(path, b"2"), says="one place on disk")
        spelled = self.home / "source" / ".." / "a.txt"
        self.refused(self.edit(path, b"1"), self.edit(spelled, b"2"), says="one place on disk")

    @unittest.skipUnless(os.path.normcase("A") == "a", "needs a file system that ignores case")
    def test_two_spellings_of_one_new_file(self):
        self.refused(
            self.edit(self.home / "New.txt"), self.edit(self.home / "new.txt"), says="one place"
        )

    def test_two_names_below_an_aliased_folder(self):
        self.needs_links()
        real = self.home / "real"
        real.mkdir()
        fsops.create_dir_link(self.home / "alias", real)
        for name in ("a.txt", "deep/new.txt"):
            self.refused(
                self.edit(real / name), self.edit(self.home / "alias" / name), says="one place"
            )
        self.refused(
            self.link(real / "demo"), self.link(self.home / "alias" / "demo"), says="one place"
        )

    def test_two_names_whose_files_are_one_through_a_link(self):
        if not can_make_file_link(self.root):
            self.skipTest("this machine cannot create a link to a file")
        real = self.write(self.home / "real.txt", b"old")
        for name in ("a.txt", "b.txt"):
            os.symlink(real, self.home / name)
        first, second = (self.edit(self.home / name) for name in ("a.txt", "b.txt"))
        self.refused(first, second, says="one place on disk")
        self.refused(first, self.edit(real), says="one place on disk")
        self.refused(first, self.link(self.home / "a.txt"), says="one place on disk")

    def test_an_edit_and_a_link_of_one_entry(self):
        path = self.home / "skills" / "demo"
        self.refused(self.edit(path), self.link(path), says="one place on disk")

    def test_a_path_inside_a_folder_that_the_batch_links_or_unlinks(self):
        folder = self.home / "skills" / "demo"
        inside = self.edit(folder / "deep" / "a.txt")
        for link in (self.link(folder), self.link(folder, None, releases=(SKILL,))):
            self.refused(inside, link, says="inside the second")
        self.refused(self.link(folder / "other"), self.link(folder), says="inside the second")

    def test_a_file_or_link_on_the_storage_of_a_command(self):
        step = self.step()
        self.refused(self.edit(step.storage), step, says="a tool command uses the second")
        self.refused(self.link(step.storage), step, says="a tool command uses the second")
        self.refused(self.link(step.storage.parent), step, says="inside the second")

    def test_the_storage_of_a_command_through_a_link(self):
        if not can_make_file_link(self.root):
            self.skipTest("this machine cannot create a link to a file")
        real = self.write(self.home / "dotfiles.json", b"{}")
        step = self.step()
        os.symlink(real, step.storage)
        self.refused(self.edit(real), step, says="a tool command uses the second")

    def test_a_command_that_is_given_a_path_of_the_batch(self):
        path = self.home / "a.json"
        step = self.fake.step(["tool", "load", str(path)], UNDO, "load", item=ONE)
        self.refused(self.edit(path), step, says="a tool command uses the second")
        self.refused(self.link(self.home), step, says="inside the second")

    def test_two_steps_of_one_storage_and_an_odd_argument_are_fine(self):
        odd = os.path.abspath("C:/x" if WINDOWS else "/x") + "\0y"
        first = self.fake.step(["tool", odd], UNDO, "one", item=ONE)
        plan = self.plan(first, self.fake.step(["tool", "2"], ["tool", "un2"], "two", item=TWO))
        self.assertEqual(len(plan.places), 2)

    def test_an_alias_that_cannot_be_resolved(self):
        op = self.edit(self.home / "a.txt")
        for module, name in ((preflight, "resolve_target"), (preflight.fsops, "entry_key")):
            with mock.patch.object(module, name, side_effect=OSError("loop")):
                with self.assertRaisesRegex(PlanError, "loop"):
                    self.plan(op)

    def test_a_step_that_does_not_say_what_it_changes(self):
        step = self.step()
        cases = {
            "which item": (replace(step, subject=None), replace(step, storage=None)),
            "something else": (
                replace(step, wanted=None),
                replace(step, claims=(), releases=(ONE,)),
            ),
        }
        for says, steps in cases.items():
            for broken in steps:
                with self.assertRaisesRegex(PlanError, says):
                    self.apply(Plan([broken]))
        self.assertFalse(self.state.exists())


class StaleTests(PreflightCase):
    """What changed since the preview refuses the whole batch and leaves no trace."""

    def setUp(self) -> None:
        super().setUp()
        self.first = self.write(self.home / "first.txt", b"one")
        self.second = self.write(self.home / "second.txt", b"two")
        self.state.mkdir()
        journal.set_owned(self.state, "example", "mcp", ["two"])

    def batch(self, *more) -> Plan:
        return self.plan(self.step(), self.edit(self.first), self.edit(self.second), *more)

    def refused(self, plan: Plan, says: str, **options) -> None:
        home, ledger = self.listing(self.home), journal.ledger_path(self.state).read_bytes()
        with self.assertRaises(PlanError) as ctx:
            self.apply(plan, **options)
        self.assertIn(says, str(ctx.exception))
        self.assertIn("nothing was written", str(ctx.exception))
        self.assertEqual(self.listing(self.home), home)
        self.assertEqual(journal.ledger_path(self.state).read_bytes(), ledger)
        self.assertEqual(self.fake.calls, [])
        self.assertFalse(journal.ops_dir(self.state).exists(), "no operation was opened")

    def test_the_last_file_changed(self):
        plan = self.batch()
        self.second.write_bytes(b"somebody")
        self.refused(plan, "second.txt changed since it was planned")

    def test_a_file_became_a_folder(self):
        plan = self.batch()
        self.second.unlink()
        self.second.mkdir()
        self.refused(plan, "nothing was written")

    def test_a_new_file_whose_place_is_a_copied_skill_folder_now(self):
        path = self.home / "third"
        plan = self.batch(self.edit(path))
        fsops.make_marked_copy(self.target, path)
        self.refused(plan, "is not a regular file")

    def test_the_item_of_a_command_changed(self):
        plan = self.batch()
        self.fake.put(ONE, b"somebody")
        self.refused(plan, "its item is in another state")

    def test_the_ledger_changed_for_an_item_of_the_batch(self):
        cases = ((ONE, "claims", ["one", "two"]), (TWO, "releases", []))
        for ref, field, keys in cases:
            with self.subTest(field=field):
                journal.set_owned(self.state, "example", "mcp", ["two"])
                third = self.edit(self.home / "third.txt", **{field: (ref,)})
                plan = self.plan(third)
                journal.set_owned(self.state, "example", "mcp", keys)
                self.refused(plan, "the ledger changed for an item of example")

    def test_the_ledger_changed_for_the_item_of_a_step_that_claims_nothing(self):
        plan = self.plan(replace(self.step(), claims=()))
        journal.set_owned(self.state, "example", "mcp", ["one", "two"])
        self.refused(plan, "the ledger changed")

    def test_another_item_in_the_ledger_does_not_matter(self):
        plan = self.batch()
        journal.set_owned(self.state, "other", "mcp", ["three"])
        self.assertIsNotNone(self.apply(plan))

    def test_the_link_place_is_taken(self):
        self.needs_links()
        plan = self.batch(self.link(self.home / "skills" / "demo", claims=(SKILL,)))
        self.write(self.home / "skills" / "demo" / "SKILL.md", b"somebody")
        self.refused(plan, "is never replaced or removed")

    def test_the_target_of_a_link_is_gone(self):
        plan = self.batch(self.link(self.home / "skills" / "demo", claims=(SKILL,)))
        self.target.rename(self.target.with_name("renamed"))
        self.refused(plan, "is not an existing folder")

    def test_a_path_leads_to_another_place_now(self):
        self.needs_links()
        folders = [self.home / name for name in ("real-1", "real-2")]
        for folder in folders:
            self.write(folder / "a.txt", b"same bytes")
        alias = self.home / "alias"
        fsops.create_dir_link(alias, folders[0])
        plan = self.plan(self.edit(alias / "a.txt"))
        fsops.remove_link(alias)
        fsops.create_dir_link(alias, folders[1])
        self.refused(plan, "leads to another place than in the plan")

    def test_the_shared_config_changed(self):
        def check() -> None:
            raise PlanError(f"the shared config changed; {preflight.AGAIN}")

        self.refused(self.batch(), "the shared config changed", check_source=check)

    def test_a_place_that_moves_after_the_check_stops_the_op_that_uses_it(self):
        self.needs_links()
        folders = [self.home / name for name in ("real-1", "real-2")]
        for folder in folders:
            self.write(folder / "a.txt", b"same bytes")
        alias = self.home / "alias"
        fsops.create_dir_link(alias, folders[0])

        def move(argv) -> int:
            if argv == DO:
                fsops.remove_link(alias)
                fsops.create_dir_link(alias, folders[1])
            return self.fake(argv)

        plan = self.plan(self.step(), self.edit(alias / "a.txt"))
        with self.assertRaises(ApplyError) as ctx:
            apply_plan(
                self.env, plan, label="t", run_cli=move, observer=self.fake.observer
            )
        self.assertTrue(ctx.exception.reverted)
        self.assertTrue(ctx.exception.stale)
        for folder in folders:
            self.assertEqual((folder / "a.txt").read_bytes(), b"same bytes")


class DeferredTargetTests(PreflightCase):
    """Only an earlier op of the same batch excuses a link target that is not there yet."""

    def setUp(self) -> None:
        super().setUp()
        self.needs_links()
        self.coming = self.home / "coming" / "demo"
        self.entry = self.home / "skills" / "demo"
        self.make = self.edit(self.coming / "SKILL.md", b"demo\n")
        self.use = self.link(self.entry, self.coming, claims=(SKILL,))

    def test_a_target_that_an_earlier_op_makes(self):
        self.apply(self.plan(self.make, self.use))
        self.assertEqual((self.entry / "SKILL.md").read_bytes(), b"demo\n")

    def test_a_target_that_a_later_op_or_nothing_makes(self):
        for ops in ((self.use, self.make), (self.use,)):
            with self.assertRaisesRegex(PlanError, "not an existing folder"):
                self.apply(self.plan(*ops))
        self.assertFalse(self.coming.exists())
        self.assertFalse(journal.ops_dir(self.state).exists())

    def test_the_target_is_checked_again_when_the_link_runs(self):
        def somebody_removes_it(_old) -> bytes:
            shutil.rmtree(self.coming)
            return b"new"

        between = replace(self.edit(self.home / "a.txt"), transform=somebody_removes_it)
        with self.assertRaises(ApplyError) as ctx:
            self.apply(self.plan(self.make, between, self.use))
        self.assertIn("not an existing folder", str(ctx.exception))
        self.assertFalse(os.path.lexists(self.entry))


class CommandTests(StatusCase):
    """The same rules through `sync` and `status`, with the four real adapters."""

    SERVERS = {"demo-server": {"command": "demo-cmd"}}

    def confirmed(self, change) -> tuple[int, str]:
        """A `sync` that a person confirms, while `change` happens before they answer."""
        out, err = io.StringIO(), io.StringIO()

        def answer(_prompt: str) -> str:
            change()
            return "y"

        context = CommandContext(
            env=self.env,
            read_line=answer,
            run_cli=self.cli,
            is_interactive=True,
            out=out,
            err=err,
        )
        return main(["sync"], context=context), err.getvalue()

    def test_a_change_of_the_shared_config_alone_makes_the_sync_stale(self):
        """No tool file changed, so only the source check can see it."""
        self.source(servers=self.SERVERS)
        path = self.env.config_dir / INSTRUCTIONS_NAME
        home = snapshot(self.env.home)
        code, err = self.confirmed(lambda: path.write_bytes(b"# Edited meanwhile\n"))
        self.assertEqual(code, 1, err)
        self.assertIn("the shared config or the set of tools changed; nothing was written", err)
        self.assertEqual((snapshot(self.env.home), self.cli.calls), (home, []))
        self.assertFalse(journal.ops_dir(self.env.state_dir).exists())
        self.assertFalse(journal.ledger_path(self.env.state_dir).exists())
        self.sync()

    def test_a_server_that_changed_after_the_preview_makes_the_sync_stale(self):
        self.source(servers=self.SERVERS)
        self.user_server("claude", "user-server")

        def change() -> None:
            self.write_servers(
                "claude", {"user-server": {"command": "x"}, "demo-server": {"command": "mine"}}
            )

        code, err = self.confirmed(change)
        self.assertEqual(code, 1, err)
        self.assertIn("its item is in another state", err)
        self.assertEqual(self.cli.calls, [])
        self.assertFalse(journal.ops_dir(self.env.state_dir).exists())

    def test_two_tools_with_one_instructions_file_are_refused(self):
        if not can_make_file_link(self.root):
            self.skipTest("this machine cannot create a link to a file")
        self.source()
        self.sync()
        files = [self.paths(tool).instructions for tool in ("codex", "claude")]
        files[1].unlink()
        os.symlink(files[0], files[1])
        self.source(text="# Changed\n")
        self.assert_overlap_is_refused(("codex", "claude"))

    def assert_overlap_is_refused(self, tools) -> None:
        rows = self.rows()
        for tool in tools:
            row = rows[(tool, "instructions", "instructions")]
            self.assertIn("one place on disk", " ".join(row["blockers"]))
        for argv in (["sync", "--yes"], ["sync", "--dry-run"]):
            before = snapshot(self.root)
            code, _out, err = self.run_command(*argv)
            self.assertEqual(code, 1)
            self.assertIn("one place on disk", err)
            self.assertEqual(snapshot(self.root), before)

    def test_an_overlap_is_a_blocker_in_status_and_stops_sync(self):
        self.source()
        codex, claude = (adapters.get_adapter(tool) for tool in ("codex", "claude"))
        shared = codex.paths(self.env, Scope.GLOBAL)
        real = type(claude).paths

        def paths(adapter, env, scope):
            return replace(real(adapter, env, scope), instructions=shared.instructions)

        with mock.patch.object(type(claude), "paths", paths):
            self.assert_overlap_is_refused(("codex", "claude"))

    def test_a_replacement_keeps_the_fields_of_the_tool_and_undo_brings_them_back(self):
        self.source(servers=self.SERVERS)
        self.sync()
        state_file = self.paths("claude").mcp
        document = json.loads(state_file.read_text("utf-8"))
        document["mcpServers"]["demo-server"]["timeout"] = 5000
        state_file.write_text(json.dumps(document), "utf-8")
        self.source(servers={"demo-server": {"command": "new-cmd"}})
        self.sync()
        entry = json.loads(state_file.read_text("utf-8"))["mcpServers"]["demo-server"]
        self.assertEqual((entry["command"], entry["timeout"]), ("new-cmd", 5000))
        steps = [
            e
            for op in journal.list_operations(self.env.state_dir)
            for e in journal.load(self.env.state_dir, op["id"]).entries
            if e["type"] == "run_cli"
        ][-2:]
        self.assertEqual(len({e["storage"] for e in steps}), 1)
        code, out, err = self.run_command("undo")
        self.assertEqual(code, 0, out + err)
        self.assertEqual(json.loads(state_file.read_text("utf-8")), document)

    def test_an_entry_that_the_claude_cli_would_rewrite_is_the_same_blocker_in_status(self):
        self.source(servers=self.SERVERS)
        self.sync()
        entry = {"type": "stdio", "command": "demo-cmd", "args": [], "cwd": "demo-value"}
        self.write_servers("claude", {"demo-server": entry})
        self.assertEqual(self.run_command("status")[0], 0, "it needs no change")
        self.cli.calls.clear()
        for servers in ({"demo-server": {"command": "new-cmd"}}, {}):
            with self.subTest(servers=servers):
                self.source(servers=servers)
                before = self.paths("claude").mcp.read_bytes()
                row = self.rows()["claude", "mcp", "demo-server"]
                (blocker,) = row["blockers"]
                self.assertIn("does not store cwd", json.dumps(blocker))
                self.assertNotIn("demo-value", json.dumps(row))
                code, out, _err = self.run_command("sync", "--yes")
                self.assertEqual(code, 3)
                self.assertIn("does not store cwd", out)
                self.assertEqual(self.paths("claude").mcp.read_bytes(), before)
                self.assertEqual(self.cli.calls, [])

    def test_a_replacement_that_loses_a_field_of_the_tool_is_not_verified(self):
        self.source(servers=self.SERVERS)
        self.sync()
        state_file = self.paths("claude").mcp
        document = json.loads(state_file.read_text("utf-8"))
        document["mcpServers"]["demo-server"]["timeout"] = 5000
        state_file.write_text(json.dumps(document), "utf-8")
        self.source(servers={"demo-server": {"command": "new-cmd"}})
        real = self.cli

        def forgets(argv) -> int:
            code = real(argv)
            now = json.loads(state_file.read_text("utf-8")) if state_file.exists() else {}
            for entry in now.get("mcpServers", {}).values():
                entry.pop("timeout", None)
                state_file.write_text(json.dumps(now), "utf-8")
            return code

        self.cli = forgets
        code, _out, err = self.run_command("sync", "--yes")
        self.assertEqual(code, 1)
        self.assertIn("its item lost fields that had to stay", err)
        self.assertEqual(len(journal.find_unfinished(self.env.state_dir)), 1)

    def test_an_undo_without_the_claude_program_can_be_repeated_when_it_is_back(self):
        """With the real runner: the program is at no path, so nothing is started."""
        self.source(servers=self.SERVERS)
        self.sync()
        Path(self.env.environ["ALL_AGENTS_CLAUDE_BIN"]).unlink()
        fake, self.cli = self.cli, None
        code, _out, err = self.run_command("undo")
        self.assertEqual(code, 1)
        self.assertIn("its inverse command did not start: the program ", err)
        self.assertIn("was not found", err)
        self.assertNotIn("--force", err)
        self.cli = fake
        code, out, err = self.run_command("undo")
        self.assertEqual(code, 0, out + err)
        self.assertFalse(self.paths("claude").mcp.exists())

    def test_an_undo_after_claude_moved_its_config_runs_no_command(self):
        self.source(servers=self.SERVERS)
        self.sync()
        moved = self.env.home / "moved-claude"
        moved.mkdir()
        (moved / ".claude.json").write_bytes(self.paths("claude").mcp.read_bytes())
        self.env.environ["CLAUDE_CONFIG_DIR"] = str(moved)
        self.cli.calls.clear()
        home = snapshot(self.env.home)
        for flags in ((), ("--force",)):
            code, _out, err = self.run_command("undo", *flags)
            self.assertEqual(code, 1)
            self.assertIn("in another place now", err)
            self.assertNotIn(str(self.env.home), err)
            self.assertEqual((snapshot(self.env.home), self.cli.calls), (home, []))
        del self.env.environ["CLAUDE_CONFIG_DIR"]
        self.assertEqual(self.run_command("undo")[0], 0)


if __name__ == "__main__":
    unittest.main()
