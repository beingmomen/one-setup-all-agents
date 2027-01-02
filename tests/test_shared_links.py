"""Skill links that several tools use (docs/decisions/0027).

Codex and OpenCode link skills into one folder, so what one tool withdraws the other may still
need. The commands run against the four real adapters in a temporary home.
"""

import io
import json
import os
import shutil
import tempfile
import unittest
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from unittest import mock

import _bootstrap  # noqa: F401  (adds src/ to sys.path)
from adapter_contract import snapshot
from engine_support import POSIX, WINDOWS, EngineCase, can_make_dir_link
from one_setup_all_agents import config_source
from one_setup_all_agents.cli import main
from one_setup_all_agents.context import CommandContext
from one_setup_all_agents.engine import apply, backup, fsops, journal, links, undo
from one_setup_all_agents.engine.errors import ApplyError, PlanError, RevertError
from one_setup_all_agents.model import (
    EditFile,
    ItemRef,
    Kind,
    Link,
    Plan,
    SkillRef,
    Transfer,
    WantedLink,
)
from status_support import StatusCase

CODEX_ONLY = ("--tool", "codex")


class SharedCase(StatusCase):
    """Skill `one` is linked for every tool; each test then changes what the tools want."""

    def setUp(self) -> None:
        super().setUp()
        if not can_make_dir_link(self.root):
            self.skipTest("this machine cannot create a directory link")
        self.source(skills=("one",))
        self.sync()
        self.entry = self.env.home / ".agents" / "skills" / "one"
        self.shared = self.env.config_dir / "skills" / "one"

    def withdraw(self, *tools: str, off=()) -> None:
        self.source(skills=("one",), exclude={tool: ["one"] for tool in tools}, off=off)

    def already_disabled_in_codex(self) -> None:
        """A foreign switch suffices when testing a transfer with no file changes."""
        self.paths("codex").mcp.write_text(
            "[[skills.config]]\n"
            f"path = {json.dumps(str(self.entry / 'SKILL.md'))}\nenabled = false\n",
            "utf-8",
        )

    def owners(self) -> set[str]:
        return {t for t, _k, key in self.owned("skills") if key == "one"}

    def owned(self, kind: str) -> set[tuple]:
        return {item for item in journal.owned_items(self.env.state_dir) if item[1] == kind}

    def on_disk(self) -> tuple:
        """The whole home, and the identity of the shared entry: a rewrite would change it."""
        info = os.lstat(self.entry)
        return snapshot(self.env.home), (info.st_ino, info.st_mtime_ns)

    def operations(self) -> list[str]:
        return [op["id"] for op in journal.list_operations(self.env.state_dir)]

    def as_copy(self, source: Path | None = None) -> None:
        """The shared entry as the copy fallback leaves it."""
        fsops.remove_link(self.entry)
        fsops.make_marked_copy(source or self.shared, self.entry)

    def lead_elsewhere(self) -> Path:
        other = self.skill(self.root / "elsewhere" / "one")
        fsops.remove_link(self.entry)
        fsops.create_dir_link(self.entry, other)
        return other

    @contextmanager
    def wanting_another_folder(self, *tools: str):
        """The shared config now has the skill of `tools` in another folder."""
        other = self.skill(self.root / "elsewhere" / "one")
        original = config_source.desired_for

        def desired_for(source, tool):
            state = original(source, tool)
            moves = tool in tools and state.skills
            return replace(state, skills=(SkillRef("one", other),)) if moves else state

        with mock.patch.object(config_source, "desired_for", desired_for):
            yield other

    def assert_blocked(self, *flags: str, says: str, tools=("codex",)) -> None:
        """`status` announces the blocker, and `sync` writes nothing for the entry."""
        rows = self.rows()
        before, operations = self.on_disk(), self.operations()
        for tool in tools:
            row = rows[(tool, "skills", "one")]
            self.assertEqual(row["sync_action"], "none")
            self.assertIn(says, " ".join(row["blockers"]))
        code, out, err = self.run_command("sync", "--yes", *flags)
        self.assertEqual(code, 3, out + err)
        self.assertIn(says, out)
        self.assertEqual(self.on_disk(), before)
        self.assertEqual(self.operations(), operations)

    @contextmanager
    def changing_at_the_prompt(self, change):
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
        yield lambda *flags: (main(["sync", *flags], context=context), err.getvalue())


