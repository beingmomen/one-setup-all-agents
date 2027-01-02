"""`all-agents status` per item, on the four real tools (docs/decisions/0024, 0037).

Every `status` these tests run is checked against the one exit rule
(`StatusCase.assert_exit_is_explained`).
"""

import contextlib
import io
import json
import os
import shutil
import unittest
from unittest import mock

import _bootstrap  # noqa: F401  (adds src/ to sys.path)
import mask_corpus
from adapter_contract import snapshot
from demo_tool_adapter import DemoToolAdapter
from one_setup_all_agents import adapters
from one_setup_all_agents.adapters.base import ToolAdapter
from one_setup_all_agents.adapters.codex import CodexAdapter
from one_setup_all_agents.config_source import (
    SOURCE_CONFIG_NAME,
    ToolSettings,
    render_source_config,
)
from one_setup_all_agents.drift import report
from one_setup_all_agents.drift.model import item_id
from one_setup_all_agents.engine import fsops
from one_setup_all_agents.model import EditFile, ItemRef, Kind, Plan, RunCli, Scope
from status_support import INSTRUCTIONS_KEY, TEXT, TOOLS, StatusCase

NAMES = ("tool", "kind", "name")
FIELDS = {
    *NAMES, "id", "state", "owned", "origin", "sync_action", "recommendation", "blockers", "details",
}


def brief(row: dict) -> tuple:
    return row["state"], row["owned"], row["sync_action"], row["recommendation"]


class DirectionTests(StatusCase):
    def test_disable_literal_header_precedence_and_masking(self):
        self.write_servers(
            "claude",
            {
                "held": {
                    "type": "http",
                    "url": "https://example.org",
                    "headers": {"X-Demo": "private-value"},
                }
            },
        )
        for enabled in (True, False):
            self.source(
                text=None,
                servers={
                    "held": {
                        "command": "x",
                        "enabled": enabled,
                        "tools": ["claude"],
                        "disabled_for": ["claude"],
                    }
                },
            )
            row = self.rows("--details")[("claude", "mcp", "held")]
            (reason,) = row["blockers"]
            self.assertIn("literal headers", reason)
            self.assertEqual("disabled_for" in reason, enabled)
            code, out, err = self.run_command("sync", "--yes")
            self.assertEqual(code, 3)
            self.assertNotIn("private-value", out + err + str(row))

    def test_blocked_off_is_an_issue_even_when_absent(self):
        self.source(text=None, servers={"demo": {"command": "x", "disabled_for": ["claude"]}})
        for present in (False, True):
            if present:
                self.user_server("claude", "demo")
            before = self.everything()
            row = self.rows("--details")[("claude", "mcp", "demo")]
            self.assertEqual(
                brief(row), ("local_only" if present else None, False, "none", "inspect")
            )
            self.assertFalse(row["details"]["diff"])
            self.assertIn("disabled_for", str(row["blockers"]))
            self.assertEqual(before, self.everything())
        self.break_mcp("claude")
        row = self.rows()[("claude", "mcp", None)]
        self.assertEqual(row["state"], "unreadable")
        self.assertIn("disabled_for", str(row["blockers"]))

    def test_native_disable_and_reenable_in_both_layouts(self):
        for legacy in (False, True):
            if legacy:
                self.source(text=None)
                self.sync()
                self.paths("opencode").mcp.write_text(
                    '{"mcp":{"user":{"type":"local","command":["run"]}}}', "utf-8"
                )
            tools = ["codex", "opencode", "agy"]
            for enabled in (False, True):
                entry = {"command": "run", "tools": tools, "disabled_for": [] if enabled else tools}
                self.source(text=None, servers={"demo": entry})
                self.sync()
                for tool in tools:
                    stored = adapters.get_adapter(tool).read_mcp(self.env, Scope.GLOBAL)
                    self.assertEqual(stored["demo"].enabled, enabled)
                self.assertEqual(self.status()[0], 0)
                self.sync()

    def drift(self) -> None:
        """Every kind of change in every tool at once, after a first sync."""
        self.source(
            servers={"keep": {"command": "k"}, "change": {"command": "c"}, "drop": {"command": "d"}},
            skills=("keep-skill", "drop-skill"),
        )
        self.sync()
        self.source(
            text=TEXT + "More.\n",
            servers={"keep": {"command": "k"}, "change": {"command": "c2"}, "new": {"command": "n"}},
            skills=("keep-skill", "new-skill"),
        )

    EXPECTED = {
        ("instructions", INSTRUCTIONS_KEY): ("different", True, "update", "sync"),
        ("mcp", "change"): ("different", True, "update", "sync"),
        ("mcp", "drop"): ("local_only", True, "remove", "sync"),
        ("mcp", "new"): ("shared_only", False, "add", "sync"),
        ("skills", "drop-skill"): ("local_only", True, "remove", "sync"),
        ("skills", "new-skill"): ("shared_only", False, "add", "sync"),
    }

    def test_add_update_and_remove_are_told_apart_in_every_tool(self):
        self.drift()
        rows = self.rows()
        expected = {(t, *item): value for t in TOOLS for item, value in self.EXPECTED.items()}
        self.assertEqual({item: brief(row) for item, row in rows.items()}, expected)
        for row in rows.values():
            self.assertEqual(set(row), FIELDS)
            origin = "shared" if row["owned"] else "unknown"  # nothing is recorded for a new item
            self.assertEqual((row["origin"], row["details"], row["blockers"]), (origin, None, []))

    def test_what_status_announces_is_what_sync_does(self):
        self.drift()
        items = [ItemRef(t, Kind(kind), key) for t, kind, key in self.rows()]
        before = {ref: self.member(ref) for ref in items}
        announced = {ref: self.rows()[(ref.tool, ref.kind.value, ref.key)] for ref in items}
        self.sync()
        for ref in items:
            was, now = before[ref], self.member(ref)
            done = "add" if was is None else "remove" if now is None else "update"
            self.assertNotEqual(was, now, ref)
            self.assertEqual(announced[ref]["sync_action"], done, ref)
        code, data = self.status()
        self.assertEqual((code, data["changes"]), (0, []))

    def member(self, ref: ItemRef):
        return adapters.get_adapter(ref.tool).raw_member(self.env, Scope.GLOBAL, ref.kind, ref.key)

    def test_the_human_output_groups_items_by_direction(self):
        self.drift()
        code, out, _err = self.run_command("status", "--tool", "codex")
        self.assertEqual(code, 2)
        self.assertIn("    sync would add: new\n", out)
        self.assertIn("    sync would update: change\n", out)
        self.assertIn("    sync would remove: drop\n", out)
        self.assertNotIn("+++", out)

    def test_details_show_a_diff_of_the_two_sides(self):
        self.drift()
        rows = self.rows("--details")
        for tool in TOOLS:
            with self.subTest(tool=tool):
                change = rows[(tool, "mcp", "change")]["details"]
                self.assertEqual(len(change["paths"]), 1)
                self.assertTrue(change["paths"][0].startswith("~"), change["paths"])
                self.assertIn('-  "command": "c"', change["diff"])
                self.assertIn('+  "command": "c2"', change["diff"])
                self.assertIn("+More.", rows[(tool, "instructions", "instructions")]["details"]["diff"])
        code, out, _err = self.run_command("status", "--details", "--tool", "codex")
        self.assertEqual(code, 2)
        self.assertIn("change: different, owned by all-agents", out)
        self.assertIn('| +  "command": "c2"', out)
        self.assertIn("recommendation: sync; origin: unknown", out)


