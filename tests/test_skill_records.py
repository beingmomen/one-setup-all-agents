"""What `sync` records about a linked skill (docs/decisions/0027).

The record says what the tool holds. A change in the shared config does not move it, and neither does
what `sync` itself does to an entry that several tools share. The commands run against the four real
adapters in a temporary home.
"""

import os
import shutil
import unittest
from pathlib import Path
from unittest import mock

import _bootstrap  # noqa: F401  (adds src/ to sys.path)
from one_setup_all_agents import adapters
from one_setup_all_agents.adapters._common import json_bytes, linked_skill_view
from one_setup_all_agents.engine import apply, fsops, journal
from one_setup_all_agents.engine.baseline import record
from one_setup_all_agents.model import Kind, Scope, SkillRef
from status_support import TOOLS
from test_shared_links import SharedCase

LINKING = ("claude", "codex", "opencode")  # agy lists its skills in a manifest


class RecordCase(SharedCase):
    def yes(self, *flags: str, expect: int = 0) -> str:
        code, out, err = self.run_command("sync", "--yes", *flags)
        self.assertEqual(code, expect, out + err)
        return out

    def views(self) -> dict[str, dict]:
        """Tool -> its record of the skill `one`."""
        table = journal.tables(self.env.state_dir)[journal.BASELINE]
        return {tool: row for (tool, kind, key), row in table.items() if (kind, key) == ("skills", "one")}

    def set_views(self, rows: dict[str, dict]) -> None:
        def mutate(ledger: dict) -> None:
            for tool, row in rows.items():
                ledger["baseline"][tool]["skills"]["one"] = row

        journal.update_ledger(self.env.state_dir, mutate)

    def entries(self) -> dict[str, Path]:
        return {tool: self.paths(tool).skills_dir / "one" for tool in LINKING}