class ScopeTests(SharedCase):
    """`--tool` and `--only` decide what is written, never what is protected."""

    def test_a_scoped_withdrawal_only_moves_the_ownership(self):
        self.already_disabled_in_codex()
        for flags in (CODEX_ONLY, ("--only", "skills"), (*CODEX_ONLY, "--only", "skills")):
            with self.subTest(flags=flags):
                self.withdraw("codex")
                row = self.rows()[("codex", "skills", "one")]
                self.assertEqual((row["sync_action"], row["blockers"]), ("none", []))
                before = self.on_disk()
                code, out, err = self.run_command("sync", "--yes", *flags)
                self.assertEqual(code, 0, out + err)
                self.assertIn("codex releases, opencode keeps", out)
                self.assertIn("no change on disk", out)
                self.assertEqual(self.on_disk(), before)
                self.assertEqual(self.owners(), {"agy", "claude", "opencode"})
                self.assertEqual(self.rows(), {})
                self.assertEqual(self.run_command("undo")[0], 0)

    def test_a_tool_that_never_owned_the_link_takes_it_over(self):
        self.already_disabled_in_codex()
        self.disown("opencode", Kind.SKILLS)
        self.withdraw("codex")
        before = self.on_disk()
        code, out, _err = self.run_command("sync", "--yes", *CODEX_ONLY)
        self.assertEqual(code, 0)
        self.assertIn("codex releases, opencode takes over", out)
        self.assertEqual(self.on_disk(), before)
        self.assertEqual(self.owners(), {"agy", "claude", "opencode"})

    def test_a_dry_run_shows_the_transfer_and_writes_nothing(self):
        self.withdraw("codex")
        before = self.everything()
        code, out, _err = self.run_command("sync", "--dry-run", *CODEX_ONLY)
        self.assertEqual(code, 0)
        self.assertIn("codex releases, opencode keeps", out)
        self.assertEqual(self.everything(), before)

    def test_when_both_withdraw_the_link_is_removed_once(self):
        self.withdraw("codex", "opencode")
        rows = self.rows()
        for tool in ("codex", "opencode"):
            self.assertEqual(rows[(tool, "skills", "one")]["sync_action"], "remove")
        code, out, _err = self.run_command("sync", "--yes")
        self.assertEqual(code, 0)
        self.assertEqual(out.count("remove link"), 1)
        self.assertFalse(os.path.lexists(self.entry))
        self.assertEqual(self.owners(), {"agy", "claude"})

    def test_a_tool_that_sync_skips_protects_nothing(self):
        for case in ("disabled", "not installed"):
            with self.subTest(case=case):
                self.source(skills=("one",))
                self.sync()
                self.withdraw("codex", off=("opencode",) if case == "disabled" else ())
                if case == "not installed":
                    shutil.rmtree(self.env.home / ".config" / "opencode")
                self.assertEqual(self.rows()[("codex", "skills", "one")]["sync_action"], "remove")
                self.assertEqual(self.run_command("sync", "--yes", *CODEX_ONLY)[0], 0)
                self.assertFalse(os.path.lexists(self.entry))

    def test_a_skill_renamed_only_in_case_keeps_its_link(self):
        if not (self.root / "HOME").exists():
            self.skipTest("this file system tells the two names apart")
        self.source(skills=("One",), off=("agy",))  # agy has no links
        before = self.on_disk()[1]
        self.sync()
        self.assertEqual(self.on_disk()[1], before)
        names = {key for tool, _kind, key in self.owned("skills") if tool != "agy"}
        self.assertEqual(names, {"One"})
        self.assertEqual(self.rows(), {})

    def test_a_scoped_update_is_right_for_every_tool(self):
        with self.wanting_another_folder("codex", "opencode") as other:
            code, out, err = self.run_command("sync", "--yes", *CODEX_ONLY)
            self.assertEqual(code, 0, out + err)
            self.assertTrue(fsops.same_target(self.entry, other))
            self.assertEqual(self.rows(), {})
        self.sync()  # the tool that was not selected has no conflict later either
        self.assertTrue(fsops.same_target(self.entry, self.shared))

    def test_a_full_sync_updates_for_the_tool_that_stays(self):
        self.withdraw("codex")
        with self.wanting_another_folder("opencode") as other:
            self.assertEqual(self.rows()[("opencode", "skills", "one")]["sync_action"], "update")
            code, out, err = self.run_command("sync", "--yes")
            self.assertEqual(code, 0, out + err)
            self.assertIn("(codex releases it)", out)
            self.assertTrue(fsops.same_target(self.entry, other))
        self.assertEqual(self.owners(), {"agy", "claude", "opencode"})