class LocalOnlyTests(StatusCase):
    def test_the_users_own_items_are_listed_and_exit_zero(self):
        self.source()
        self.sync()
        for tool in TOOLS:
            self.user_server(tool, "mine")
        for folder in (".agents/skills", ".claude/skills", ".gemini/config/skills"):
            self.skill(self.env.home / folder / "my-skill")
        code, data = self.status()
        self.assertEqual(code, 0)
        rows = {tuple(r[f] for f in NAMES): brief(r) for r in data["changes"]}
        mine = ("local_only", False, "none", "none")
        expected = {(t, "mcp", "mine"): mine for t in TOOLS}
        expected |= {(t, "skills", "my-skill"): mine for t in TOOLS}
        self.assertEqual(rows, expected)
        self.assertEqual(self.run_command("status", "--quiet"), (0, "", ""))
        self.assertIn("only in this tool: mine", self.run_command("status")[1])

    def test_instructions_without_a_shared_file_are_unmanaged(self):
        self.source()
        self.sync()
        self.source(text=None)
        for owned in (True, False):
            with self.subTest(owned=owned):
                if not owned:
                    for tool in TOOLS:
                        self.disown(tool, Kind.INSTRUCTIONS)
                code, data = self.status()
                self.assertEqual(code, 0)
                found = {tuple(r[f] for f in NAMES): brief(r) for r in data["changes"]}
                row = ("local_only", owned, "none", "none")
                self.assertEqual(
                    found, {(t, "instructions", "instructions"): row for t in TOOLS}
                )