class LinkedSourceTests(RecordCase):
    """The shared skill is a link itself, for example into a folder of a dotfiles repository."""

    def setUp(self) -> None:
        super().setUp()
        self.lead_shared_to("first")
        self.yes()

    def lead_shared_to(self, name: str) -> Path:
        target = self.skill(self.root / name / "one")
        if fsops.link_kind(self.shared) in ("symlink", "junction"):
            fsops.remove_link(self.shared)
        else:
            shutil.rmtree(self.shared, ignore_errors=True)
        fsops.create_dir_link(self.shared, target)
        return target

    def as_copies(self) -> None:
        """Every tool has a copy, as where links cannot be made."""
        for entry in set(self.entries().values()):
            if os.path.lexists(entry):
                fsops.remove_link(entry)
            fsops.make_marked_copy(self.shared, entry)
        self.yes()

    def old_records(self) -> None:
        """The records as the first rules wrote them: with every link followed."""
        rows = {}
        for tool, entry in self.entries().items():
            if fsops.link_kind(entry) in ("symlink", "junction"):
                side = json_bytes({"target": fsops.resolved(entry)})
                rows[tool] = record("skills/link/1", side)
            else:
                marker = fsops.read_marker(entry)
                tree = fsops.tree_hash(entry)
                doc = {
                    "source": fsops.resolved(marker["source"]),
                    "marker": marker["tree_sha256"],
                    "tree": tree,
                }
                rows[tool] = record("skills/copy/1", json_bytes(doc))
        self.set_views(rows)

    def assert_gone(self) -> None:
        for tool, entry in self.entries().items():
            self.assertFalse(os.path.lexists(entry), tool)
        self.assertEqual(self.views(), {})

    def test_the_shared_link_is_removed(self):
        fsops.remove_link(self.shared)
        self.yes()
        self.assert_gone()

    def test_the_shared_link_leads_to_another_folder(self):
        before = self.views()
        self.lead_shared_to("second")
        self.assertIn("Nothing to do", self.yes(), "the entries lead there through it")
        self.assertEqual(self.views(), before)
        self.lead_shared_to("third")
        self.source_without_the_skill()
        self.yes()
        self.assert_gone()

    def source_without_the_skill(self) -> None:
        """Every tool excludes it; the shared link stays."""
        config = self.env.config_dir / "config.toml"
        text = config.read_text("utf-8")
        self.assertIn("skills_exclude = []", text)
        config.write_text(text.replace("skills_exclude = []", 'skills_exclude = ["one"]'), "utf-8")

    def test_a_copy_of_a_linked_skill(self):
        self.as_copies()
        self.assertEqual(self.views()["claude"]["basis"], "skills/copy/2")
        before = self.views()
        self.lead_shared_to("second")
        self.assertIn("Nothing to do", self.yes(), "the same content from the same place")
        self.assertEqual(self.views(), before)
        fsops.remove_link(self.shared)
        self.yes()
        self.assert_gone()

    def test_an_entry_that_somebody_changed_is_still_a_conflict(self):
        """Also when it leads to the folder that the shared link led to."""
        for name in ("mine", "first"):
            with self.subTest(name=name):
                entry = self.entries()["claude"]
                fsops.remove_link(entry)
                fsops.create_dir_link(entry, self.skill(self.root / name / "one"))
                fsops.remove_link(self.shared)
                out = self.yes(expect=3)
                self.assertIn("claude skills 'one'", out)
                self.assertTrue(os.path.lexists(entry))
                fsops.remove_link(entry)
                fsops.create_dir_link(self.shared, self.root / "first" / "one")
                fsops.create_dir_link(entry, self.shared)
                self.yes()

    def test_records_by_the_first_rules_are_no_conflicts(self):
        self.old_records()
        self.source_without_the_skill()
        self.yes()
        self.assert_gone()

    def test_records_of_copies_by_the_first_rules_are_no_conflicts(self):
        self.as_copies()
        self.old_records()
        self.source_without_the_skill()
        self.yes()
        self.assert_gone()

    def test_records_by_the_first_rules_still_guard_an_entry(self):
        self.old_records()
        entry = self.entries()["claude"]
        fsops.remove_link(entry)
        fsops.create_dir_link(entry, self.skill(self.root / "mine" / "one"))
        self.source_without_the_skill()
        self.assertIn("claude skills 'one'", self.yes(expect=3))
        self.assertTrue(os.path.lexists(entry))

    def test_records_by_the_first_rules_guard_a_copy(self):
        self.as_copies()
        self.old_records()
        (self.entries()["claude"] / "SKILL.md").write_text("edited", "utf-8")
        self.source_without_the_skill()
        self.assertIn("claude skills 'one'", self.yes(expect=3))
        self.assertTrue(self.entries()["claude"].is_dir())

    def test_a_rule_that_nobody_knows(self):
        self.set_views({"claude": record("skills/link/0", b"x")})
        self.source_without_the_skill()
        self.assertIn("claude skills 'one'", self.yes(expect=3))

    def test_equal_is_what_the_plan_takes_for_equal(self):
        """`SkillState.matches` follows every link, so the view agrees for the same entries."""
        wanted = SkillRef("one", self.shared)
        adapter = adapters.get_adapter("claude")
        entry = self.entries()["claude"]
        for target, equal in (
            (self.shared, True),
            (self.root / "first" / "one", True),  # the same folder in another way
            (self.skill(self.root / "mine" / "one"), False),
        ):
            for copy in (False, True):
                with self.subTest(target=target, copy=copy):
                    if fsops.link_kind(entry) in ("symlink", "junction"):
                        fsops.remove_link(entry)
                    elif entry.exists():
                        fsops.remove_tree(entry)
                    if copy:
                        fsops.make_marked_copy(target, entry)
                    else:
                        fsops.create_dir_link(entry, target)
                    member = adapter.raw_member(self.env, Scope.GLOBAL, Kind.SKILLS, "one")
                    self.assertIs(linked_skill_view(member, wanted, entry).agrees, equal)
                    ops = adapter.plan_skills(
                        self.env, Scope.GLOBAL, [wanted], frozenset({"one"})
                    )
                    self.assertEqual(ops == [], equal)


