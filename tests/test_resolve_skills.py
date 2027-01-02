"""The skills actions of `all-agents resolve` (docs/decisions/0026), over the four tools."""

from __future__ import annotations

import argparse
import io
import json
import os
import random
import shutil
import string
import tomllib
import unittest
from dataclasses import replace
from pathlib import Path
from unittest import mock

import _bootstrap  # noqa: F401  (adds src/ to sys.path)
from adapter_contract import snapshot
from one_setup_all_agents import config_source
from one_setup_all_agents.commands import resolve as command
from one_setup_all_agents.config_source import SOURCE_CONFIG_NAME, load_source
from one_setup_all_agents.context import CommandContext
from one_setup_all_agents.detect import detect_all
from one_setup_all_agents.drift import resolve, skill_tree
from one_setup_all_agents.drift.resolve import Choice
from one_setup_all_agents.engine import apply, backup, fsops
from one_setup_all_agents.engine.errors import BackupError
from one_setup_all_agents.model import ItemRef, Kind
from resolve_support import ActionCase
from status_support import TOOLS

#: Claude Code and Antigravity have a place of their own; the other two read one folder.
SHARERS = ("codex", "opencode")
#: A made-up token that looks random, built here so that no file holds one.
SECRET = "ghp_" + "".join(random.Random(17).choices(string.ascii_letters + string.digits, k=36))


class SkillCase(ActionCase):
    def setUp(self) -> None:
        super().setUp()
        self.source(text=None)

    # -- places ----------------------------------------------------------------------------------

    def folder(self, tool: str) -> Path:
        return self.paths(tool).skills_dir

    def entry(self, tool: str, name: str = "demo") -> Path:
        return self.folder(tool) / name

    def manifest(self) -> Path:
        return self.folder("agy").parent / "skills.json"

    def shared_skill(self, name: str = "demo") -> Path:
        return self.env.config_dir / "skills" / name

    def plain(self, folder: Path, **files: bytes) -> Path:
        """A skill folder a person made. `files`: relative path (`__` for `/`) -> content."""
        self.skill(folder)
        for name, data in files.items():
            path = folder.joinpath(*name.split("__"))
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
        return folder

    def elsewhere(self, name: str = "demo", **files: bytes) -> Path:
        return self.plain(self.root / "mine" / name, **files)

    def link(self, entry: Path, target: Path) -> None:
        entry.parent.mkdir(parents=True, exist_ok=True)
        fsops.create_dir_link(entry, target)

    def list_in_agy(self, *entries: dict) -> None:
        self.manifest().write_text(json.dumps({"entries": list(entries)}, indent=1), "utf-8")

    def listed(self) -> list[str]:
        if not self.manifest().exists():
            return []
        return [e["path"] for e in json.loads(self.manifest().read_text("utf-8"))["entries"]]

    def exclude(self, *tools: str, skills=("demo",)) -> None:
        self.source(text=None, skills=skills, exclude={tool: ["demo"] for tool in tools})

    def owners(self, name: str = "demo") -> set[str]:
        return {t for t, k, key in self.ledger()[0] if (k, key) == ("skills", name)}

    # -- the run ---------------------------------------------------------------------------------

    def choice(self, tool: str, name: str = "demo") -> dict:
        rows = [
            r for r in self.preview(tool)["choices"] if (r["kind"], r["name"]) == ("skills", name)
        ]
        self.assertEqual(len(rows), 1, rows)
        return rows[0]

    def actions(self, tool: str, name: str = "demo") -> list[str]:
        return self.choice(tool, name)["actions"]

    def choose(
        self, tool: str, action: str, name: str = "demo", *, confirm="y", expect: int = 0
    ) -> str:
        number = self.actions(tool, name).index(action) + 1
        code, out, err = self.resolve(
            tool,
            "--item",
            self.id(tool, name, Kind.SKILLS),
            answers=[str(number), confirm],
        )
        self.assertEqual(code, expect, out + err)
        return out + err

    def row(self, tool: str, name: str = "demo") -> dict | None:
        return self.rows().get((tool, "skills", name))

    def act(self, tool: str, action: str, *, status: str | None = None) -> str:
        """Settle the skill `demo`, check what is the same for every action, and undo it all.
        `status`: the state of the row that stays, when one does."""
        files, ledger = self.files(), self.ledger()
        shown = self.choose(tool, action)
        row = self.row(tool)
        self.assertEqual(row and row["state"], status, row)
        after, records = self.files(), self.ledger()
        count = len(self.operations())
        code, out, err = self.run_command("sync", "--yes", "--tool", tool, "--only", "skills")
        self.assertEqual(code, 0 if status is None else 2, out + err)
        self.assertEqual(self.files(), after, "the next `sync` changed it again")
        self.assertEqual(self.ledger()[0], records[0])
        for _ in range(len(self.operations()) - count + 1):
            self.undo()
        self.assertEqual(self.files(), files)
        self.assertEqual(self.ledger(), ledger)
        return shown