class AliasedFolderTests(SharedCase):
    """The skills folder of Claude Code is itself a link to the folder of the other two."""

    def setUp(self) -> None:
        super().setUp()
        folder = self.env.home / ".claude" / "skills"
        shutil.rmtree(folder)
        fsops.create_dir_link(folder, self.entry.parent)

    def test_the_two_paths_are_one_entry(self):
        for tools, keeps in (
            (("claude",), "claude releases, codex, opencode keeps"),
            (("codex", "opencode"), "codex, opencode releases, claude keeps"),
        ):
            with self.subTest(tools=tools):
                if "codex" in tools:
                    self.already_disabled_in_codex()
                self.withdraw(*tools)
                self.assertEqual({r["sync_action"] for r in self.rows().values()}, {"none"})
                before = self.on_disk()
                flags = [flag for tool in tools for flag in ("--tool", tool)]
                code, out, err = self.run_command("sync", "--yes", *flags)
                self.assertEqual(code, 0, out + err)
                self.assertIn(keeps, out)
                self.assertEqual(self.on_disk(), before)
                self.assertFalse(self.owners() & set(tools))
                self.assertEqual(self.run_command("undo")[0], 0)

    def test_it_is_made_and_removed_once(self):
        self.withdraw("claude", "codex", "opencode")
        _code, out, _err = self.run_command("sync", "--yes")
        self.assertEqual(out.count("remove link"), 1)
        self.assertFalse(os.path.lexists(self.entry))
        self.source(skills=("one",))
        _code, out, _err = self.run_command("sync", "--yes")
        self.assertEqual(out.count("link skill one"), 1)
        self.assertEqual(self.owners(), {"agy", "claude", "codex", "opencode"})
        self.assertEqual(self.rows(), {})


class ConflictTests(SharedCase):
    def test_an_entry_that_leads_elsewhere_is_neither_removed_nor_repaired(self):
        self.disown("opencode", Kind.SKILLS)
        self.lead_elsewhere()
        self.withdraw("codex")
        for flags in ((), CODEX_ONLY):
            with self.subTest(flags=flags):
                self.assert_blocked(*flags, says="opencode still uses this entry, but it leads")
        self.assertIn("codex", self.owners())

    def test_a_scoped_withdrawal_leaves_the_repair_to_the_other_tool(self):
        self.lead_elsewhere()
        self.withdraw("codex")
        before = self.on_disk()
        code, out, _err = self.run_command("sync", "--yes", *CODEX_ONLY)
        self.assertEqual(code, 3)
        self.assertIn("it leads to another folder", out)
        self.assertEqual(self.on_disk(), before)

    def test_an_entry_that_somebody_changed_is_not_repaired_for_anybody(self):
        self.lead_elsewhere()
        for withdrawn in ((), ("codex", "opencode")):
            self.withdraw(*withdrawn)
            with self.subTest(withdrawn=withdrawn):
                self.assert_blocked(says="somebody changed it in the tool")
                self.assert_blocked(*CODEX_ONLY, says="somebody changed it in the tool")

    def test_what_nobody_can_tell_about_one_owner_holds_the_entry_for_all(self):
        """Only the record of Codex is lost: the entry is as OpenCode has it recorded."""
        journal.update_ledger(
            self.env.state_dir, lambda ledger: ledger["baseline"]["codex"].pop("skills")
        )
        self.withdraw("codex", "opencode")
        self.assert_blocked(says="there is no record that the two were ever equal")
        code, out, _err = self.run_command("sync", "--yes")
        self.assertIn("codex uses this entry too, and there it was changed; left alone", out)
        self.assertEqual(code, 3)

    def test_tools_that_want_different_folders_get_nothing_written(self):
        with self.wanting_another_folder("codex"):
            says = "codex, opencode want different folders"
            self.assert_blocked(says=says, tools=("codex", "opencode"))
            self.assert_blocked(*CODEX_ONLY, says=says, tools=("codex", "opencode"))
            self.disown("codex", Kind.SKILLS)  # now it plans no op of its own, only a conflict
            self.assert_blocked(says=says, tools=("codex", "opencode"))
            fsops.remove_link(self.entry)
            code, out, _err = self.run_command("sync", "--yes")
            self.assertEqual(code, 3)
            self.assertEqual(out.count("want different folders"), 2)  # each of them once
            self.assertFalse(os.path.lexists(self.entry))

    def test_a_missing_source_folder_is_no_reason_to_remove_the_link(self):
        original = config_source.desired_for
        gone = self.root / "gone" / "one"

        def desired_for(source, tool):
            state = original(source, tool)
            return replace(state, skills=(SkillRef("one", gone),)) if state.skills else state

        self.withdraw("codex")
        with mock.patch.object(config_source, "desired_for", desired_for):
            self.assert_blocked(*CODEX_ONLY, says="folder it needs is missing")