class SkippedItemTests(StatusCase):
    """Stored items that the neutral reader skips and that nothing else names."""

    MINE = ("local_only", False, "none", "none")
    SKIPPED = {"enabled": False, "note": "stored-text"}  # no command and no address
    FOLDERS = (".agents/skills", ".claude/skills", ".gemini/config/skills")

    def setUp(self) -> None:
        super().setUp()
        self.source()
        self.sync()

    def manifest(self, *paths: str) -> None:
        document = {"entries": [{"path": path} for path in paths]}
        (self.env.home / ".gemini/config/skills.json").write_text(json.dumps(document), "utf-8")

    def assert_only(self, expected: set[tuple]) -> None:
        code, data = self.status()
        rows = {tuple(r[f] for f in NAMES): brief(r) for r in data["changes"]}
        self.assertEqual((code, rows), (0, dict.fromkeys(expected, self.MINE)))
        self.assertEqual(len(data["changes"]), len(expected), "two rows for one item")
        self.assertEqual(self.run_command("status", "--quiet"), (0, "", ""))

    def test_a_server_entry(self):
        for tool in TOOLS:
            self.write_servers(tool, {"hidden": self.SKIPPED})
        self.assert_only({(tool, "mcp", "hidden") for tool in TOOLS})
        for tool in TOOLS:
            with self.subTest(tool=tool):
                row = self.rows("--details", "--tool", tool)[(tool, "mcp", "hidden")]
                self.assertIn(f"-{report.UNSHOWN_ENTRY}", row["details"]["diff"])
                self.assertNotIn("stored-text", json.dumps(row))
                text = self.run_command("status", "--details", "--tool", tool)[1]
                self.assertIn("hidden: local only, not owned by all-agents", text)
                self.assertNotIn("stored-text", text)

    def test_a_skill_link_without_a_target(self):
        for folder in self.FOLDERS:
            self.link_to_nowhere(self.env.home / folder / "gone")
        self.assert_only({(tool, "skills", "gone") for tool in TOOLS})

    def test_a_manifest_entry_without_a_folder(self):
        self.manifest((self.root / "gone").as_posix())
        self.assert_only({("agy", "skills", "gone")})
        row = self.rows("--details")[("agy", "skills", "gone")]
        self.assertIn(f"-{report.UNSHOWN_ENTRY}", row["details"]["diff"])

    def test_files_and_reserved_folders_are_no_skills(self):
        for folder in self.FOLDERS:
            (self.env.home / folder).mkdir(parents=True, exist_ok=True)
            (self.env.home / folder / "notes.txt").write_text("x", "utf-8")
        self.link_to_nowhere(self.env.home / ".claude/skills/.trash")
        self.skill(self.env.home / ".claude/skills/synced")
        self.assert_only(set())

    def test_one_that_the_shared_config_leaves_out_has_no_row(self):
        for tool in TOOLS:
            self.write_servers(tool, {"hidden": self.SKIPPED})
        for folder in self.FOLDERS:
            self.link_to_nowhere(self.env.home / folder / "gone")
        for tool in TOOLS:
            others = [t for t in TOOLS if t != tool]
            with self.subTest(tool=tool):
                self.source(
                    servers={"hidden": {"command": "c", "tools": others}},
                    skills=("gone",),
                    exclude={tool: ["gone"]},
                    off=others,
                )
                self.assertEqual(self.rows("--tool", tool), {})

    def test_a_kind_that_cannot_be_read_has_only_its_own_row(self):
        self.link_to_nowhere(self.env.home / ".gemini/config/skills/gone")
        (self.env.home / ".gemini/config/skills.json").write_text("{broken", "utf-8")
        _code, data = self.status()
        (row,) = data["changes"]
        self.assertEqual((row["tool"], row["kind"], row["name"]), ("agy", "skills", None))

    def test_an_adapter_that_cannot_list_its_items_shows_what_the_reader_returns(self):
        self.write_servers("codex", {"hidden": self.SKIPPED, "mine": {"command": "c"}})
        with mock.patch.object(CodexAdapter, "raw_keys", ToolAdapter.raw_keys):
            self.assert_only({("codex", "mcp", "mine")})

    @unittest.skipUnless(os.path.normcase("A") == "a", "needs a file system that ignores case")
    def test_a_name_in_another_case_is_one_skill(self):
        for folder in self.FOLDERS:
            self.link_to_nowhere(self.env.home / folder / "demo")
        self.manifest((self.root / "Demo").as_posix())
        rows = self.rows()
        self.assertEqual(sorted(key[0] for key in rows), sorted(TOOLS))
        self.source(skills=("Demo",))
        self.assertEqual({key[1:] for key in self.rows()}, {("skills", "Demo")})


class ExcludedTests(StatusCase):
    """Items the shared config leaves out for one tool on purpose."""

    def test_an_unowned_one_is_not_reported_and_an_owned_one_is(self):
        servers = {"a": {"command": "a"}}
        for tool in TOOLS:
            others = [t for t in TOOLS if t != tool]
            with self.subTest(tool=tool):
                self.setUp()
                self.source(servers=servers, skills=("one",))
                self.sync()
                self.source(
                    servers={"a": {"command": "a", "tools": others}},
                    skills=("one",),
                    exclude={tool: ["one"]},
                )
                rows = self.rows("--tool", tool)
                self.assertEqual(
                    brief(rows[(tool, "mcp", "a")]), ("local_only", True, "remove", "sync")
                )
                action = {"codex": "update", "opencode": "none"}.get(tool, "remove")
                advice = "resolve" if tool == "opencode" else "sync"
                self.assertEqual(
                    brief(rows[(tool, "skills", "one")]),
                    ("local_only", True, action, advice),
                )
                self.disown(tool, Kind.MCP)
                self.disown(tool, Kind.SKILLS)
                without_ownership = self.rows("--tool", tool, "--details")
                if tool in ("codex", "opencode"):
                    (row,) = without_ownership.values()
                    self.assertEqual(brief(row), ("local_only", False, action, advice))
                    if tool == "opencode":
                        self.assertIn("ineffective: folder shared with codex", row["blockers"])
                    else:
                        self.assertIn("shared entry stays", " ".join(row["details"]["diff"]))
                else:
                    self.assertEqual(without_ownership, {})

    def test_a_blocked_withdrawal_has_no_action_and_says_why(self):
        self.source(skills=("one",))
        self.sync()
        entry = self.paths("claude").skills_dir / "one"
        fsops.remove_link(entry)
        self.skill(entry)  # now the user's own folder
        self.source(skills=("one",), exclude={"claude": ["one"]})
        code, data = self.status("--tool", "claude")
        self.assertEqual(code, 2)
        (row,) = data["changes"]
        self.assertEqual(brief(row), ("local_only", True, "none", "inspect"))
        self.assertEqual(len(row["blockers"]), 1)

    def test_a_ledger_only_withdrawal_alone_exits_zero_and_gives_advice(self):
        self.source(skills=("one",))
        self.sync()
        self.source(skills=("one",), exclude={"codex": ["one"]})
        skill = self.paths("codex").skills_dir / "one" / "SKILL.md"
        self.paths("codex").mcp.write_text(
            f"[[skills.config]]\npath = {json.dumps(str(skill))}\nenabled = false\n", "utf-8"
        )
        code, data = self.status("--details")
        self.assertEqual(code, 0)
        (row,) = data["changes"]
        self.assertEqual(brief(row), ("local_only", True, "none", "sync"))
        self.assertIn("(only the ownership record would change)", row["details"]["diff"])
        self.assertEqual(self.run_command("status", "--quiet"), (0, "", ""))