class SharedSkillTests(SkillCase):
    def skill_settings(self) -> list[dict]:
        path = self.paths("codex").mcp
        doc = tomllib.loads(path.read_text("utf-8")) if path.is_file() else {}
        return doc.get("skills", {}).get("config", [])

    def test_sync_composes_mcp_and_skill_switch_and_undoes_both(self):
        self.source(
            text=None, skills=("demo",), exclude={"codex": ["demo"]},
            servers={"demo-server": {"command": "run", "tools": ["codex"]}},
        )
        path = self.paths("codex").mcp
        path.write_bytes(b'# User comment\r\nmodel = "demo"\r\n')
        before, ownership = self.files(), self.ledger()
        self.sync()
        after = self.files()
        self.assertIn(b'# User comment\r\nmodel = "demo"\r\n', path.read_bytes())
        self.assertEqual(self.commands("codex"), {"demo-server": "run"})
        self.assertEqual(self.skill_settings(), [
            {"path": str(self.entry("codex") / "SKILL.md"), "enabled": False}
        ])
        self.assertEqual(self.owners(), {"claude", "opencode", "agy"})
        self.assertTrue(fsops.same_target(self.entry("codex"), self.shared_skill()))
        self.assertIn(("codex", "skill_switches", "demo"), self.baselines())
        self.sync()
        self.assertEqual(self.files(), after)
        self.assertEqual(len(self.operations()), 1)
        self.undo()
        self.assertEqual(self.files(), before)
        self.assertEqual(self.ledger(), ownership)

    def test_lifting_codex_exclusion_removes_only_own_switch(self):
        self.exclude("codex")
        path = self.paths("codex").mcp
        foreign = (
            "[[skills.config]]\n"
            f"path = {json.dumps(str(self.entry('codex', 'other') / 'SKILL.md'))}\n"
            "enabled = false # Keep my setting\n"
        )
        path.write_text(foreign, "utf-8")
        self.sync()
        self.source(text=None, skills=("demo",))
        before, ownership = self.files(), self.ledger()
        self.sync()
        self.assertEqual(path.read_text("utf-8"), foreign)
        self.assertNotIn(("codex", "skill_switches", "demo"), self.ledger()[0])
        self.assertTrue(fsops.same_target(self.entry("opencode"), self.shared_skill()))
        self.undo()
        self.assertEqual(self.files(), before)
        self.assertEqual(self.ledger(), ownership)

    def test_foreign_matching_and_conflicting_switches_stay(self):
        self.exclude("codex")
        path = self.paths("codex").mcp
        table = "[[skills.config]]\npath = " + json.dumps(str(self.entry("codex") / "SKILL.md"))
        disabled = table + "\nenabled = false # user-owned\n"
        enabled = table + "\nenabled = true\n"
        for text, code in ((disabled, 0), (enabled, 3), (disabled + enabled, 3)):
            with self.subTest(code=code, tables=text.count("[[skills.config]]")):
                path.write_text(text, "utf-8")
                self.sync(expect=code)
                self.assertEqual(path.read_text("utf-8"), text)
                self.assertNotIn(("codex", "skill_switches", "demo"), self.ledger()[0])
                self.assertTrue(fsops.same_target(self.entry("opencode"), self.shared_skill()))
                row = self.row("codex")
                self.assertEqual(bool(row and row["blockers"]), code == 3)

    def test_foreign_setting_can_name_the_target_of_a_link(self):
        self.exclude("codex")
        path = self.paths("codex").mcp
        setting = (
            "[[skills.config]]\n"
            f"path = {json.dumps(str(self.shared_skill() / 'SKILL.md'))}\n"
            "enabled = false # user-owned\n"
        )
        path.write_text(setting, "utf-8")
        self.sync()
        self.assertEqual(path.read_text("utf-8"), setting)
        self.assertNotIn(("codex", "skill_switches", "demo"), self.ledger()[0])
        self.assertTrue(fsops.same_target(self.entry("opencode"), self.shared_skill()))

    def test_a_retargeted_link_uses_the_setting_for_its_new_target(self):
        for setting_names_new_target in (True, False):
            with self.subTest(setting_names_new_target=setting_names_new_target):
                self.setUp()
                self.source(text=None, skills=("demo",))
                self.sync()
                self.exclude("codex")
                new = self.elsewhere()
                old = self.shared_skill()
                foreign_target = new if setting_names_new_target else old
                user_setting = {"path": str(foreign_target / "SKILL.md"), "enabled": False}
                path = self.paths("codex").mcp
                foreign = (
                    "[[skills.config]]\n"
                    f"path = {json.dumps(user_setting['path'])}\nenabled = false # user-owned\n"
                )
                path.write_text(foreign, "utf-8")
                original = config_source.desired_for

                def redirect(source, tool):
                    state = original(source, tool)
                    return replace(
                        state,
                        skills=tuple(replace(skill, path=new) for skill in state.skills),
                        skill_exclusions=tuple(
                            replace(skill, path=new) for skill in state.skill_exclusions
                        ),
                    )

                with mock.patch.object(config_source, "desired_for", redirect):
                    self.sync()
                    self.assertIsNone(self.row("codex"))
                self.assertTrue(fsops.same_target(self.entry("opencode"), new))
                if setting_names_new_target:
                    self.assertEqual(path.read_text("utf-8"), foreign)
                else:
                    self.assertIn(user_setting, self.skill_settings())
                    managed = {"path": str(self.entry("codex") / "SKILL.md"), "enabled": False}
                    self.assertIn(managed, self.skill_settings())
                self.undo()
                self.assertEqual(path.read_text("utf-8"), foreign)
                self.assertTrue(fsops.same_target(self.entry("opencode"), old))

    def shared_alias(self, excluded: list[str]) -> None:
        self.source(
            text=None, skills=("demo",), exclude={"codex": excluded}, off=("claude", "agy")
        )
        self.link(self.shared_skill("alias"), self.shared_skill())

    def check_foreign_alias_switch(self, name: str, enabled: bool) -> None:
        self.shared_alias(["alias", "demo"])
        path = self.paths("codex").mcp
        file = self.entry("codex", name) / "SKILL.md"
        foreign = (
            f"[[skills.config]]\npath = {json.dumps(str(file))}\n"
            f"enabled = {json.dumps(enabled)} # user-owned\n"
        ).encode()
        path.write_bytes(foreign)
        before = self.files(), self.ledger()
        expected = 3 if enabled else 0
        self.sync(expect=expected)
        self.assertEqual(path.read_bytes(), foreign)
        for key in ("alias", "demo"):
            self.assertNotIn(("codex", "skill_switches", key), self.ledger()[0])
            self.assertTrue(fsops.same_target(self.entry("opencode", key), self.shared_skill()))
            row = self.row("codex", key)
            self.assertEqual(bool(row and row["blockers"]), enabled)
        current = self.files(), self.ledger()
        self.sync(expect=expected)
        self.assertEqual((self.files(), self.ledger()), current)
        self.undo()
        self.assertEqual((self.files(), self.ledger()), before)

    def test_foreign_disable_covers_both_planned_aliases(self):
        self.check_foreign_alias_switch("alias", False)

    def test_foreign_enable_blocks_disable_even_on_the_first_planned_alias(self):
        self.check_foreign_alias_switch("demo", True)

    def test_a_switch_does_not_disable_an_active_alias_of_the_same_file(self):
        self.shared_alias(["alias"])
        self.sync(expect=3)
        self.assertEqual(self.skill_settings(), [])
        row = self.row("codex", "alias")
        self.assertIn("another skill kept active in Codex resolves to the same SKILL.md",
                      row["blockers"])
        self.assertTrue(fsops.same_target(self.entry("codex"), self.entry("opencode", "alias")))

    def test_two_aliases_share_one_switch_and_can_be_reenabled_together(self):
        self.shared_alias(["alias", "demo"])
        self.sync()
        self.assertEqual(len(self.skill_settings()), 1)
        current = self.files(), self.ledger()
        self.sync()
        self.assertEqual((self.files(), self.ledger()), current)
        self.shared_alias([])
        self.sync()
        self.assertEqual(self.skill_settings(), [])

    def test_group_exclusion_preview_apply_and_undo_through_an_alias(self):
        alias = self.env.home / "other" / "skills"
        folder = self.folder("codex")
        folder.mkdir(parents=True, exist_ok=True)
        self.link(alias, folder)
        with mock.patch("one_setup_all_agents.adapters.opencode.skills_dir", return_value=alias):
            self.exclude("opencode")
            self.sync()
            config = self.env.config_dir / SOURCE_CONFIG_NAME
            prefix, header, rest = config.read_text("utf-8").partition("[tools.codex]")
            config.write_text(
                prefix + header + rest.replace(
                    "skills_exclude = []", 'skills_exclude = [\n  "other", # keep\n]', 1
                ),
                "utf-8",
            )
            before, ownership = self.files(), self.ledger()
            choices = self.actions("opencode")
            self.assertEqual(choices, ["exclude-skill-group", "skip"])
            shown = self.choose("opencode", "exclude-skill-group")
            self.assertIn("Add to skills_exclude for Codex.", shown)
            self.assertIn("Excluded after this run in Codex, OpenCode.", shown)
            self.assertIn("Codex reads the same folder", shown)
            self.assertFalse(os.path.lexists(alias / "demo"))
            self.assertTrue(self.shared_skill().is_dir())
            source = load_source(self.env.config_dir, TOOLS)
            for tool in SHARERS:
                self.assertIn("demo", source.tools[tool].skills_exclude)
            self.assertNotIn("demo", source.tools["claude"].skills_exclude)
            self.assertIn('"other", # keep', config.read_text("utf-8"))
            self.undo()
            self.assertEqual(self.files(), before)
            self.assertEqual(self.ledger(), ownership)

    def test_resolve_install_in_opencode_applies_codex_switch_in_the_same_run(self):
        self.exclude("codex")
        before, ownership = self.files(), self.ledger()
        shown = self.choose("opencode", "install")
        self.assertIn("The skill in Codex will be disabled", shown)
        self.assertTrue(fsops.same_target(self.entry("opencode"), self.shared_skill()))
        self.assertEqual(len(self.skill_settings()), 1)
        self.undo()
        self.assertEqual(self.files(), before)
        self.assertEqual(self.ledger(), ownership)

    def test_resolve_composes_skill_switch_with_mcp_edit(self):
        self.source(text=None, skills=("demo",))
        self.sync()
        self.source(
            text=None, skills=("demo",), exclude={"codex": ["demo"]},
            servers={"demo-server": {"command": "run", "tools": ["codex"]}},
        )
        flags = (
            "--item", self.id("codex", "demo", Kind.SKILLS),
            "--item", self.id("codex", "demo-server"),
        )
        before, ownership = self.files(), self.ledger()
        answers = []
        for row in self.preview("codex", *flags)["choices"]:
            action = "delete-local" if row["kind"] == "skills" else "install"
            answers.append(str(row["actions"].index(action) + 1))
        code, out, err = self.resolve("codex", *flags, answers=[*answers, "y"])
        self.assertEqual(code, 0, out + err)
        self.assertIn("The skill in Codex will be disabled", out)
        self.assertEqual(self.commands("codex"), {"demo-server": "run"})
        self.assertEqual(len(self.skill_settings()), 1)
        self.assertEqual(
            sum(e.get("path") == str(self.paths("codex").mcp) for e in self.last().entries), 1
        )
        self.undo()
        self.assertEqual(self.files(), before)
        self.assertEqual(self.ledger(), ownership)

    def test_group_exclusion_refuses_a_foreign_folder(self):
        self.exclude("opencode")
        self.plain(self.entry("opencode"))
        before = self.everything()
        self.assertEqual(self.actions("opencode"), ["skip"])
        self.assertIn(
            "cannot be safely removed", self.reasons("opencode", "demo", "exclude-skill-group")
        )
        self.assertEqual(self.everything(), before)