class MarkedCopyTests(SharedCase):
    def setUp(self) -> None:
        super().setUp()
        self.as_copy()

    def test_a_good_copy_changes_owner_and_stays_a_copy(self):
        self.already_disabled_in_codex()
        self.withdraw("codex")
        before = self.on_disk()
        code, out, err = self.run_command("sync", "--yes", *CODEX_ONLY)
        self.assertEqual(code, 0, out + err)
        self.assertEqual(self.on_disk(), before)
        self.assertEqual(self.owners(), {"agy", "claude", "opencode"})
        self.assertEqual(self.rows(), {})
        self.assertEqual(self.run_command("undo")[0], 0)
        self.assertEqual(self.on_disk(), before)
        self.assertIn("codex", self.owners())

    def test_an_edited_copy(self):
        (self.entry / "SKILL.md").write_text("edited\n", "utf-8")
        self.withdraw("codex")
        self.assert_blocked(*CODEX_ONLY, says="left alone")
        self.assertEqual(links.unmet(self.entry, self.shared), "it is a copy that was edited")

    def test_a_copy_of_an_older_source(self):
        self.disown("opencode", Kind.SKILLS)
        self.withdraw("codex")
        (self.shared / "SKILL.md").write_text("a newer version\n", "utf-8")
        self.assert_blocked(*CODEX_ONLY, says="it is a copy of an older version of the skill")

    def test_a_copy_of_another_folder_with_the_same_content(self):
        self.disown("opencode", Kind.SKILLS)
        self.withdraw("codex")
        fsops.remove_tree(self.entry)
        fsops.make_marked_copy(self.skill(self.root / "elsewhere" / "one"), self.entry)
        self.assert_blocked(*CODEX_ONLY, says="it is a copy of another folder")

    def test_a_source_that_cannot_be_compared(self):
        self.disown("opencode", Kind.SKILLS)
        self.withdraw("codex")
        fsops.create_dir_link(self.shared / "inner", self.skill(self.root / "inner"))
        self.assert_blocked(*CODEX_ONLY, says="it cannot be compared with the shared skill folder")