class SkillInTwoPlacesTests(StatusCase):
    """A skill listed in a manifest, and a folder of the user's with the same name."""

    MANIFEST = "~/.gemini/config/skills.json"
    OWN = "/.gemini/config/skills/one"

    def details(self, tool: str = "agy") -> tuple[dict, list[str], str]:
        row = self.rows("--details", "--tool", tool)[(tool, "skills", "one")]
        paths = [path.replace("\\", "/") for path in row["details"]["paths"]]
        return row, paths, "\n".join(row["details"]["diff"]).replace("\\", "/")

    def test_the_users_folder_is_not_shown_as_what_sync_removes(self):
        others = tuple(tool for tool in TOOLS if tool != "agy")
        self.source(skills=("one",), off=others)
        self.sync()
        own = self.skill(self.env.home / ".gemini" / "config" / "skills" / "one")
        for options in ({}, {"skills": ("one",), "exclude": {"agy": ["one"]}}):
            with self.subTest(options=options):
                self.source(off=others, **options)
                row, paths, diff = self.details()
                self.assertEqual(brief(row), ("local_only", True, "remove", "sync"))
                self.assertEqual(paths, [self.MANIFEST])
                self.assertNotIn(self.OWN, diff)
                self.assertIn("\n-", diff)  # still a removal
        self.sync()
        self.assertTrue((own / "SKILL.md").is_file())
        self.assertEqual(self.rows(), {})  # left out on purpose, and now only the user's own

    def test_while_the_skill_is_wanted_the_folder_is_a_blocker_and_not_a_change(self):
        self.source(skills=("one",))
        self.sync()
        self.skill(self.env.home / ".gemini" / "config" / "skills" / "one")
        row, _paths, diff = self.details()
        self.assertEqual(brief(row), (None, True, "none", "inspect"))
        self.assertEqual(diff, "")

    def test_a_removal_that_does_touch_the_folder_entry_names_it(self):
        self.source(skills=("one",))
        self.sync()
        source = (self.env.config_dir / "skills" / "one").as_posix()
        self.source(skills=("one",), exclude={tool: ["one"] for tool in TOOLS})
        entries = {
            "agy": [source, self.MANIFEST],
            "claude": ["~/.claude/skills/one"],
            "codex": ["~/.agents/skills/one"],
            "opencode": ["~/.agents/skills/one"],
        }
        for tool, expected in entries.items():
            with self.subTest(tool=tool):
                row, paths, diff = self.details(tool)
                self.assertEqual(row["sync_action"], "remove")
                self.assertEqual(paths, expected)
                self.assertIn(f"-skill folder: {source}", diff)


class FullPlanTests(StatusCase):
    """`status` shows the plan of a plain `sync`, whatever `--tool` filters."""

    def test_the_filter_does_not_change_what_a_row_says(self):
        self.source(skills=("one", "two"))
        self.sync()
        self.source(skills=("one", "two"), exclude={"codex": ["one"], "opencode": ["two"]})
        full = self.rows()
        self.assertEqual({k[0] for k in full}, {"codex", "opencode"})
        for tool in ("codex", "opencode"):
            own = {key: row for key, row in full.items() if key[0] == tool}
            self.assertEqual(self.rows("--tool", tool), own)

    def test_a_removal_by_one_tool_is_announced_for_the_other_reader_of_the_folder(self):
        self.source(skills=("one",))
        self.sync()
        self.disown("codex", Kind.SKILLS)
        self.source()
        rows = self.rows()
        self.assertEqual(
            brief(rows[("codex", "skills", "one")]), ("local_only", False, "remove", "sync")
        )
        self.sync()
        self.assertEqual(self.rows(), {})

    def test_a_tool_that_sync_skips_has_no_rows(self):
        self.source(servers={"a": {"command": "a"}}, off=("codex",))
        config = self.env.config_dir / SOURCE_CONFIG_NAME
        text = config.read_text("utf-8")
        config.write_text(text.replace("[tools.claude]\nenabled = true\nskills_exclude = []\n", ""))
        (self.env.home / ".gemini" / "config").rmdir()
        (self.env.home / ".gemini").rmdir()
        _code, data = self.status()
        self.assertEqual({r["tool"] for r in data["changes"]}, {"opencode"})
        states = {t["id"]: t["state"] for t in data["tools"]}
        self.assertEqual((states["codex"], states["claude"]), ("disabled", "disabled"))
        self.assertEqual(states["agy"], "not installed")
        self.sync()
        self.assertEqual(self.rows(), {})  # and sync did the rest


class UnlistedToolTests(StatusCase):
    """An installed tool without a table in config.toml, against one that is switched off."""

    def unlist(self, *tools: str) -> None:
        listed = {tool: ToolSettings() for tool in TOOLS if tool not in tools}
        text = render_source_config(listed)
        (self.env.config_dir / SOURCE_CONFIG_NAME).write_text(text, "utf-8")

    def tool(self, tool: str) -> tuple[dict, int, list]:
        code, data = self.status("--tool", tool)
        (shown,) = data["tools"]
        return shown, code, data["changes"]

    def test_it_is_disabled_and_a_warning_says_how_to_include_it(self):
        for tool in TOOLS:
            with self.subTest(tool=tool):
                self.source(off=(tool,))
                explicit, *result = self.tool(tool)
                self.assertEqual((explicit["state"], explicit["warnings"]), ("disabled", []))
                self.unlist(tool)
                unlisted, *same_result = self.tool(tool)
                (warning,) = unlisted.pop("warnings")
                self.assertIn("not listed in config.toml", warning)
                self.assertIn(f"[tools.{tool}] with enabled = true", warning)
                del explicit["warnings"]
                self.assertEqual((unlisted, same_result), (explicit, result))
                self.assertEqual(result, [0, []])
                code, out, _err = self.run_command("status", "--tool", tool)
                self.assertEqual(code, 0)
                self.assertIn(f"  warning: {warning}\n", out)
                self.assertEqual(self.run_command("status", "--quiet", "--tool", tool), (0, "", ""))

    def test_a_tool_that_is_listed_or_not_installed_gives_no_warning(self):
        self.source()
        self.assertEqual({w for t in TOOLS for w in self.tool(t)[0]["warnings"]}, set())
        shutil.rmtree(self.env.home / ".gemini")
        self.unlist("agy")
        shown, *_ = self.tool("agy")
        self.assertEqual((shown["state"], shown["warnings"]), ("not installed", []))