class InstallTests(SkillCase):
    def test_install_each_tool(self):
        def check(tool):
            self.source(text=None, skills=("demo",))
            self.assertEqual(self.actions(tool), ["install", "skip"])
            shown = self.act(tool, "install")
            self.assertIn("gets the shared skill.", shown)
            if tool == "agy":
                self.assertIn("the entry for demo in", shown)
                self.assertIn("skills.json is added", shown)
            else:
                self.assertIn("is made", shown)
            self.assertIn("From now on all-agents looks after it", shown)
            self.choose(tool, "install")
            self.assertIn(tool, self.owners())
            self.assertIn((tool, "skills", "demo"), self.baselines())

        self.in_each_tool(check)

    def test_install_into_shared_agents_folder_names_other_reader(self):
        self.source(text=None, skills=("demo",))
        for tool, other in zip(SHARERS, ("OpenCode", "Codex"), strict=True):
            with self.subTest(tool=tool):
                shown = self.choose(tool, "install", confirm="n")
                self.assertIn(f"{other} reads the same folder", shown)
                self.assertIn("so it gets this skill too.", shown)
        shown = self.choose("claude", "install", confirm="n")
        self.assertNotIn("reads the same folder", shown)

    def test_entry_into_config_dir_refused(self):
        self.source(text=None, skills=("demo",))
        folder = self.folder("claude")
        other = self.env.config_dir / "linked"
        other.mkdir()
        shutil.rmtree(folder, ignore_errors=True)
        self.link(folder, other)
        self.assertEqual(self.actions("claude"), ["skip"])
        self.assertIn("leads into the shared config folder", self.reasons_of("claude", "install"))

    def test_a_link_into_the_shared_config_is_not_imported(self):
        self.link(self.entry("claude"), self.plain(self.env.config_dir / "drafts" / "demo"))
        self.assertNotIn("import", self.actions("claude"))
        self.assertIn("leads into the shared config folder", self.reasons_of("claude", "import"))

    @unittest.skipUnless(fsops.can_create_symlinks(), "no symlinks")
    def test_a_manifest_that_leads_into_the_shared_config_is_not_written(self):
        self.source(text=None, skills=("demo",))
        inside = self.env.config_dir / "agy-skills.json"
        inside.write_bytes(b'{"entries": []}')
        self.manifest().parent.mkdir(parents=True, exist_ok=True)
        self.manifest().unlink(missing_ok=True)
        os.symlink(inside, self.manifest())
        self.assertEqual(self.actions("agy"), ["skip"])
        self.assertIn("leads into the shared config folder", json.dumps(self.preview("agy")))

    def reasons_of(self, tool: str, action: str | None, name: str = "demo") -> str:
        return " ".join(
            b["reason"]
            for b in self.preview(tool)["blockers"]
            if (b["kind"], b["name"], b["action"]) == ("skills", name, action)
        )