class ChangedAfterThePreviewTests(SharedCase):
    """What was confirmed is checked again under the lock, before an operation is opened."""

    def refused(self, change, *flags: str, says: str) -> None:
        operations, owned = self.operations(), self.owned("skills")
        after: list = []

        def change_and_look() -> None:
            change()
            after.append(snapshot(self.env.home))

        with self.changing_at_the_prompt(change_and_look) as sync:
            code, err = sync(*flags)
        self.assertEqual(code, 1, err)
        self.assertIn(says, err)
        self.assertIn("nothing was written", err)
        self.assertEqual(snapshot(self.env.home), after[0])
        self.assertEqual(self.operations(), operations)
        self.assertEqual(self.owned("skills") - owned, set())

    def test_a_transfer_whose_entry_changed(self):
        self.withdraw("codex")
        self.refused(self.lead_elsewhere, *CODEX_ONLY, says="it leads to another folder")

    def test_a_transfer_whose_entry_is_gone(self):
        self.withdraw("codex")
        self.refused(lambda: fsops.remove_link(self.entry), *CODEX_ONLY, says="it is gone")

    def test_a_transfer_that_somebody_else_already_made(self):
        self.withdraw("codex")
        self.refused(
            lambda: self.disown("codex", Kind.SKILLS), *CODEX_ONLY, says="the ledger changed for an item of codex"
        )

    def test_a_removal_of_a_link_that_a_tool_wants_again(self):
        self.withdraw("codex", "opencode")
        self.refused(lambda: self.withdraw("codex"), says="the set of tools changed")
        self.withdraw("codex", "opencode")
        self.refused(lambda: self.withdraw("opencode"), says="the set of tools changed")

    def test_a_removal_after_another_tool_was_enabled(self):
        self.withdraw("codex", off=("opencode",))
        self.refused(lambda: self.withdraw("codex"), says="the set of tools changed")

    def test_a_shared_config_that_no_longer_loads(self):
        self.withdraw("codex")
        config = self.env.config_dir / config_source.SOURCE_CONFIG_NAME
        self.refused(lambda: config.write_text("[", "utf-8"), says="the shared config changed")

    def test_an_unchanged_state_is_applied(self):
        self.already_disabled_in_codex()
        self.withdraw("codex")
        before = self.on_disk()
        with self.changing_at_the_prompt(lambda: None) as sync:
            self.assertEqual(sync(*CODEX_ONLY), (0, ""))
        self.assertEqual(self.on_disk(), before)
        self.assertNotIn("codex", self.owners())


class RestorableTests(SharedCase):
    """A link that an undo could not make again is not removed."""

    def test_a_withdrawal_and_a_repair_become_conflicts(self):
        problem = "demo problem"
        with mock.patch.object(fsops, "recreate_problem", return_value=problem):
            self.withdraw("codex", "opencode")
            self.assert_blocked(says=problem, tools=("codex", "opencode"))
            self.source(skills=("one",))
            with self.wanting_another_folder("codex", "opencode"):
                self.assert_blocked(says=problem, tools=("codex", "opencode"))

    def test_it_is_checked_again_before_the_operation_is_opened(self):
        self.withdraw("codex", "opencode")
        before, operations = self.on_disk(), self.operations()
        with mock.patch.object(fsops, "recreate_problem", side_effect=[None, "demo problem"]):
            code, _out, err = self.run_command("sync", "--yes")
        self.assertEqual(code, 1)
        self.assertIn("could not be put back by an undo: demo problem", err)
        self.assertEqual((self.on_disk(), self.operations()), (before, operations))

    def test_no_probe_without_a_symlink_to_remove(self):
        with mock.patch.object(fsops, "can_create_symlinks", side_effect=AssertionError):
            self.withdraw("codex")
            self.sync()
            self.source(skills=("one", "two"))
            self.sync()
            if WINDOWS:  # a junction needs no privilege
                self.source()
                self.sync()

    @unittest.skipUnless(WINDOWS, "only Windows asks for a privilege")
    def test_a_windows_symlink_needs_the_privilege_to_make_it_again(self):
        if not fsops.can_create_symlinks():
            self.skipTest("this account cannot create symlinks")
        fsops.remove_link(self.entry)
        fsops.create_symlink(self.entry, str(self.shared), directory=True)
        self.withdraw("codex", "opencode")
        temporary = self.root / "temporary"
        temporary.mkdir()
        denied = OSError(1314, "a required privilege is not held")
        with mock.patch.object(tempfile, "tempdir", str(temporary)):
            with mock.patch("os.symlink", side_effect=denied):
                self.assert_blocked(says="may not create symlinks", tools=("codex", "opencode"))
            self.assertEqual(list(temporary.iterdir()), [])
            self.assertTrue(fsops.can_create_symlinks())
            self.assertEqual(list(temporary.iterdir()), [])
        self.sync()
        self.assertFalse(os.path.lexists(self.entry))
        self.assertEqual(self.run_command("undo")[0], 0)
        self.assertEqual(fsops.link_kind(self.entry), "symlink")

    @unittest.skipUnless(WINDOWS, "junctions are Windows only")
    def test_a_junction_that_cannot_be_written_again(self):
        self.assertIsNone(fsops.recreate_problem(self.entry))
        with mock.patch.object(fsops, "read_link", return_value="\\\\server\\share\\one"):
            self.assertIn("absolute target on a drive", fsops.recreate_problem(self.entry))