class RelativeLinkTests(RecordCase):
    """The skills folder of Claude Code is a symlink to the shared one, which lies at another depth,
    and the entry in it is a symlink with a relative target, as dotfiles managers make them."""

    def setUp(self) -> None:
        super().setUp()
        deep = self.env.home / "deep" / "a" / "b" / ".claude"
        deep.parent.mkdir(parents=True)
        (self.env.home / ".claude").rename(deep)
        self.env.environ["CLAUDE_CONFIG_DIR"] = str(deep)
        shutil.rmtree(deep / "skills")
        self.assertEqual(self.entries()["claude"], deep / "skills" / "one")
        try:
            os.symlink(self.entry.parent, deep / "skills", target_is_directory=True)
        except OSError:
            self.skipTest("symlinks are not available here")
        self.lead_to(self.shared)
        self.assertTrue(os.path.samefile(self.entries()["claude"], self.shared))
        self.yes()

    def lead_to(self, folder: Path) -> None:
        fsops.remove_link(self.entry)
        target = os.path.relpath(folder, os.path.realpath(self.entry.parent))
        os.symlink(target, self.entry, target_is_directory=True)

    def test_it_agrees_for_every_tool_and_can_be_removed(self):
        self.assertEqual(self.rows(), {})
        self.assertIn("Nothing to do", self.yes())
        self.source(skills=())
        self.yes()
        self.assertFalse(os.path.lexists(self.entry))

    def test_another_target_is_an_edit(self):
        self.lead_to(self.skill(self.root / "mine" / "one"))
        self.source(skills=())
        out = self.yes(expect=3)
        for tool in LINKING:
            self.assertIn(f"{tool} skills 'one'", out)
        self.assertTrue(os.path.lexists(self.entry))

    def test_the_view_and_the_plan_agree_below_every_kind_of_folder_link(self):
        """Windows counts `..` below a junction from the junction, and below a symlink from its
        target. The view must say the same as the plan in both."""
        folder = self.entries()["claude"].parent
        adapter, wanted = adapters.get_adapter("claude"), SkillRef("one", self.shared)
        for make in (os.symlink, fsops.create_dir_link):
            with self.subTest(make=make.__name__):
                fsops.remove_link(folder)
                if make is os.symlink:
                    os.symlink(self.entry.parent, folder, target_is_directory=True)
                else:
                    make(folder, self.entry.parent)
                member = adapter.raw_member(self.env, Scope.GLOBAL, Kind.SKILLS, "one")
                view = linked_skill_view(member, wanted, folder / "one")
                ops = adapter.plan_skills(self.env, Scope.GLOBAL, [wanted], frozenset({"one"}))
                self.assertIs(view.agrees, ops == [])