class ApplySharedTests(SkillCase):
    def owned_link(self, tool: str) -> Path:
        """`demo` installed by all-agents, then the shared skill moved to where the tool's entry no
        longer leads."""
        self.source(text=None, skills=("demo",))
        self.sync()
        entry = self.entry(tool)
        if tool == "agy":
            return entry
        fsops.remove_link(entry)
        self.link(entry, self.elsewhere())
        return entry

    def test_apply_shared_relink_owned_link_and_junction(self):
        for tool in ("claude", "codex", "opencode"):
            with self.subTest(tool=tool):
                self.setUp()
                entry = self.owned_link(tool)
                self.assertEqual(self.actions(tool), ["apply-shared", "skip"])
                shown = self.act(tool, "apply-shared")
                self.assertIn("is changed from", shown)
                self.choose(tool, "apply-shared")
                self.assertTrue(fsops.same_target(entry, self.shared_skill()))

    def test_apply_shared_points_the_manifest_entry_back(self):
        self.source(text=None, skills=("demo",))
        self.sync()
        self.list_in_agy({"path": self.elsewhere().as_posix()})
        self.assertEqual(self.actions("agy"), ["apply-shared", "skip"])
        shown = self.act("agy", "apply-shared")
        self.assertIn("skills.json is changed", shown)

    def test_apply_shared_refreshes_unedited_copy(self):
        self.source(text=None, skills=("demo",))
        self.sync()
        entry = self.entry("claude")
        fsops.remove_link(entry)
        fsops.make_marked_copy(self.elsewhere(extra=b"old"), entry)
        self.assertEqual(self.actions("claude"), ["apply-shared", "skip"])
        shown = self.act("claude", "apply-shared")
        self.assertIn("files) is deleted; an undo puts it back", shown)
        self.assertIn("(2 files)", shown)

    def test_apply_shared_not_offered_unowned(self):
        self.source(text=None, skills=("demo",))
        self.link(self.entry("claude"), self.elsewhere())
        self.assertEqual(self.actions("claude"), ["skip"])
        data = self.preview("claude")
        reasons = [b["reason"] for b in data["blockers"] if b["kind"] == "skills"]
        self.assertEqual(len(reasons), 1, reasons)
        self.assertIn("was not made by all-agents", reasons[0])
        self.assertEqual(self.row("claude")["recommendation"], "inspect")

    def test_apply_shared_edited_copy_blocked(self):
        self.source(text=None, skills=("demo",))
        self.sync()
        entry = self.entry("claude")
        fsops.remove_link(entry)
        fsops.make_marked_copy(self.shared_skill(), entry)
        (entry / "mine.md").write_text("by hand", "utf-8")
        self.assertEqual(self.actions("claude"), ["skip"])
        data = self.preview("claude")
        self.assertIn("was edited since", data["blockers"][0]["reason"])

    def test_apply_shared_plain_folder_blocked(self):
        self.source(text=None, skills=("demo",))
        self.sync()
        fsops.remove_link(self.entry("claude"))
        self.plain(self.entry("claude"), mine=b"x")
        self.assertEqual(self.actions("claude"), ["skip"])
        self.assertIn("did not make", self.preview("claude")["blockers"][0]["reason"])


class DeleteLocalTests(SkillCase):
    def test_delete_local_owned_link_and_manifest(self):
        def check(tool):
            self.source(text=None, skills=("demo",))
            self.sync()
            if tool in SHARERS:  # the other sharer would still want it
                self.exclude(*SHARERS)
            else:
                self.exclude(tool)
            # the shared config has the name already, so it cannot be imported
            self.assertEqual(self.actions(tool), ["delete-local", "skip"])
            shown = self.act(tool, "delete-local")
            self.assertIn("The shared config does not change.", shown)
            if tool == "agy":
                self.assertIn("skills.json is removed", shown)
            else:
                self.assertIn("the folder it leads to", shown)
            self.assertNotIn("From now on", shown)

        self.in_each_tool(check)

    def test_delete_local_owned_wanted_by_other_is_transfer(self):
        self.source(text=None, skills=("demo",))
        self.sync()
        self.exclude("codex")
        shown = self.act("codex", "delete-local")
        self.assertIn("no longer counts it as its own", shown)
        self.assertIn("OpenCode still uses it.", shown)
        self.choose("codex", "delete-local")
        data = tomllib.loads(self.paths("codex").mcp.read_text("utf-8"))
        self.assertEqual(data["skills"]["config"], [{
            "path": str(self.entry("codex") / "SKILL.md"), "enabled": False,
        }])
        self.assertTrue(fsops.same_target(self.entry("opencode"), self.shared_skill()))
        self.assertEqual(self.owners() & set(SHARERS), {"opencode"})

    def test_delete_local_coowned_releases_selected_only(self):
        self.source(text=None, skills=("demo",))
        self.sync()
        self.assertEqual(self.owners() & set(SHARERS), set(SHARERS))
        self.exclude(*SHARERS)
        shown = self.choose("codex", "delete-local")
        self.assertIn("OpenCode reads the same folder", shown)
        self.assertIn("so it loses this skill too.", shown)
        self.assertFalse(os.path.lexists(self.entry("codex")))
        self.assertEqual(self.owners() & set(SHARERS), {"opencode"})
        self.assertIsNone(self.row("codex"))
        self.undo()
        self.assertEqual(self.owners() & set(SHARERS), set(SHARERS))
        self.assertTrue(fsops.same_target(self.entry("codex"), self.shared_skill()))

    def test_delete_local_unowned_link_undone_unowned(self):
        target = self.elsewhere()
        self.link(self.entry("claude"), target)
        kept = snapshot(target)
        shown = self.act("claude", "delete-local")
        self.assertIn("is removed; the folder it leads to", shown)
        self.assertEqual(snapshot(target), kept)
        self.assertEqual(self.owners(), set())

    @unittest.skipIf(os.name == "nt" and not fsops.can_create_symlinks(), "no symlinks")
    def test_delete_local_unowned_relative_symlink(self):
        target = self.plain(self.folder("claude").parent / "kept" / "demo")
        self.folder("claude").mkdir(parents=True, exist_ok=True)
        relative = os.path.join("..", "kept", "demo")
        os.symlink(relative, self.entry("claude"), target_is_directory=True)
        self.act("claude", "delete-local")
        self.assertEqual(fsops.read_link(self.entry("claude")), relative)
        self.assertTrue(target.is_dir())

    def test_delete_local_unowned_marked_copy_undone_exact_tree(self):
        source = self.elsewhere(sub__a=b"\r\n", b=b"\x00\x01")
        self.folder("claude").mkdir(parents=True, exist_ok=True)
        fsops.make_marked_copy(source, self.entry("claude"))
        tree = fsops.tree_hash(self.entry("claude"))
        shown = self.act("claude", "delete-local")
        self.assertIn("(3 files) is deleted; an undo puts it back", shown)
        self.assertEqual(fsops.tree_hash(self.entry("claude")), tree)

    def test_delete_local_unowned_manifest_entry(self):
        target = self.elsewhere()
        self.list_in_agy({"path": target.as_posix()}, {"path": "/nowhere/other"})
        shown = self.act("agy", "delete-local")
        self.assertIn("skills.json is removed", shown)
        self.choose("agy", "delete-local")
        self.assertEqual(self.listed(), ["/nowhere/other"])
        self.assertTrue(target.is_dir())

    def blocked(self, tool: str, action: str, says: str) -> None:
        self.assertNotIn(action, self.actions(tool))
        reasons = " ".join(
            b["reason"]
            for b in self.preview(tool)["blockers"]
            if b["kind"] == "skills" and b["action"] == action
        )
        self.assertIn(says, reasons)

    def test_delete_local_plain_folder_blocked(self):
        for tool in ("agy", "claude", "codex", "opencode"):
            with self.subTest(tool=tool):
                self.setUp()
                self.plain(self.entry(tool))
                self.blocked(tool, "delete-local", "is a folder that all-agents did not make")

    def test_delete_local_agy_entries_it_did_not_write(self):
        target = self.elsewhere()
        self.list_in_agy({"path": target.as_posix(), "include_only": ["x"]})
        self.blocked("agy", "delete-local", "manifest entry that all-agents did not write")
        self.list_in_agy({"path": target.parent.as_posix()})
        self.blocked("agy", "delete-local", "manifest entry that all-agents did not write")
        self.manifest().unlink()
        self.link(self.entry("agy"), target)
        self.blocked("agy", "delete-local", "reads by itself")

    def test_delete_local_of_two_agy_entries_of_one_name_names_both(self):
        first = self.elsewhere()
        second = self.plain(self.root / "twin" / "demo")
        self.list_in_agy({"path": first.as_posix()}, {"path": second.as_posix()})
        # an import cannot tell which folder to copy
        self.assertEqual(self.actions("agy"), ["delete-local", "skip"])
        reasons = " ".join(b["reason"] for b in self.preview("agy")["blockers"])
        self.assertIn("lists more than one folder for this skill", reasons)
        shown = self.act("agy", "delete-local")
        self.assertIn("the 2 entries for demo in", shown)
        self.assertIn("mine/demo", shown.replace("\\", "/"))
        self.assertIn("twin/demo", shown.replace("\\", "/"))

    def test_delete_local_unrestorable_blocked(self):
        self.link(self.entry("claude"), self.elsewhere())
        with mock.patch.object(fsops, "recreate_problem", lambda _path: "made-up reason"):
            self.blocked("claude", "delete-local", "could not be put back by an undo (made-up")

    def test_delete_local_owned_by_other_blocked_at_planning(self):
        # all-agents put it there for OpenCode, which wants it no more
        self.link(self.entry("codex"), self.elsewhere())
        self.own("opencode", Kind.SKILLS, "demo")
        self.blocked("codex", "delete-local", "all-agents put it there for that tool")
        self.blocked("codex", "delete-local", "resolve --tool opencode")

    def test_delete_local_wanted_by_other_blocked_at_planning(self):
        # `resolve` does not list an unowned item that the shared config leaves out, so the planner
        # is asked directly: the last line of defence is the engine
        self.exclude("codex")
        self.link(self.entry("codex"), self.shared_skill())
        ref = ItemRef("codex", Kind.SKILLS, "demo")
        world = self.world("codex")
        batch = world.batch({ref: world.decision(Choice.DELETE_LOCAL)})
        self.assertIn("the shared config gives it to that tool", batch.blockers[ref][0])
        self.assertIn("OpenCode reads the same entry", batch.blockers[ref][0])

    def world(self, tool: str):
        args = argparse.Namespace(tool=tool, item=[], preview=True, json=False)
        context = CommandContext(env=self.env, run_cli=self.cli, out=io.StringIO())
        with mock.patch.object(command, "detect_all", lambda env, versions: detect_all(env)):
            return command._look(args, context).world

    def test_delete_local_secret_name_blocked(self):
        self.plain(self.root / "mine" / SECRET)
        self.link(self.entry("claude", SECRET), self.root / "mine" / SECRET)
        data = self.preview("claude")
        self.assertNotIn(SECRET, json.dumps(data))
        reasons = [b["reason"] for b in data["blockers"] if b["action"] == "delete-local"]
        self.assertIn("delete the skill by hand", " ".join(reasons))

    def test_grant_with_wanted_links_applies(self):
        # the other sharer is active and wants other skills: the engine must see that nobody
        # wants this one
        self.source(text=None, skills=("other",))
        self.sync()
        self.link(self.entry("codex"), self.elsewhere())
        self.choose("codex", "delete-local")
        self.assertFalse(os.path.lexists(self.entry("codex")))