class UndoTests(SharedCase):
    def transfer(self) -> None:
        self.withdraw("codex")
        self.assertEqual(self.run_command("sync", "--yes", *CODEX_ONLY)[0], 0)
        self.assertNotIn("codex", self.owners())

    def test_a_transfer_gives_the_ownership_back(self):
        before = self.on_disk()
        self.transfer()
        self.assertEqual(self.run_command("undo")[0], 0)
        self.assertEqual(self.on_disk(), before)
        self.assertEqual(self.owners(), {"agy", "claude", "codex", "opencode"})

    def test_a_transfer_is_undone_without_touching_what_is_there_now(self):
        self.already_disabled_in_codex()
        def own_folder() -> None:
            fsops.remove_link(self.entry)
            self.skill(self.entry)

        changes = {
            "gone": lambda: fsops.remove_link(self.entry),
            "elsewhere": self.lead_elsewhere,
            "a folder of the user": own_folder,
        }
        for name, change in changes.items():
            for flags in ((), ("--force",)):
                with self.subTest(change=name, flags=flags):
                    self.transfer()
                    change()
                    before = snapshot(self.env.home)
                    code, out, err = self.run_command("undo", *flags)
                    self.assertEqual(code, 0, out + err)
                    self.assertEqual(snapshot(self.env.home), before)
                    self.assertIn("codex", self.owners())
                    fsops.remove_entry(self.entry)
                    fsops.create_dir_link(self.entry, self.shared)

    def test_a_shared_removal_comes_back_for_both_tools(self):
        before = snapshot(self.env.home)
        self.withdraw("codex", "opencode")
        self.sync()
        self.assertFalse(os.path.lexists(self.entry))
        self.assertEqual(self.run_command("undo")[0], 0)
        self.assertEqual(snapshot(self.env.home), before)
        self.assertEqual(self.owners(), {"agy", "claude", "codex", "opencode"})

    def test_the_journal_of_a_transfer_holds_only_the_ledger_change(self):
        self.already_disabled_in_codex()
        self.transfer()
        op = journal.load(self.env.state_dir, self.operations()[0])
        self.assertEqual(op.entries, [])
        self.assertEqual(op.data["affected"], [{"tool": "codex", "kind": "skills"}])
        item = ["codex", "skills", "one"]
        (owned,) = op.data["tables"]["owned"]
        self.assertEqual(owned, {"item": item, "before": True, "after": None})
        (record,) = op.data["tables"]["baseline"]
        self.assertEqual((record["item"], record["after"]), (item, None))

    def test_a_transfer_of_an_older_version_is_undone(self):
        """16a and 16b wrote a `link` entry that says `effect: none`, and an `owned_delta`."""
        for version in (journal.LEGACY_VERSION, journal.JOURNAL_VERSION):
            with self.subTest(version=version):
                self.withdraw("codex")
                self.disown("codex", Kind.SKILLS)
                op = journal.begin(self.env.state_dir, "sync")
                state = backup.describe(self.entry)
                refs = [{"tool": t, "kind": "skills", "key": "one"} for t in ("codex", "opencode")]
                op.append(
                    {
                        "seq": 1,
                        "type": "link",
                        "status": "done",
                        "description": "keep the shared link",
                        "claims": refs[1:],
                        "releases": refs[:1],
                        "path": str(self.entry),
                        "before": state,
                        "after": state,
                        "created_dirs": [],
                        "effect": "none",
                    }
                )
                op.data["owned_delta"] = {"added": [], "removed": [["codex", "skills", "one"]]}
                op.data["version"] = version
                op.set_status(journal.DONE)
                self.lead_elsewhere()  # not the business of the undo
                before = snapshot(self.env.home)
                code, out, err = self.run_command("undo")
                self.assertEqual(code, 0, out + err)
                self.assertEqual(snapshot(self.env.home), before)
                self.assertEqual(self.owners(), {"agy", "claude", "codex", "opencode"})
                fsops.remove_link(self.entry)
                fsops.create_dir_link(self.entry, self.shared)