class DisabledOwnerTests(RecordCase):
    """OpenCode is off while `sync` changes the entry that it shares with Codex."""

    OFF = ("opencode",)

    def assert_enabled_and_dropped(self) -> None:
        """OpenCode comes back in the same moment as the skill leaves the shared config."""
        self.source(skills=())
        self.yes()
        self.assertFalse(os.path.lexists(self.entry))
        self.assertEqual(self.owners(), set())

    def assert_the_same_records(self) -> None:
        views = self.views()
        self.assertEqual(views["opencode"], views["codex"])

    def test_the_link_is_removed_and_made_again(self):
        self.source(skills=(), off=self.OFF)
        self.yes()
        self.assertEqual(self.views()["opencode"]["view"], "absent")
        self.source(skills=("one",), off=self.OFF)
        self.yes()
        self.assert_the_same_records()
        self.assert_enabled_and_dropped()

    def test_the_copy_is_made_again_from_a_newer_skill(self):
        self.as_copy()
        self.yes()
        self.source(skills=("one",), off=self.OFF)
        (self.shared / "SKILL.md").write_text("---\nname: one\n---\nNewer.\n", "utf-8")
        with mock.patch.object(fsops, "create_dir_link", side_effect=OSError("no links here")):
            self.yes()
        self.assertEqual(fsops.link_kind(self.entry), "dir", "still a copy")
        self.assertIn("Newer", (self.entry / "SKILL.md").read_text("utf-8"))
        self.assert_the_same_records()
        self.assert_enabled_and_dropped()

    def test_the_link_moves_to_another_folder(self):
        self.source(skills=("one",), off=self.OFF)
        with self.wanting_another_folder(*TOOLS) as other:
            self.yes()
            self.assertTrue(fsops.same_target(self.entry, other))
        self.assert_the_same_records()
        self.assert_enabled_and_dropped()

    def test_the_run_itself_makes_the_entry_that_another_tool_has_no_more(self):
        """Claude Code uses the same folder. Its entry was deleted by hand and is not wanted, so
        that is recorded, while the same run makes the entry for Codex."""
        self.source(skills=())
        self.yes()
        folder = self.paths("claude").skills_dir
        folder.rmdir()
        fsops.create_dir_link(folder, self.entry.parent)
        others = {"codex": ["one"], "opencode": ["one"]}
        self.source(skills=("one",), exclude=others)
        self.yes()
        fsops.remove_link(self.entry)
        self.source(skills=("one",), exclude={"claude": ["one"]})
        self.yes()
        self.assertTrue(fsops.same_target(self.entry, self.shared))
        self.yes()
        self.assertEqual(self.owners(), {"agy", "codex", "opencode"})
        self.assertIn("Nothing to do", self.yes())

    def test_the_run_itself_removes_what_another_link_leads_through(self):
        """The link of Claude Code leads to the entry of Codex. Its record is true until the end,
        so the next run repairs the link and does not take it for an edit."""
        link = self.entries()["claude"]
        fsops.remove_link(link)
        fsops.create_dir_link(link, self.entry)
        self.source(skills=("one",), exclude={"codex": ["one"], "opencode": ["one"]})
        self.yes()
        self.assertFalse(os.path.lexists(self.entry))
        self.yes()
        self.assertTrue(fsops.same_target(link, self.shared))
        self.assertIn("Nothing to do", self.yes())

    def assert_an_edit_is_no_agreement(self, moment: str, edit) -> None:
        """`edit` happens right after `moment` of the run that makes the entry for Codex."""
        real = getattr(apply._Run, moment)

        def then_edit(run, *args):
            if moment == "finish":  # before the ledger is written
                edit()
                return real(run, *args)
            real(run, *args)
            if args[0].link == self.entry:
                edit()

        with mock.patch.object(apply._Run, moment, then_edit):
            self.run_command("sync", "--yes")
        self.source(skills=(), off=("codex",))
        self.assertIn("opencode skills 'one'", self.yes(expect=3))
        self.assertTrue(os.path.lexists(self.entry))

    def test_a_link_that_somebody_changes_right_after_it_was_made(self):
        def another_link() -> None:
            fsops.remove_link(self.entry)
            fsops.create_dir_link(self.entry, self.skill(self.root / "mine" / "one"))

        def own_folder() -> None:
            fsops.remove_link(self.entry)
            self.skill(self.entry)

        for moment, edit in (
            ("_link", another_link), ("finish", another_link), ("_link", own_folder),
        ):
            with self.subTest(moment=moment, edit=edit.__name__):
                if os.path.lexists(self.entry):
                    fsops.remove_link(self.entry)
                    self.source(skills=())
                    self.yes()
                    self.source(skills=("one",))
                    self.yes()
                self.source(skills=("one",), off=self.OFF)
                with self.wanting_another_folder(*TOOLS):
                    self.assert_an_edit_is_no_agreement(moment, edit)

    def test_a_copy_that_somebody_changes_right_after_it_was_made(self):
        self.as_copy()
        self.yes()

        def edit() -> None:
            (self.entry / "SKILL.md").write_text("mine", "utf-8")

        self.source(skills=("one",), off=self.OFF)
        (self.shared / "SKILL.md").write_text("---\nname: one\n---\nNewer.\n", "utf-8")
        with mock.patch.object(fsops, "create_dir_link", side_effect=OSError("no links here")):
            self.assert_an_edit_is_no_agreement("_link", edit)
        self.assertEqual((self.entry / "SKILL.md").read_text("utf-8"), "mine")

    def test_undo_takes_the_records_back(self):
        before = self.views()
        self.source(skills=("one",), off=self.OFF)
        with self.wanting_another_folder(*TOOLS):
            self.yes()
        self.assertNotEqual(self.views()["opencode"], before["opencode"])
        self.assertEqual(self.run_command("undo")[0], 0)
        self.assertEqual(self.views(), before)

    def test_a_record_that_did_not_fit_before_does_not_fit_after(self):
        """Somebody changed the entry that OpenCode had, so its record must keep saying so."""
        stale = record("skills/link/2", b"what OpenCode once had")
        self.set_views({"opencode": stale})
        self.source(skills=("one",), off=self.OFF)
        with self.wanting_another_folder(*TOOLS):
            self.yes()
        self.assertEqual(self.views()["opencode"], stale)
        self.source(skills=())
        self.assertIn("opencode skills 'one'", self.yes(expect=3))

    def test_a_record_by_the_first_rule_is_brought_up_to_date(self):
        side = json_bytes({"target": fsops.resolved(self.entry)})
        self.set_views({"opencode": record("skills/link/1", side)})
        self.source(skills=("one",), off=self.OFF)
        with self.wanting_another_folder(*TOOLS):
            self.yes()
        self.assert_the_same_records()
        self.assert_enabled_and_dropped()

    def test_an_owner_without_a_record_gets_none(self):
        """Nobody knows whether its entry was changed: that stays unknown."""
        def forget(ledger: dict) -> None:
            del ledger["baseline"]["opencode"]["skills"]["one"]

        journal.update_ledger(self.env.state_dir, forget)
        self.source(skills=("one",), off=self.OFF)
        with self.wanting_another_folder(*TOOLS):
            self.yes()
        self.assertNotIn("opencode", self.views())


if __name__ == "__main__":
    unittest.main()