class ImportTests(SkillCase):
    def tree(self, root: Path) -> dict[str, bytes]:
        return {
            path.relative_to(root).as_posix(): path.read_bytes()
            for path in root.rglob("*")
            if path.is_file()
        }

    def test_import_plain_folder_keeps_folder_and_says_so(self):
        def check(tool):
            mine = self.plain(self.entry(tool), notes=b"one\n")
            kept = snapshot(mine)
            self.assertEqual(self.actions(tool), ["import", "skip"])  # a folder is never deleted
            shown = self.choose(tool, "import")
            self.assertIn("keeps its own folder", shown)
            self.assertIn("itself is not changed.", shown)
            self.assertIn("the skill demo is copied into", shown)
            self.assertIn("SKILL.md", shown)
            self.assertNotIn("From now on", shown)
            self.assertEqual(snapshot(mine), kept)
            self.assertEqual(self.tree(self.shared_skill()), self.tree(mine))
            self.assertEqual(self.owners(), set())
            self.assertEqual(self.row(tool)["state"], "different")
            self.undo()
            self.assertFalse((self.env.config_dir / "skills").exists())

        self.in_each_tool(check)

    def test_import_from_link_and_junction(self):
        def check(tool):
            target = self.elsewhere(a__b__c=b"deep")
            self.link(self.entry(tool), target)
            shown = self.choose(tool, "import")
            self.assertIn("keeps its own folder", shown)
            self.assertEqual(self.tree(self.shared_skill()), self.tree(target))

        for tool in ("claude", "codex", "opencode"):
            with self.subTest(tool=tool):
                self.setUp()
                check(tool)

    def test_import_owned_link_changed_by_hand_stays_until_applied(self):
        self.source(text=None, skills=("demo",))
        self.sync()
        fsops.remove_link(self.entry("claude"))
        self.link(self.entry("claude"), self.elsewhere())
        self.source(text=None)
        shown = self.choose("claude", "import")
        self.assertIn("does not replace it", shown)
        self.assertEqual(self.row("claude")["state"], "different")
        self.choose("claude", "apply-shared")
        self.assertTrue(fsops.same_target(self.entry("claude"), self.shared_skill()))

    def test_import_own_copy_is_in_sync_right_away(self):
        self.source(text=None, skills=("demo",))
        with mock.patch.object(fsops, "create_dir_link", side_effect=OSError("no links")):
            self.sync()
        self.assertEqual(fsops.link_kind(self.entry("claude")), "dir")
        self.source(text=None)
        shown = self.choose("claude", "import")
        self.assertNotIn("does not replace it", shown)
        self.assertIsNone(self.row("claude"))

    def test_import_from_antigravity_manifest_entry(self):
        target = self.elsewhere()
        self.list_in_agy({"path": target.as_posix()})
        kept = self.manifest().read_bytes()
        shown = self.choose("agy", "import")
        self.assertIn("keeps its own folder", shown)
        self.assertEqual(self.manifest().read_bytes(), kept)
        self.assertEqual(self.tree(self.shared_skill()), self.tree(target))

    def test_import_marked_copy_without_marker(self):
        source = self.elsewhere(extra=b"x")
        self.folder("claude").mkdir(parents=True, exist_ok=True)
        fsops.make_marked_copy(source, self.entry("claude"))
        self.choose("claude", "import")
        self.assertEqual(sorted(self.tree(self.shared_skill())), ["SKILL.md", "extra"])

    def test_import_copies_and_lists_files_that_are_only_named_like_the_marker(self):
        marker = {".all-agents-copy.json": b"{}", "sub__.all-agents-copy.json": b"{}"}
        mine = self.plain(self.entry("claude"), **marker)
        shown = self.choose("claude", "import")
        self.assertIn("3 files, ", shown)
        self.assertIn("    .all-agents-copy.json (2 B)", shown)
        self.assertIn("    sub/.all-agents-copy.json (2 B)", shown)
        for name in (".all-agents-copy.json", "sub/.all-agents-copy.json"):
            self.assertEqual((self.shared_skill() / name).read_bytes(), (mine / name).read_bytes())

    def test_one_file_is_counted_in_the_singular(self):
        self.source(text=None, skills=("demo",))
        self.sync()
        entry = self.entry("claude")
        fsops.remove_link(entry)
        fsops.make_marked_copy(self.elsewhere(), entry)
        shown = self.act("claude", "apply-shared")
        self.assertIn("(1 file) is deleted; an undo puts it back", shown)
        self.plain(self.entry("claude", "solo"))
        self.assertIn("1 file, ", self.choose("claude", "import", "solo"))

    def test_import_that_changed_while_it_was_read_stays_offered(self):
        mine = self.plain(self.root / "mine" / "demo")
        self.link(self.entry("claude"), mine)
        item = self.id("claude", "demo", Kind.SKILLS)
        real, calls = skill_tree.stage, []

        def changes_once(*args, **options):
            calls.append(args)
            if len(calls) == 1:
                raise resolve.Changed("sub changed while it was read; try again")
            return real(*args, **options)

        with mock.patch.object(skill_tree, "stage", changes_once):
            code, out, err = self.resolve("claude", "--item", item, answers=["1", "1", "y"])
        self.assertEqual(code, 0, out + err)
        self.assertIn("skill demo: sub changed while it was read; try again", out)
        self.assertNotIn("import is not possible", out)
        self.assertTrue((self.shared_skill() / "SKILL.md").is_file())

    def test_import_stays_offered_when_the_listing_saw_a_change(self):
        self.plain(self.entry("claude"))
        changed = resolve.Changed("sub changed while it was read; try again")
        with mock.patch.object(skill_tree, "inspect", side_effect=changed):
            self.assertEqual(self.actions("claude"), ["import", "skip"])

    def test_import_crlf_bom_and_binary_files_byte_exact(self):
        mine = self.plain(
            self.entry("claude"),
            crlf=b"one\r\ntwo\r\n",
            bom=b"\xef\xbb\xbfhello\r\n",
            image=bytes(range(256)) * 4,
            empty=b"",
        )
        self.choose("claude", "import")
        self.assertEqual(self.tree(self.shared_skill()), self.tree(mine))

    def test_import_certain_secret_refused_warning_listed(self):
        mine = self.plain(self.entry("claude"), notes=f"token: {SECRET}\n".encode())
        self.assertEqual(self.actions("claude"), ["import", "skip"])  # not scanned yet
        item = self.id("claude", "demo", Kind.SKILLS)
        # nothing is left to choose for a named item: a folder is never deleted
        code, out, err = self.resolve("claude", "--item", item, answers=["1"])
        self.assertEqual(code, 3, out + err)
        self.assertIn("This choice does not work. Nothing was written.", out)
        self.assertIn("import is not possible: notes line 1 looks like it holds a real secret", out)
        self.assertNotIn(SECRET, out + err)
        self.assertFalse(self.shared_skill().exists())
        (mine / "notes").write_bytes(b"db_password = ask-the-team-lead-about-it\n")
        shown = self.choose("claude", "import")
        self.assertIn(resolve.SECRET_WARNING, shown)
        self.assertIn("notes line 1:", shown)
        self.assertNotIn("ask-the-team-lead-about-it", shown)

    def test_import_a_skill_named_like_a_secret_is_refused(self):
        self.plain(self.entry("claude", SECRET))
        data = self.preview("claude")
        self.assertEqual([row["actions"] for row in data["choices"]], [["skip"]])
        self.assertNotIn(SECRET, json.dumps(data))
        self.assertIn("so it cannot go into the shared config", json.dumps(data["blockers"]))

    def test_import_two_names_that_differ_in_case_is_refused(self):
        upper = self.plain(self.root / "twin" / "Demo")
        self.list_in_agy({"path": self.elsewhere().as_posix()}, {"path": upper.as_posix()})
        before = self.files()
        # one by one: both imports, then skip both
        code, out, err = self.resolve("agy", answers=["all", "1", "1", "1", "1", "3", "3"])
        self.assertEqual(code, 0, out + err)
        self.assertIn("These choices do not work together", out)
        self.assertIn("has a folder named demo already", out)
        self.assertEqual(self.files(), before)

    def refused_once(self, mine: Path) -> str:
        """Choose `import` for a link to `mine`, then skip when asked again."""
        self.link(self.entry("claude"), mine)
        item = self.id("claude", "demo", Kind.SKILLS)
        code, out, err = self.resolve("claude", "--item", item, answers=["1", "2"])
        self.assertEqual(code, 0, out + err)
        self.assertIn("This choice does not work. Nothing was written.", out)
        first, again = out.split("This choice does not work.")
        self.assertIn("1. import:", first)
        self.assertNotIn("import:", again)
        self.assertIn("1. delete-local:", again)
        self.assertFalse(self.shared_skill().exists())
        return again

    def test_import_that_the_scan_refused_is_not_offered_again(self):
        mine = self.plain(self.root / "mine" / "demo", notes=f"token: {SECRET}\n".encode())
        again = self.refused_once(mine)
        self.assertIn("skill demo: import is not possible: notes line 1", again)
        # another run reads it again
        (mine / "notes").write_bytes(b"nothing\n")
        self.choose("claude", "import")
        self.assertEqual((self.shared_skill() / "notes").read_bytes(), b"nothing\n")

    def test_import_that_cannot_be_read_is_not_offered_again(self):
        mine = self.plain(self.root / "mine" / "demo")
        unreadable = resolve.Refused("SKILL.md cannot be read (PermissionError)")
        with mock.patch.object(skill_tree, "stage", side_effect=unreadable):
            again = self.refused_once(mine)
        self.assertIn("import is not possible: SKILL.md cannot be read", again)

    def test_import_refused_without_an_item_named_ends_quietly(self):
        self.plain(self.entry("claude"), notes=f"token: {SECRET}\n".encode())
        code, out, err = self.resolve("claude", answers=["1"])
        self.assertEqual(code, 0, out + err)
        self.assertNotIn("Choose again", out)

    def test_listing_the_skills_opens_no_file_of_them(self):
        self.plain(self.entry("claude"), notes=b"x")
        self.source(text=None, skills=("other",))
        self.sync()
        fsops.remove_link(self.entry("claude", "other"))
        self.link(self.entry("claude", "other"), self.elsewhere("other"))
        with mock.patch.object(skill_tree, "_content", side_effect=AssertionError("opened")):
            code, out, err = self.run_command("resolve", "--tool", "claude", "--preview")
            self.assertEqual(code, 0, out + err)
            self.assertIn("skill demo", out)
            code, out, err = self.run_command("status", "--json")
            self.assertEqual(err, "", out)

    def test_import_refused_for_its_files_is_said_without_opening_one(self):
        self.plain(self.entry("claude"), big=bytes(skill_tree.MAX_FILE_BYTES + 1))
        with mock.patch.object(skill_tree, "_content", side_effect=AssertionError("opened")):
            self.assertEqual(self.actions("claude"), ["skip"])
            self.assertIn("big is larger than 4 MiB", json.dumps(self.preview("claude")))

    def test_import_that_the_shared_config_would_not_load_is_reverted(self):
        self.plain(self.entry("claude"), second=b"x")
        before = self.files()
        real = skill_tree.import_ops

        def without_the_skill_file(env, name, files):
            return [op for op in real(env, name, files) if op.path.name != "SKILL.md"]

        with mock.patch.object(skill_tree, "import_ops", without_the_skill_file):
            item = self.id("claude", "demo", Kind.SKILLS)
            code, out, err = self.resolve("claude", "--item", item, answers=["1", "y"])
        self.assertNotEqual(code, 0, out + err)
        self.assertEqual(self.files(), before)

    def test_import_destination_exists_any_case(self):
        self.plain(self.entry("claude"))
        (self.env.config_dir / "skills" / "Demo").mkdir(parents=True)  # no SKILL.md: not loaded
        self.assertEqual(self.actions("claude"), ["skip"])
        self.assertIn("has a folder named demo already", self.preview("claude")["blockers"][0]["reason"])

    def test_import_skills_folder_linked_out_of_shared_config(self):
        self.plain(self.entry("claude"))
        out = self.root / "outside"
        out.mkdir()
        fsops.create_dir_link(self.env.config_dir / "skills", out)
        self.assertNotIn("import", self.actions("claude"))
        reasons = [b["reason"] for b in self.preview("claude")["blockers"]]
        self.assertIn("is a link that leads out of it", " ".join(reasons))

    def late(self, change, tool: str = "claude") -> str:
        """An import with `change` made after the preview, before the confirmation."""
        files = self.files

        def confirm():
            change()
            self.seen = files()
            return "y"

        number = self.actions(tool).index("import") + 1
        operations = list(self.operations())
        code, out, err = self.resolve(
            tool,
            "--item",
            self.id(tool, "demo", Kind.SKILLS),
            answers=[str(number), confirm],
        )
        self.assertEqual(code, 4, out + err)
        self.assertEqual(self.files(), self.seen, "something was written")
        self.assertEqual(list(self.operations()), operations)
        return out + err

    def test_import_tree_changed_at_confirm_is_stale(self):
        mine = self.plain(self.entry("claude"))
        self.late(lambda: (mine / "new-file").write_bytes(b"x"))
        self.late(lambda: (mine / "new-file").write_bytes(b"y"))
        self.late(lambda: (mine / "new-file").unlink())

    def test_import_relinked_at_confirm_is_stale(self):
        self.link(self.entry("claude"), self.elsewhere())
        same = self.plain(self.root / "twin" / "demo")

        def relink():
            fsops.remove_link(self.entry("claude"))
            self.link(self.entry("claude"), same)

        self.late(relink)

    def test_import_manifest_edited_at_confirm_is_stale(self):
        target = self.elsewhere()
        twin = self.plain(self.root / "twin" / "demo")
        self.list_in_agy({"path": target.as_posix()})
        self.late(lambda: self.list_in_agy({"path": twin.as_posix()}), tool="agy")

    def test_large_skill_says_that_it_is_checked(self):
        self.plain(self.entry("claude"), big=b"words and words\n" * 70_000)
        checking = "Checking the files of skill demo for secrets ..."
        code, out, err = self.run_command("resolve", "--tool", "claude", "--preview")
        self.assertEqual(code, 0, out + err)
        self.assertNotIn(checking, out, "nothing is scanned before an import is chosen")
        self.assertEqual(self.choose("claude", "import").count(checking), 1)

    def test_import_destination_created_at_confirm_is_stale(self):
        self.plain(self.entry("claude"))
        self.late(lambda: (self.env.config_dir / "skills" / "DEMO").mkdir(parents=True))

    def test_import_undo_removes_files_and_new_folders_only(self):
        self.source(text=None, skills=("other",))
        self.plain(self.entry("claude"), a__b__c=b"deep")
        before = self.files()
        self.choose("claude", "import")
        self.undo()
        self.assertEqual(self.files(), before)

    def test_import_preview_json_says_not_checked(self):
        self.plain(self.entry("claude"))
        row = self.choice("claude")
        self.assertEqual(row["content_checked"], False)
        self.assertNotIn("secret_warnings", row)

    def test_import_says_what_the_next_sync_does_elsewhere(self):
        self.plain(self.entry("claude"))
        self.plain(self.entry("codex"))  # OpenCode reads the same folder
        shown = self.choose("claude", "import")
        self.assertIn("Antigravity is not changed now. The next `all-agents sync` adds", shown)
        for label in ("Codex", "OpenCode"):
            self.assertIn(
                f"{label} is not changed now. The next `all-agents sync` leaves it as it is", shown
            )
        self.assertNotIn("does not exist", shown)

    def test_import_says_nothing_of_entries_that_lead_to_the_new_skill_already(self):
        new = self.shared_skill()  # the tools were left with entries for a skill that is gone
        self.list_in_agy({"path": new.as_posix()})
        new.mkdir(parents=True)
        self.link(self.entry("codex"), new)
        new.rmdir()
        self.plain(self.entry("claude"))
        shown = self.choose("claude", "import")
        for label in ("Antigravity", "Codex", "OpenCode"):
            self.assertNotIn(f"{label} is not changed now.", shown)
        self.undo()
        self.source(text=None, exclude={"opencode": ["demo"]})
        self.assertNotIn("OpenCode is not changed now.", self.choose("claude", "import"))

    def test_import_adds_nothing_for_a_sharer_that_has_the_entry_already(self):
        self.source(text=None, skills=("demo",), exclude={"opencode": ["demo"]})
        self.sync()  # OpenCode sees the entry that is made for Codex
        shutil.rmtree(self.shared_skill())
        self.source(text=None, exclude={"opencode": ["demo"]})
        fsops.remove_link(self.entry("claude"))
        self.plain(self.entry("claude"))
        shown = self.choose("claude", "import")
        self.assertNotIn("sees it all the same", shown)

    def test_import_names_a_sharer_that_sees_what_it_is_left_out_of(self):
        self.source(text=None, exclude={"opencode": ["demo"]})
        self.plain(self.entry("claude"))
        shown = self.choose("claude", "import")
        self.assertIn("Codex is not changed now. The next `all-agents sync` adds it there.", shown)
        self.assertIn(
            "OpenCode is not changed now. The next `all-agents sync` does not add it for that "
            "tool, which sees it all the same, because it reads the same folder as Codex.",
            shown,
        )

    def test_same_folder_listed_by_two_tools_later_keeps_it(self):
        target = self.elsewhere()
        self.link(self.entry("claude"), target)
        self.link(self.entry("codex"), target)
        shown = self.choose("claude", "import")
        for label in ("Codex", "OpenCode"):
            self.assertIn(
                f"{label} is not changed now. The next `all-agents sync` keeps what it has", shown
            )