class TransferTests(EngineCase):
    """A transfer in the engine alone, without the checks that come before it."""

    LEAVES, STAYS = (ItemRef(tool, Kind.SKILLS, "one") for tool in ("codex", "opencode"))

    def setUp(self) -> None:
        super().setUp()
        if not can_make_dir_link(self.root):
            self.skipTest("this machine cannot create a directory link")
        self.target, self.other = self.home / "source" / "one", self.home / "other" / "one"
        for folder in (self.target, self.other):
            self.write(folder / "SKILL.md", b"demo\n")
        self.entry = self.home / "skills" / "one"
        self.entry.parent.mkdir()
        fsops.create_dir_link(self.entry, self.target)
        self.state.mkdir()
        journal.set_owned(self.state, "codex", "skills", {"one"})
        self.op = Transfer(
            self.entry,
            self.target,
            "keep",
            claims=(self.STAYS,),
            releases=(self.LEAVES,),
            consumers=(WantedLink(self.entry, self.target, self.STAYS),),
        )

    def lead_elsewhere(self) -> None:
        fsops.remove_link(self.entry)
        fsops.create_dir_link(self.entry, self.other)

    def test_it_never_repairs_an_entry_that_changes_during_the_run(self):
        def earlier(_old):
            self.lead_elsewhere()
            return b"x"

        edit = EditFile(self.home / "file", earlier, None, "an op that runs first")
        with self.assertRaises(ApplyError) as caught:
            apply.apply_plan(self.env, Plan([edit, self.op]), label="test")
        self.assertIn("it leads to another folder", str(caught.exception))
        self.assertTrue(caught.exception.reverted)
        self.assertTrue(fsops.same_target(self.entry, self.other))
        self.assertFalse((self.home / "file").exists())
        self.assertEqual(journal.owned_for(self.state, "codex", "skills"), {"one"})

    def test_a_parent_folder_that_became_another_place_is_refused(self):
        alias = self.home / "alias"
        fsops.create_dir_link(alias, self.entry.parent)
        want = WantedLink(alias / "one", self.target, self.STAYS)
        fsops.remove_link(alias)
        fsops.create_dir_link(alias, self.other.parent)
        with self.assertRaisesRegex(PlanError, "no longer the same place"):
            apply.apply_plan(self.env, Plan([replace(self.op, consumers=(want,))]), label="test")
        self.assertEqual(journal.list_operations(self.state), [])

    def test_a_transfer_to_nobody_is_refused(self):
        with self.assertRaisesRegex(PlanError, "no tool is left"):
            apply.apply_plan(self.env, Plan([replace(self.op, consumers=())]), label="test")