class BlockedTests(StatusCase):
    def test_a_conflict_does_not_hide_the_other_changes_of_its_kind(self):
        self.source(servers={"mine": {"command": "shared-cmd"}, "new": {"command": "n"}})
        for tool in TOOLS:
            self.user_server(tool, "mine")
        rows = self.rows()
        for tool in TOOLS:
            with self.subTest(tool=tool):
                blocked = rows[(tool, "mcp", "mine")]
                self.assertEqual(brief(blocked), ("different", False, "none", "resolve"))
                self.assertEqual(len(blocked["blockers"]), 1)
                self.assertEqual(
                    brief(rows[(tool, "mcp", "new")]), ("shared_only", False, "add", "sync")
                )
        self.sync(expect=3)
        left = {key: brief(row) for key, row in self.rows().items()}
        self.assertEqual(
            left, {(t, "mcp", "mine"): ("different", False, "none", "resolve") for t in TOOLS}
        )

    def test_a_missing_cli_blocks_the_change_and_quiet_does_not_say_sync(self):
        self.source(servers={"a": {"command": "a"}})
        self.env.environ["ALL_AGENTS_CLAUDE_BIN"] = str(self.root / "gone")
        self.env.environ["PATH"] = ""
        row = self.rows("--tool", "claude")[("claude", "mcp", "a")]
        self.assertEqual(brief(row), ("shared_only", False, "none", "resolve"))
        self.assertIn("CLI was not found", row["blockers"][0])
        self.source(servers={"a": {"command": "a", "tools": ["claude"]}}, text=None)
        code, out, err = self.run_command("status", "--quiet")
        self.assertEqual((code, out, len(err.splitlines())), (0, "", 1))
        self.assertIn("(claude)", err)
        self.assertNotIn("sync", err)

    def test_an_equal_item_with_a_blocker_is_an_issue_only_row(self):
        self.source()
        self.sync()
        (self.env.home / ".codex" / "AGENTS.override.md").write_text("mine\n", "utf-8")
        code, data = self.status()
        self.assertEqual(code, 2)
        (row,) = data["changes"]
        self.assertEqual(brief(row), (None, True, "none", "inspect"))
        self.assertEqual((row["tool"], row["name"]), ("codex", "instructions"))
        self.assertIsNotNone(row["id"])
        self.assertTrue(row["blockers"])


class UnreadableTests(StatusCase):
    def test_one_kind_wide_row_and_no_guessed_members(self):
        self.source(servers={"a": {"command": "a"}, "b": {"command": "b"}})
        self.sync()
        for tool in TOOLS:
            self.break_mcp(tool)
        code, data = self.status("--details")
        self.assertEqual(code, 2)
        self.assertEqual(sorted(r["tool"] for r in data["changes"]), sorted(TOOLS))
        for row in data["changes"]:
            self.assertEqual((row["id"], row["name"], row["owned"]), (None, None, None))
            self.assertEqual(brief(row), ("unreadable", None, "none", "inspect"))
            self.assertTrue(row["blockers"])
            self.assertTrue(row["details"]["paths"])

    def test_an_unreadable_item_is_summarised_once(self):
        """The direction of an item that cannot be read is a guess, so the text leaves it out."""
        self.source(text=None, servers={"a": {"command": "a"}})
        for tool in TOOLS:
            self.paths(tool).mcp.mkdir(parents=True)
        rows = self.rows()
        for tool in TOOLS:
            with self.subTest(tool=tool):
                self.assertEqual(rows[(tool, "mcp", "a")]["state"], "unreadable")
                code, out, _err = self.run_command("status", "--tool", tool)
                self.assertEqual(code, 2)
                self.assertIn("    unreadable: a\n", out)
                self.assertNotIn("sync would", out)

    def test_a_present_file_that_is_no_file_is_not_absent(self):
        self.source()
        path = self.paths("codex").instructions
        path.mkdir(parents=True)
        row = self.rows("--tool", "codex")[("codex", "instructions", "instructions")]
        self.assertEqual(row["state"], "unreadable")


class QuietTests(StatusCase):
    def quiet(self) -> str:
        code, out, err = self.run_command("status", "--quiet")
        self.assertEqual((code, out), (0, ""))
        self.assertLessEqual(len(err.splitlines()), 1)
        return err

    def test_the_most_urgent_problem_wins(self):
        self.source(servers={"mine": {"command": "a"}, "new": {"command": "n"}})
        self.assertIn("run `all-agents sync`", self.quiet())
        self.user_server("codex", "mine")
        line = self.quiet()
        self.assertIn("(codex)", line)
        self.assertNotIn("sync", line)
        self.break_mcp("agy")
        line = self.quiet()
        self.assertIn("cannot be read (agy)", line)
        self.assertNotIn("sync", line)
        self.leave_unfinished()
        line = self.quiet()
        self.assertIn("undo --recover", line)
        self.assertNotIn("sync", line)

    def leave_unfinished(self) -> None:
        self.addCleanup(mock.patch.stopall)
        operation = [
            {
                "id": "demo-op",
                "state": "needs_inspection",
                "affected": [{"tool": "claude", "kind": "mcp"}],
                "unknown_scope": False,
            }
        ]
        mock.patch(
            "one_setup_all_agents.commands.status._unfinished_operations", return_value=operation
        ).start()

    def test_it_cannot_be_combined_with_a_longer_output(self):
        self.source()
        for flag in ("--json", "--details"):
            with self.subTest(flag=flag), contextlib.redirect_stderr(io.StringIO()) as err:
                with self.assertRaises(SystemExit) as stop:
                    self.run_command("status", "--quiet", flag)
                self.assertEqual(stop.exception.code, 2)
                self.assertIn("--quiet cannot be combined", err.getvalue())

    def test_an_unfinished_operation_ignores_the_tool_filter_and_asks_for_recovery(self):
        self.source(servers={"new": {"command": "n"}})
        self.leave_unfinished()
        code, data = self.status("--tool", "codex")
        self.assertEqual(code, 2)
        self.assertEqual([t["id"] for t in data["tools"]], ["codex"])
        self.assertEqual([op["id"] for op in data["unfinished_operations"]], ["demo-op"])
        self.assertEqual({r["recommendation"] for r in data["changes"]}, {"recover"})
        self.assertEqual({r["sync_action"] for r in data["changes"]}, {"add"})