class BatchTests(SkillCase):
    def test_mixed_kinds_one_batch_order_and_undo(self):
        self.plain(self.entry("claude"))
        self.link(self.entry("claude", "gone"), self.plain(self.root / "mine" / "gone"))
        self.write_servers("claude", {"tool": {"command": "tool-cmd"}})
        (self.env.home / ".claude" / "CLAUDE.md").write_bytes(b"# mine\n")
        files, ledger = self.files(), self.ledger()

        def pick(name: str, kind: Kind, action: str) -> str:
            rows = self.preview("claude")["choices"]
            row = next(r for r in rows if (r["kind"], r["name"]) == (kind.value, name))
            return str(row["actions"].index(action) + 1)

        answers = [
            "all",
            pick("instructions", Kind.INSTRUCTIONS, "import"),
            pick("tool", Kind.MCP, "import"),
            pick("demo", Kind.SKILLS, "import"),
            pick("gone", Kind.SKILLS, "delete-local"),
            "y",
        ]
        code, out, err = self.resolve("claude", answers=answers)
        self.assertEqual(code, 0, out + err)
        self.assertEqual(self.rows().get(("claude", "mcp", "tool")), None)
        self.assertTrue(self.shared_skill().is_dir())
        self.assertFalse(os.path.lexists(self.entry("claude", "gone")))
        entries = self.last().entries
        kinds = [(e["type"], Path(e["path"]).name) for e in entries if e["type"] != "run_cli"]
        tool_side = next(i for i, (t, _n) in enumerate(kinds) if t == "link")
        shared = [i for i, (_t, n) in enumerate(kinds) if n in ("SKILL.md", "mcp.jsonc")]
        self.assertTrue(shared and max(shared) < tool_side, kinds)
        self.undo()
        self.assertEqual(self.files(), files)
        self.assertEqual(self.ledger(), ledger)

    def test_an_owned_and_an_unowned_skill_are_not_chosen_together(self):
        self.source(text=None, skills=("alpha",))
        self.sync()
        self.source(text=None)  # the link that `sync` made leads nowhere now
        shutil.rmtree(self.shared_skill("alpha"), ignore_errors=True)
        self.link(self.entry("claude", "beta"), self.plain(self.root / "mine" / "beta"))
        code, out, err = self.resolve("claude", answers=["all", "2", "3"])
        self.assertEqual(code, 0, out + err)
        self.assertNotIn("choose for each item on its own", out)

    def test_one_blocker_blocks_all(self):
        self.plain(self.entry("claude"), notes=f"token: {SECRET}\n".encode())
        self.link(self.entry("claude", "gone"), self.plain(self.root / "mine" / "gone"))
        before = self.files()
        # one by one: import demo, delete gone; nothing is left for demo, then skip gone
        answers = ["all", "1", "1", "2", "3"]
        code, out, err = self.resolve("claude", answers=answers)
        self.assertEqual(code, 0, out + err)
        self.assertIn("These choices do not work together", out)
        self.assertIn("skill demo: import is not possible:", out)
        self.assertEqual(self.files(), before)

    def test_a_skill_that_changed_since_a_blocked_choice_is_scanned_again(self):
        secret = f"token: {SECRET}\n".encode()
        self.plain(self.entry("claude"), notes=secret)
        fine = self.plain(self.entry("claude", "fine"), notes=b"x")

        def change():
            (fine / "notes").write_bytes(secret)
            return "1"

        # both import; `demo` is refused and has no other action; `fine` is asked about again
        answers = ["all", "1", "1", "1", change]
        code, out, err = self.resolve("claude", answers=answers)
        self.assertEqual(code, 0, out + err)
        self.assertIn("skill fine: import is not possible: notes line 1", out)
        self.assertNotIn("This is what will happen", out)
        self.assertFalse(self.shared_skill("fine").exists())