class RewrittenCopyTests(EngineCase):
    """A copy that was made again, from another folder with the same content, is a real write."""

    def setUp(self) -> None:
        super().setUp()
        self.old, self.new = self.home / "old" / "one", self.home / "new" / "one"
        for folder in (self.old, self.new):
            self.write(folder / "SKILL.md", b"demo\n")
        self.entry = self.home / "skills" / "one"
        self.entry.parent.mkdir()
        fsops.make_marked_copy(self.old, self.entry)
        self.state.mkdir()
        journal.set_owned(self.state, "codex", "skills", {"one"})
        self.before = self.listing()
        ref = ItemRef("codex", Kind.SKILLS, "one")
        link = Link(self.entry, self.new, "relink", allow_copy_fallback=True, claims=(ref,))
        with mock.patch.object(fsops, "create_dir_link", side_effect=OSError("no links here")):
            apply.apply_plan(self.env, Plan([link]), label="test")
        self.assertEqual(fsops.read_marker(self.entry)["source"], str(self.new))

    def test_undo_brings_back_the_copy_of_the_first_folder(self):
        undo.undo(self.env)
        self.assertEqual(self.listing(), self.before)

    def test_a_later_change_is_drift_and_force_restores(self):
        changes = {
            "edited": lambda: self.write(self.entry / "SKILL.md", b"edited\n"),
            "gone": lambda: fsops.remove_tree(self.entry),
        }
        for name, change in changes.items():
            with self.subTest(change=name):
                change()
                changed = self.listing()
                with self.assertRaises(RevertError) as caught:
                    undo.undo(self.env)
                self.assertEqual(caught.exception.drifted, [self.entry])
                self.assertEqual(self.listing(), changed)
        undo.undo(self.env, force=True)
        self.assertEqual(self.listing(), self.before)


class EvidenceTests(EngineCase):
    def test_an_entry_that_cannot_be_read_is_not_absent(self):
        from one_setup_all_agents.engine.plan import merge_links

        entry, target = self.home / "skills" / "one", self.home / "source"
        target.mkdir()
        ref = ItemRef("codex", Kind.SKILLS, "one")
        real = os.lstat

        def lstat(path, *args, **kwargs):
            if str(path) == str(entry):
                raise PermissionError(13, "no access")
            return real(path, *args, **kwargs)

        with mock.patch("os.lstat", lstat):
            self.assertIn("PermissionError", links.unmet(entry, target))
            (op,) = merge_links([Link(entry, target, "link", claims=(ref,))])
        self.assertIn("cannot be read", op.reason)
        self.assertEqual((op.tool, op.key), ("codex", "one"))


class EntryKeyTests(EngineCase):
    def same(self, a: Path, b: Path) -> bool:
        return fsops.entry_key(a) == fsops.entry_key(b)

    def test_a_linked_parent_is_the_same_place_and_a_linked_entry_is_not_followed(self):
        if not can_make_dir_link(self.root):
            self.skipTest("this machine cannot create a directory link")
        real, alias = self.home / "real", self.home / "alias"
        (real / "one").mkdir(parents=True)
        fsops.create_dir_link(alias, real)
        self.assertTrue(self.same(real / "one", alias / "one"))
        self.assertTrue(self.same(real / "not-there" / "x", alias / "not-there" / "x"))
        self.assertFalse(self.same(real, alias))
        self.assertFalse(self.same(real / "one", real / "two"))

    def test_the_file_system_decides_about_case(self):
        folder = self.home / "Folder"
        folder.mkdir()
        ignores_case = (self.home / "fOLDER").exists()
        self.assertEqual(self.same(folder, self.home / "fOLDER"), ignores_case)
        self.assertEqual(self.same(folder / "New", folder / "new"), ignores_case)
        self.assertEqual(self.same(folder / "New", self.home / "fOLDER" / "New"), ignores_case)
        self.assertEqual(fsops.same_target(folder, self.home / "fOLDER"), ignores_case)

    def test_two_entries_whose_names_differ_in_case_stay_two(self):
        folder = self.home / "folder"
        (folder / "One").mkdir(parents=True)
        real = os.lstat

        def lstat(path, *args, **kwargs):  # a file system that has only the names as written
            if os.path.basename(str(path)) not in os.listdir(os.path.dirname(str(path))):
                raise FileNotFoundError(2, "not there")
            return real(path, *args, **kwargs)

        with mock.patch("os.lstat", lstat):
            self.assertFalse(self.same(folder / "One", folder / "one"))

    @unittest.skipUnless(POSIX, "checks the POSIX rule")
    def test_accents_count_as_the_file_system_counts_them(self):
        composed, split = "caf\u00e9", "cafe\u0301"
        (self.home / composed).mkdir()
        self.assertEqual(
            self.same(self.home / composed, self.home / split), (self.home / split).exists()
        )


if __name__ == "__main__":
    unittest.main()