class ToolFilterTests(StatusCase):
    def test_it_is_repeatable_and_filters_tools_and_changes(self):
        self.source()
        _code, data = self.status("--tool", "codex", "--tool", "agy")
        self.assertEqual({t["id"] for t in data["tools"]}, {"codex", "agy"})
        self.assertEqual({r["tool"] for r in data["changes"]}, {"codex", "agy"})

    def test_an_unknown_tool_is_an_error(self):
        self.source()
        code, out, err = self.run_command("status", "--tool", "nope")
        self.assertEqual((code, out), (1, ""))
        self.assertIn("unknown tool 'nope'; valid tools: agy, claude", err)
        code, data = self.status("--tool", "nope")
        self.assertEqual((code, data["changes"]), (1, []))
        self.assertIn("unknown tool", data["error"])


class ChangesFieldTests(StatusCase):
    def test_it_is_there_and_empty_when_there_is_nothing_to_compare(self):
        code, data = self.status()  # not initialised
        self.assertEqual((code, data["changes"]), (1, []))
        self.source()
        (self.env.config_dir / SOURCE_CONFIG_NAME).write_text("broken [", "utf-8")
        code, data = self.status()
        self.assertEqual((code, data["changes"]), (1, []))
        self.source()
        self.env.state_dir.mkdir()
        (self.env.state_dir / "ledger.json").write_text("{broken", "utf-8")
        code, data = self.status()
        self.assertEqual((code, data["changes"]), (1, []))

    def test_the_id_reaches_the_output_and_finds_the_item_of_a_masked_name(self):
        token = "ghp_" + "a1" * 12
        self.source()
        self.user_server("claude", token)
        code, out, _err = self.run_command("status", "--json", "--tool", "claude")
        self.assertNotIn(token, out)
        (row,) = [r for r in json.loads(out)["changes"] if r["kind"] == "mcp"]
        self.assertEqual(row["name"], "***")
        self.assertEqual(row["id"], item_id(ItemRef("claude", Kind.MCP, token)))

    def test_two_items_whose_names_mask_alike_have_two_ids(self):
        self.source()
        entry = {"command": "c"}
        self.write_servers("agy", {"ghp_" + "a1" * 12: entry, "ghp_" + "b2" * 12: entry})
        _code, data = self.status("--tool", "agy")
        ids = [r["id"] for r in data["changes"] if r["kind"] == "mcp"]
        self.assertEqual(len(set(ids)), 2)

    def test_a_name_with_nul_is_reported_without_an_id(self):
        self.source()
        self.write_servers("agy", {"a\0b": {"command": "c"}})
        _code, data = self.status("--tool", "agy")
        (row,) = [r for r in data["changes"] if r["kind"] == "mcp"]
        self.assertEqual((row["id"], row["state"]), (None, "unreadable"))


class ReadOnlyTests(StatusCase):
    FLAGS = ((), ("--details",), ("--json",), ("--json", "--details"), ("--quiet",))

    def test_status_changes_no_byte_of_the_home_the_config_or_the_state(self):
        self.source()
        before = self.everything()
        for flags in self.FLAGS:
            self.run_command("status", *flags)
        self.assertEqual(self.everything(), before)
        self.assertFalse(self.env.state_dir.exists())

        self.source(servers={"a": {"command": "a"}, "b": {"command": "b"}}, skills=("one", "two"))
        self.sync()
        self.source(
            text="# Other\n", servers={"a": {"command": "x"}}, skills=("one",),
            exclude={"codex": ["one"]},
        )
        self.break_mcp("agy")
        before = self.everything()
        self.assertTrue(any(name.startswith("state/") for name in before))
        for flags in self.FLAGS:
            with self.subTest(flags=flags):
                self.run_command("status", *flags)
                self.assertEqual(self.everything(), before)