class StatusAndExitTests(SkillCase):
    def test_status_recommends_resolve_for_skills(self):
        self.source(text=None, skills=("demo",))
        self.sync()
        fsops.remove_link(self.entry("claude"))
        self.link(self.entry("claude"), self.elsewhere())
        self.assertEqual(self.row("claude")["recommendation"], "resolve")

    def test_status_inspect_when_nothing_works(self):
        self.source(text=None, skills=("demo",))
        self.sync()
        fsops.remove_link(self.entry("claude"))
        fsops.make_marked_copy(self.shared_skill(), self.entry("claude"))
        (self.entry("claude") / "mine.md").write_text("by hand", "utf-8")
        self.assertEqual(self.row("claude")["recommendation"], "inspect")

    def test_blocked_item_exit_3_both_forms(self):
        self.plain(self.entry("claude"), **{".env": b"A=1\n"})
        item = self.id("claude", "demo", Kind.SKILLS)
        data = self.preview("claude", "--item", item, expect=3)
        self.assertEqual(data["state"], "blocked")
        self.assertIn(".env is a kind of file", json.dumps(data["blockers"]))
        code, out, err = self.resolve("claude", "--item", item)
        self.assertEqual(code, 3, out + err)
        self.assertIn(".env is a kind of file", out)
        self.assertIn(resolve.SKILL_NO_PROMOTE, out)

    def test_unfinished_exit_5_for_skills(self):
        self.plain(self.entry("claude"), second=b"x")
        item = self.id("claude", "demo", Kind.SKILLS)
        write = apply.atomic_write
        written = []

        def fails(path, data, **options):
            if written:
                raise OSError("disk full")
            written.append(path)
            write(path, data, **options)

        with mock.patch.object(apply, "atomic_write", fails), mock.patch.object(
            backup, "restore", side_effect=BackupError("no way back")
        ):
            code, out, err = self.resolve("claude", "--item", item, answers=["1", "y"])
        self.assertEqual(code, 5, out + err)
        self.assertIn("undo --recover", err)
        data = self.preview("claude", "--item", item, expect=5)
        self.assertEqual(data["state"], "needs_inspection")
        code, out, err = self.resolve("claude", "--item", item)
        self.assertEqual(code, 5, out + err)


if __name__ == "__main__":
    unittest.main()