class MaskingTests(StatusCase):
    """No output path shows a credential, wherever a tool's own files or the source hold one."""

    TOKEN = "ghp_" + "a1b2" * 8
    PLAIN = "hunter2-plain"
    OPAQUE = "a1b2c3d4e5f6g7h8i9j0k1l2m3n4o5p6"  # a secret only as a whole word: no known prefix

    def outputs(self) -> dict[tuple, str]:
        flags = ((), ("--details",), ("--json",), ("--json", "--details"), ("--quiet",))
        return {f: "".join(map(str, self.run_command("status", *f)[1:])) for f in flags}

    def assert_hidden(self, *secrets: str) -> None:
        for flags, text in self.outputs().items():
            for secret in (*secrets, str(self.env.home), json.dumps(str(self.env.home))[1:-1]):
                self.assertNotIn(secret, text, flags)

    def test_the_instruction_corpus(self):
        self.source(text="# Shared\n")
        self.sync()
        for raw, masked in mask_corpus.TEXT_CASES:
            with self.subTest(raw=raw):
                self.paths("codex").instructions.write_bytes(raw.encode("utf-8"))
                rows = self.rows("--details", "--tool", "codex")
                diff = rows[("codex", "instructions", "instructions")]["details"]["diff"]
                shown = [line[1:] for line in diff if line[:1] == "-" and line[:3] != "---"]
                self.assertEqual(shown, masked.splitlines())
                if raw != masked:
                    for flags, text in self.outputs().items():
                        self.assertNotIn(raw, text, flags)

    def test_the_argument_corpus(self):
        self.source()
        for raw, masked in mask_corpus.ARGV_CASES:
            hidden = [a for a, b in zip(raw, masked, strict=True) if a != b and a != "-123"]
            for tool in TOOLS:
                with self.subTest(raw=raw, tool=tool):
                    entry = {"command": "c", "args": raw}
                    if tool == "opencode":
                        entry = {"type": "local", "command": ["c", *raw]}
                    self.write_servers(tool, {"mine": entry})
                    rows = self.rows("--details", "--tool", tool)
                    diff = "\n".join(rows[(tool, "mcp", "mine")]["details"]["diff"])
                    for value in hidden:
                        self.assertNotIn(json.dumps(value), diff)

    def test_credentials_in_every_place_a_tool_can_hold_one(self):
        self.source(text=f"# Shared\nuse {self.TOKEN}\n", servers={"mine": {"command": "c"}})
        for tool in TOOLS:
            values = {
                self.TOKEN: {"command": "c"},
                "mine": {"command": "c", "args": ["--token", self.PLAIN, self.TOKEN]},
                "remote": {"url": f"https://user:{self.PLAIN}@demo.example.test/?token={self.TOKEN}"},
            }
            if tool == "opencode":
                values = {
                    self.TOKEN: {"type": "local", "command": ["c"]},
                    "mine": {"type": "local", "command": ["c", "--token", self.PLAIN]},
                    "remote": {"type": "remote", **values["remote"]},
                }
            self.write_servers(tool, values)
            path = self.paths(tool).instructions
            path.write_text(f"key {self.TOKEN}\npassword={self.PLAIN}\n", "utf-8")
        for folder in (".agents/skills", ".claude/skills", ".gemini/config/skills"):
            self.skill(self.env.home / folder / self.TOKEN)
            self.skill(self.env.home / folder / self.OPAQUE)
        self.assert_hidden(self.TOKEN, self.PLAIN, self.OPAQUE)

    def test_a_credential_like_name_of_an_entry_the_reader_skips(self):
        self.source()
        for tool in TOOLS:
            self.write_servers(tool, {self.TOKEN: {"note": self.PLAIN}, self.OPAQUE: {"note": "x"}})
        for folder in (".agents/skills", ".claude/skills", ".gemini/config/skills"):
            self.link_to_nowhere(self.env.home / folder / self.TOKEN)
            self.link_to_nowhere(self.env.home / folder / self.OPAQUE)
        document = {"entries": [{"path": f"nowhere/{self.TOKEN}x"}]}
        (self.env.home / ".gemini/config/skills.json").write_text(json.dumps(document), "utf-8")
        _code, data = self.status()
        names = [(r["tool"], r["kind"]) for r in data["changes"] if r["name"] == "***"]
        self.assertEqual({(t, k): names.count((t, k)) for t, k in names}, {
            **{(tool, kind): 2 for tool in TOOLS for kind in ("mcp", "skills")},
            ("agy", "skills"): 3,
        })
        self.assert_hidden(self.TOKEN, self.PLAIN, self.OPAQUE)

    def test_credentials_in_an_error(self):
        self.source()
        for path in (self.paths(tool).mcp for tool in TOOLS):
            path.write_text(f"{{broken {self.TOKEN}", "utf-8")
        self.assert_hidden(self.TOKEN)
        code, out, err = self.run_command("status", "--tool", self.TOKEN)
        self.assertEqual(code, 1)
        self.assertNotIn(self.TOKEN, out + err)


class CoarseAdapter(DemoToolAdapter):
    """The same tool from a contributor who did not write the two optional methods yet."""

    raw_member = ToolAdapter.raw_member
    owned_view = ToolAdapter.owned_view


class DropInTests(StatusCase):
    """An adapter without `raw_member` keeps its coarse summary, and one row explains exit 2."""

    TOOL = DemoToolAdapter.id

    def setUp(self) -> None:
        super().setUp()
        registry = (*adapters.ADAPTERS, CoarseAdapter)
        patcher = mock.patch.object(adapters, "ADAPTERS", registry)
        patcher.start()
        self.addCleanup(patcher.stop)
        shutil.rmtree(self.env.home)  # only the demo tool is in this home
        (self.env.home / ".demo-tool").mkdir(parents=True)

    def source(self, **options) -> None:
        super().source(off=TOOLS, **options)
        with (self.env.config_dir / SOURCE_CONFIG_NAME).open("a", encoding="utf-8") as config:
            config.write(f"\n[tools.{self.TOOL}]\nenabled = true\n")

    def compat(self) -> tuple[int, dict[str, dict], dict[str, str]]:
        code, data = self.status("--details")
        for row in data["changes"]:
            self.assertEqual((row["id"], row["name"], row["owned"]), (None, None, None))
        (tool,) = [t for t in data["tools"] if t["id"] == self.TOOL]
        states = {kind: info["state"] for kind, info in tool["kinds"].items()}
        return code, {row["kind"]: row for row in data["changes"]}, states

    def test_global_disable_coarse_absence_is_unverified(self):
        self.source(text=None, servers={"held": {"command": "run", "enabled": False}})
        code, data = self.status("--tool", self.TOOL, "--details")
        self.assertIn("held: unverified", str(data["tools"]))
        self.assertNotIn("absent, not installed", str(data["tools"]))

    def test_disable_without_mcp_capability_uses_kind_row(self):
        self.source(text=None, servers={"held": {"command": "run", "disabled_for": [self.TOOL]}})
        with (
            mock.patch.object(CoarseAdapter, "raw_member", DemoToolAdapter.raw_member),
            mock.patch.object(CoarseAdapter, "capabilities", frozenset()),
        ):
            code, rows, _ = self.compat()
            self.assertEqual(code, 2)
            self.assertIn("disabled_for", str(rows["mcp"]["blockers"]))

    def test_disable_legacy_selection(self):
        self.source(text=None, servers={"held": {"command": "run", "disabled_for": [self.TOOL]}})
        code, rows, _ = self.compat()
        self.assertEqual(code, 2)
        self.assertIn("disabled_for", str(rows["mcp"]["blockers"]))
        ref = ItemRef(self.TOOL, Kind.MCP, "held")
        for selector in ("held", item_id(ref)):
            code, out, _ = self.run_command(
                "resolve", "--tool", self.TOOL, "--preview", "--json", "--item", selector
            )
            self.assertEqual(code, 3, out)
            self.assertEqual(json.loads(out)["choices"][0]["actions"], ["skip"])

    def test_the_directions_and_the_summary(self):
        self.source(servers={"a": {"command": "a"}}, skills=("one",))
        code, rows, states = self.compat()
        self.assertEqual(code, 2)
        self.assertEqual({k: r["sync_action"] for k, r in rows.items()},
                         {"instructions": "add", "mcp": "add", "skills": "add"})
        self.assertEqual(set(states.values()), {"differs"})
        self.sync()
        self.assertEqual(self.compat(), (0, {}, dict.fromkeys(states, "in sync")))

    def test_what_it_owns_is_never_changed_because_nobody_can_tell_who_changed_it(self):
        self.source(servers={"a": {"command": "a"}}, skills=("one",))
        self.sync()
        home = snapshot(self.env.home)
        self.source(servers={"b": {"command": "b"}})
        _code, rows, states = self.compat()
        self.assertEqual({kind: states[kind] for kind in ("mcp", "skills")},
                         {"mcp": "conflict", "skills": "conflict"})
        for kind in ("mcp", "skills"):
            self.assertIn("cannot be told", rows[kind]["blockers"][0])
        self.sync(expect=3)
        left = snapshot(self.env.home)
        document = ".demo-tool/demo-tool.json"
        changed = {p for p in home.keys() | left.keys() if home.get(p) != left.get(p)}
        self.assertEqual(changed, {document})
        servers = json.loads((self.env.home / document).read_text("utf-8"))["mcp_servers"]
        self.assertEqual(sorted(servers), ["a", "b"], "a new item is still added")

    def test_a_conflict_and_the_users_own_items(self):
        self.source(servers={"mine": {"command": "shared-cmd"}})
        self.sync()
        path = self.env.home / ".demo-tool" / "demo-tool.json"
        document = {"mcp_servers": {"mine": {"command": "x"}, "other": {"command": "y"}}}
        path.write_text(json.dumps(document), "utf-8")
        self.disown(self.TOOL, Kind.MCP)
        code, rows, states = self.compat()
        self.assertEqual((code, list(rows), states["mcp"]), (2, ["mcp"], "conflict"))
        self.assertEqual(brief(rows["mcp"]), (None, None, "none", "inspect"))
        self.assertEqual(len(rows["mcp"]["blockers"]), 1)
        self.source()
        self.assertEqual(self.compat()[:2], (0, {}))  # per kind, nothing to do

    def test_an_unreadable_file(self):
        self.source()
        self.sync()
        error = adapters.base.ConfigUnreadable("demo-tool.json cannot be parsed")
        with mock.patch.object(DemoToolAdapter, "read_mcp", side_effect=error):
            code, rows, states = self.compat()
        self.assertEqual((code, states["mcp"]), (2, "unreadable"))
        self.assertEqual(rows["mcp"]["state"], "unreadable")
        self.assertEqual(rows["mcp"]["blockers"], ["demo-tool.json cannot be parsed"])


class AttributionTests(StatusCase):
    def test_descriptions_are_never_read(self):
        """The direction comes from claims and releases, so any wording gives the same rows."""
        self.source(servers={"a": {"command": "a"}})
        self.sync()
        path = self.paths("codex").mcp
        refs = {name: ItemRef("codex", Kind.MCP, name) for name in ("a", "b")}
        plan = Plan(
            [
                EditFile(path, bytes, None, "add a; remove b", releases=(refs["a"],)),
                RunCli(
                    ["x"],
                    ["y"],
                    "remove b",
                    claims=(refs["b"],),
                    subject=refs["b"],
                    storage=self.env.home / "demo.json",
                    wanted="b",
                ),
            ]
        )
        with mock.patch("one_setup_all_agents.commands.status.build_plan", return_value=plan):
            _code, data = self.status("--tool", "codex")
        found = {r["name"]: r["sync_action"] for r in data["changes"]}
        self.assertEqual(found, {"a": "remove", "b": "add"})


class SkillNameTests(StatusCase):
    @unittest.skipUnless(os.path.normcase("A") == "a", "needs a file system that ignores case")
    def test_a_folder_in_another_case_is_the_same_skill(self):
        self.source(skills=("Demo",))
        self.skill(self.env.home / ".claude" / "skills" / "demo")
        rows = self.rows("--tool", "claude")
        self.assertEqual([k[2] for k in rows if k[1] == "skills"], ["Demo"])


if __name__ == "__main__":
    unittest.main()
