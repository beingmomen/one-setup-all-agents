"""`raw_member`, `raw_keys`, `owned_view` and the edit descriptions of the real adapters
(docs/decisions/0024, 0037).

The one-way rule itself is in the contract suite; here are the cases its fixtures do not reach.
"""

import json
import os
import unittest
from dataclasses import replace
from pathlib import Path
from unittest import mock

import _bootstrap  # noqa: F401  (adds src/ to sys.path)
from one_setup_all_agents import adapters
from one_setup_all_agents.adapters._common import left_out
from one_setup_all_agents.adapters.claude_code import RESERVED_SKILL_DIRS
from one_setup_all_agents.drift.model import item_id
from one_setup_all_agents.engine import fsops
from one_setup_all_agents.model import (
    UNKNOWN,
    Conflict,
    EditFile,
    HeaderRef,
    ItemRef,
    Kind,
    LeftOut,
    McpServer,
    Scope,
    SkillRef,
)
from status_support import INSTRUCTIONS_KEY, TOOLS, StatusCase

G = Scope.GLOBAL
LOCAL = McpServer("mine", command="demo-cmd", args=("-v",), env=(("DEMO_MODE", "test"),))


class ItemCase(StatusCase):
    def raw(self, tool: str, kind: Kind, key: str):
        return adapters.get_adapter(tool).raw_member(self.env, G, kind, key)

    def view(self, tool: str, kind: Kind, key: str, desired):
        return adapters.get_adapter(tool).owned_view(
            self.env, G, kind, key, member=self.raw(tool, kind, key), desired=desired
        )

    def entry(self, tool: str, server: McpServer = LOCAL) -> dict:
        """The entry the adapter itself writes for `server`, by applying its own plan."""
        adapter, path = adapters.get_adapter(tool), self.paths(tool).mcp
        path.unlink(missing_ok=True)
        for op in adapter.plan_mcp(self.env, G, {server.name: server}, frozenset()):
            if isinstance(op, EditFile):
                path.write_bytes(op.transform(None))
            elif hasattr(op, "argv"):
                self.assertEqual(self.cli(op.argv), 0)
        return json.loads(self.raw(tool, Kind.MCP, server.name))

    def touched(self, tool: str, desired: McpServer) -> bool:
        """Does the plan want to change this owned entry? A conflict says that it may not."""
        ops = adapters.get_adapter(tool).plan_mcp(
            self.env, G, {desired.name: desired}, frozenset({desired.name})
        )
        return any(
            isinstance(op, Conflict) or getattr(op, "claims", ()) or getattr(op, "releases", ())
            for op in ops
        )


class McpViewTests(ItemCase):
    def test_a_member_the_reader_skips_is_present(self):
        for tool in TOOLS:
            with self.subTest(tool=tool):
                path = self.write_servers(tool, {"mine": {"command": 5}})
                if tool != "codex":
                    doc = json.loads(path.read_text("utf-8"))
                    (doc["mcp"]["servers"] if tool == "opencode" else doc["mcpServers"])["odd"] = 7
                    path.write_text(json.dumps(doc), "utf-8")
                    self.assertEqual(self.raw(tool, Kind.MCP, "odd"), b"7")
                    self.assertFalse(self.view(tool, Kind.MCP, "odd", LOCAL).agrees)
                self.assertEqual(self.raw(tool, Kind.MCP, "mine"), b'{"command": 5}')
                self.assertIsNone(self.raw(tool, Kind.MCP, "other"))

    def test_a_file_that_cannot_be_parsed_proves_nothing(self):
        for tool in TOOLS:
            with self.subTest(tool=tool):
                self.assertIsNone(self.raw(tool, Kind.MCP, "mine"))
                self.break_mcp(tool)
                self.assertIs(self.raw(tool, Kind.MCP, "mine"), UNKNOWN)
                self.assertFalse(self.view(tool, Kind.MCP, "mine", LOCAL).agrees)
                self.assertFalse(self.view(tool, Kind.MCP, "mine", None).agrees)

    def test_a_file_that_cannot_be_opened_proves_nothing(self):
        for tool in TOOLS:
            for name, kind in ((INSTRUCTIONS_KEY, Kind.INSTRUCTIONS), ("mine", Kind.MCP)):
                with self.subTest(tool=tool, kind=kind):
                    self.user_server(tool, "mine")
                    self.paths(tool).instructions.write_text("x", "utf-8")
                    with mock.patch.object(Path, "read_bytes", side_effect=PermissionError):
                        self.assertIs(self.raw(tool, kind, name), UNKNOWN)

    def test_the_view_and_the_plan_agree_on_edited_entries(self):
        """For an owned entry the two answers are the same in both directions."""
        extra = {
            "nothing": {},
            "another command": {"command": ["other"]},
            "a key of the user's own": {"note": "mine"},
            "a default that is spelled out": {"enabled": True, "disabled": False},
            "turned off": {"enabled": False, "disabled": True},
            "an empty table": {"headers": {}},
            "a timeout": {"timeout": {"startup": 1000}, "startup_timeout_sec": 9},
            "another working folder": {"cwd": "elsewhere"},
            "no arguments": {"args": []},
            "an address": {"url": "https://demo.example.test/mcp"},
        }
        servers = (LOCAL, McpServer("mine", command="demo-cmd", args=("-v",), startup_timeout_sec=5))
        for tool in TOOLS:
            for server in servers:
                base = self.entry(tool, server)
                answers = set()
                for title, change in extra.items():
                    with self.subTest(tool=tool, server=server, change=title):
                        if tool != "opencode" and "command" in change:
                            change = {"command": "other"}
                        self.write_document(tool, {**base, **change})
                        agrees = self.view(tool, Kind.MCP, "mine", server).agrees
                        self.assertEqual(agrees, not self.touched(tool, server))
                        answers.add(agrees)
                self.assertEqual(answers, {True, False}, f"{tool}: the cases prove nothing")

    def write_document(self, tool: str, entry: dict) -> None:
        if tool != "codex":
            self.write_servers(tool, {"mine": entry})
            return
        env = entry.pop("env", None)
        entry.pop("headers", None)
        entry.pop("timeout", None)
        entry.pop("disabled", None)
        path = self.write_servers(tool, {"mine": entry})
        if env:
            table = "".join(f"{k} = {json.dumps(v)}\n" for k, v in env.items())
            path.write_text(path.read_text("utf-8") + "[mcp_servers.mine.env]\n" + table, "utf-8")

    def test_a_local_timeout_counts_only_when_the_shared_config_sets_one(self):
        timed = McpServer("mine", command="c", startup_timeout_sec=60)
        plain = McpServer("mine", command="c")
        cases = {
            "codex": {"command": "c", "startup_timeout_sec": 30},
            "opencode": {"type": "local", "command": ["c"], "timeout": {"startup": 30000}},
        }
        for tool, entry in cases.items():
            with self.subTest(tool=tool):
                self.write_servers(tool, {"mine": entry})
                unmanaged = self.view(tool, Kind.MCP, "mine", plain)
                managed = self.view(tool, Kind.MCP, "mine", timed)
                self.assertTrue(unmanaged.agrees)
                self.assertFalse(managed.agrees)
                self.assertNotEqual(unmanaged.basis, managed.basis)

    def test_the_local_side_by_an_earlier_rule(self):
        """`local_view` never looks at the shared config, and answers only for rules it knows."""
        for tool in ("codex", "opencode"):
            with self.subTest(tool=tool):
                adapter = adapters.get_adapter(tool)
                timed = replace(LOCAL, startup_timeout_sec=5)
                self.entry(tool, timed)
                with_it = self.view(tool, Kind.MCP, "mine", timed)
                without = self.view(tool, Kind.MCP, "mine", LOCAL)
                self.assertNotEqual(with_it.basis, without.basis)

                def by(basis, member, adapter=adapter):
                    return adapter.local_view(
                        self.env, G, Kind.MCP, "mine", member=member, basis=basis
                    )

                member = self.raw(tool, Kind.MCP, "mine")
                self.assertEqual(by(with_it.basis, member), with_it.local)
                self.assertIs(by(without.basis, member), UNKNOWN, "that rule never saw the timeout")
                self.assertIs(by("another/rule", member), UNKNOWN)
                self.assertIs(by(with_it.basis, UNKNOWN), UNKNOWN)
                self.assertIsNone(by("another/rule", None), "absent is absent by every rule")
        claude = adapters.get_adapter("claude")
        self.entry("claude")
        member, basis = self.raw("claude", Kind.MCP, "mine"), "another/rule"
        view = claude.local_view(self.env, G, Kind.MCP, "mine", member=member, basis=basis)
        self.assertIs(view, UNKNOWN)

    def test_a_whole_number_is_equal_in_both_spellings(self):
        path = self.write_servers("codex", {"mine": {"command": "c"}})
        path.write_text(path.read_text("utf-8") + "startup_timeout_sec = 60.0\n", "utf-8")
        server = McpServer("mine", command="c", startup_timeout_sec=60)
        self.assertTrue(self.view("codex", Kind.MCP, "mine", server).agrees)
        self.assertFalse(self.touched("codex", server))

    def test_the_layout_of_the_file_is_part_of_the_basis(self):
        bases = set()
        for document in ({"mcp": {"servers": {}}}, {"mcp": {"mine": {"command": ["c"]}}}):
            self.paths("opencode").mcp.write_text(json.dumps(document), "utf-8")
            bases.add(self.view("opencode", Kind.MCP, "mine", LOCAL).basis)
        self.assertEqual(len(bases), 2)

    def test_a_server_the_tool_cannot_hold_is_wanted_absent(self):
        off = McpServer("mine", command="c", enabled=False)
        remote = McpServer(
            "mine", url="https://demo.example.test/", headers=(HeaderRef("X-Demo", "DEMO_VAR"),)
        )
        for tool, server in (("claude", off), ("agy", remote)):
            with self.subTest(tool=tool):
                view = self.view(tool, Kind.MCP, "mine", server)
                self.assertEqual((view.local, view.desired, view.agrees), (None, None, True))
                self.assertFalse(self.touched(tool, server))

    def test_a_conflict_on_an_equal_item_is_allowed(self):
        """An unowned entry with literal headers is left alone, also when the rest is equal."""
        headers = {"X-Demo": "literal"}
        server = McpServer("mine", url="https://demo.example.test/mcp")
        for tool in TOOLS:
            with self.subTest(tool=tool):
                entry = self.entry(tool, server)
                if tool == "codex":
                    path = self.write_servers(tool, {"mine": entry})
                    text = path.read_text("utf-8")
                    path.write_text(text + 'http_headers = {"X-Demo" = "literal"}\n', "utf-8")
                    self.assertTrue(self.view(tool, Kind.MCP, "mine", server).agrees)
                else:
                    self.write_servers(tool, {"mine": {**entry, "headers": headers}})
                ops = adapters.get_adapter(tool).plan_mcp(
                    self.env, G, {"mine": server}, frozenset()
                )
                self.assertEqual([type(op).__name__ for op in ops], ["Conflict"])


class InstructionsViewTests(ItemCase):
    def test_the_exact_bytes_count(self):
        for tool in TOOLS:
            with self.subTest(tool=tool):
                self.assertIsNone(self.raw(tool, Kind.INSTRUCTIONS, INSTRUCTIONS_KEY))
                path = self.paths(tool).instructions
                path.write_bytes(b"# Demo\r\n")
                self.assertEqual(self.raw(tool, Kind.INSTRUCTIONS, INSTRUCTIONS_KEY), b"# Demo\r\n")
                for text, expected in (("# Demo\r\n", True), ("# Demo\n", False)):
                    view = self.view(tool, Kind.INSTRUCTIONS, INSTRUCTIONS_KEY, text)
                    self.assertIs(view.agrees, expected)


class SkillViewTests(ItemCase):
    LINKED = ("claude", "codex", "opencode")

    def setUp(self) -> None:
        super().setUp()
        self.wanted = SkillRef("one", self.skill(self.env.config_dir / "skills" / "one"))

    def place(self, tool: str) -> Path:
        folder = self.paths(tool).skills_dir
        folder.mkdir(parents=True, exist_ok=True)
        return folder / "one"

    def test_a_link_that_leads_nowhere_is_present(self):
        target = self.skill(self.root / "gone")
        for tool in self.LINKED:
            if self.raw(tool, Kind.SKILLS, "one") is None:  # two tools read the same folder
                fsops.create_dir_link(self.place(tool), target)
        os.remove(target / "SKILL.md")
        target.rmdir()
        for tool in self.LINKED:
            with self.subTest(tool=tool):
                self.assertIsInstance(self.raw(tool, Kind.SKILLS, "one"), bytes)
                self.assertFalse(self.view(tool, Kind.SKILLS, "one", self.wanted).agrees)

    def test_a_folder_of_the_user_is_not_the_shared_skill(self):
        for tool in ("agy", "claude", "codex"):  # codex and opencode read the same folder
            with self.subTest(tool=tool):
                self.assertIsNone(self.raw(tool, Kind.SKILLS, "one"))
                self.skill(self.place(tool))
                self.assertIsInstance(self.raw(tool, Kind.SKILLS, "one"), bytes)
                self.assertFalse(self.view(tool, Kind.SKILLS, "one", self.wanted).agrees)

    def test_a_copy_is_compared_by_its_content(self):
        dest = self.place("claude")
        fsops.make_marked_copy(self.wanted.path, dest)
        self.assertTrue(self.view("claude", Kind.SKILLS, "one", self.wanted).agrees)
        (dest / "SKILL.md").write_text("edited", "utf-8")
        self.assertFalse(self.view("claude", Kind.SKILLS, "one", self.wanted).agrees)
        with mock.patch.object(fsops, "tree_hash", side_effect=OSError):
            self.assertIs(self.view("claude", Kind.SKILLS, "one", self.wanted).local, UNKNOWN)

    def test_a_name_that_is_no_folder_name_is_never_looked_up(self):
        for tool in TOOLS:
            for name in ("..", "", ".", "a/b"):
                with self.subTest(tool=tool, name=name):
                    self.assertIs(self.raw(tool, Kind.SKILLS, name), UNKNOWN)

    def manifest(self, *entries: dict) -> None:
        path = self.env.home / ".gemini" / "config" / "skills.json"
        path.write_text(json.dumps({"entries": list(entries)}), "utf-8")

    def test_a_manifest_lists_a_skill_by_its_folder_or_by_the_folder_above(self):
        source = self.wanted.path
        for path, expected in (
            (source, True), (source.parent, True), (self.skill(self.root / "x" / "one"), False),
        ):
            with self.subTest(path=path):
                self.manifest({"path": path.as_posix()})
                view = self.view("agy", Kind.SKILLS, "one", self.wanted)
                self.assertIs(view.agrees, expected)
                ops = adapters.get_adapter("agy").plan_skills(self.env, G, [self.wanted], frozenset())
                self.assertEqual(ops == [], expected)

    def test_a_skill_inside_a_skill_is_not_listed(self):
        outer = self.skill(self.root / "x" / "outer")
        self.skill(outer / "one")
        self.manifest({"path": outer.as_posix()})
        self.assertIsNone(self.raw("agy", Kind.SKILLS, "one"))

    def test_a_broken_manifest_proves_nothing(self):
        (self.env.home / ".gemini" / "config" / "skills.json").write_text("{broken", "utf-8")
        self.assertIs(self.raw("agy", Kind.SKILLS, "one"), UNKNOWN)


class StoredKeysTests(ItemCase):
    """`raw_keys` against the neutral readers: what it adds, and what it must not add."""

    def keys(self, tool: str, kind: Kind):
        return adapters.get_adapter(tool).raw_keys(self.env, G, kind)

    def added(self, tool: str) -> set[str]:
        """The skills that only `raw_keys` names."""
        read = {skill.name for skill in adapters.get_adapter(tool).read_skills(self.env, G)}
        keys = self.keys(tool, Kind.SKILLS)
        self.assertLessEqual(read, keys)
        return keys - read

    def test_an_empty_home_has_no_keys_and_an_unreadable_one_has_unknown_keys(self):
        for tool in TOOLS:
            with self.subTest(tool=tool):
                for kind in (Kind.INSTRUCTIONS, Kind.MCP, Kind.SKILLS):
                    self.assertEqual(self.keys(tool, kind), frozenset())
                self.break_mcp(tool)
                self.assertIs(self.keys(tool, Kind.MCP), UNKNOWN)
                self.paths(tool).instructions.mkdir(parents=True)
                self.assertIs(self.keys(tool, Kind.INSTRUCTIONS), UNKNOWN)
        self.manifest("{broken")
        self.assertIs(self.keys("agy", Kind.SKILLS), UNKNOWN)

    def test_a_skills_folder_adds_only_links_without_a_target(self):
        bare = self.root / "bare"
        bare.mkdir()
        for tool in ("agy", "claude", "codex"):  # codex and opencode read the same folder
            folder = self.paths(tool).skills_dir
            self.link_to_nowhere(folder / "gone")
            fsops.create_dir_link(folder / "live-link", bare)
            (folder / "plain-folder").mkdir()
            (folder / "notes.txt").write_text("x", "utf-8")
        for tool in TOOLS:
            with self.subTest(tool=tool):
                self.assertEqual(self.added(tool), {"gone"})

    def test_a_live_link_to_a_file_is_no_skill(self):
        folder = self.paths("claude").skills_dir
        folder.mkdir(parents=True)
        (self.root / "file").write_text("x", "utf-8")
        try:
            os.symlink(self.root / "file", folder / "file-link")
        except OSError:
            self.skipTest("symlinks are not available here")
        self.assertEqual(self.keys("claude", Kind.SKILLS), frozenset())

    def test_names_that_the_tool_reserves_are_no_skills(self):
        folder = self.paths("claude").skills_dir
        for name in RESERVED_SKILL_DIRS:
            self.link_to_nowhere(folder / name)
        self.assertEqual(self.added("claude"), set())

    def manifest(self, text: str) -> None:
        (self.env.home / ".gemini" / "config" / "skills.json").write_text(text, "utf-8")

    def test_a_manifest_adds_only_entries_without_a_folder(self):
        bare = self.root / "bare"
        bare.mkdir()
        (self.root / "file").write_text("x", "utf-8")
        entries = [
            {"path": (self.root / "gone").as_posix()},
            {"path": "relative/also-gone/", "include_only": ["x"]},
            {"path": bare.as_posix()},
            {"path": (self.root / "file").as_posix()},
            {"path": "nowhere/a\0b"},
            {"path": "nowhere/.."},
            {"path": 5},
            "text",
        ]
        self.manifest(json.dumps({"entries": entries}))
        self.assertEqual(self.added("agy"), {"gone", "also-gone"})


class DescriptionTests(ItemCase):
    def test_an_edit_names_its_masked_items_by_direction(self):
        token = "ghp_" + "a1" * 12
        for tool in ("agy", "codex", "opencode"):
            with self.subTest(tool=tool):
                self.write_document_pair(tool)
                desired = {n: McpServer(n, command="new") for n in ("change", "new", token)}
                (op,) = [
                    op
                    for op in adapters.get_adapter(tool).plan_mcp(
                        self.env, G, desired, frozenset({"change", "drop"})
                    )
                    if isinstance(op, EditFile)
                ]
                self.assertEqual(
                    op.description,
                    "update the MCP servers: add new, ***; update change; remove drop",
                )

    def write_document_pair(self, tool: str) -> None:
        entry = {"type": "local", "command": ["c"]} if tool == "opencode" else {"command": "c"}
        self.write_servers(tool, {"change": entry, "drop": entry})

    def test_the_skills_manifest(self):
        old, new = (
            SkillRef(name, self.skill(self.env.config_dir / "skills" / name)) for name in "ab"
        )
        agy = adapters.get_adapter("agy")
        (op,) = agy.plan_skills(self.env, G, [old], frozenset())
        self.assertEqual(op.description, "update the skills manifest: add a")
        (self.env.home / ".gemini" / "config" / "skills.json").write_bytes(op.transform(None))
        (op,) = agy.plan_skills(self.env, G, [new], frozenset("a"))
        self.assertEqual(op.description, "update the skills manifest: add b; remove a")


class HeldBackCommandTests(StatusCase):
    def test_the_row_of_a_masked_conflict_is_the_exact_item(self):
        name = "a1b2c3d4e5f6g7h8i9j0k1l2m3n4o5p6"  # looks like a secret on a command line
        self.source()
        self.user_server("claude", name)
        self.own("claude", Kind.MCP, name)  # so a sync would remove it
        row = self.rows("--tool", "claude")[("claude", "mcp", "***")]
        self.assertEqual(row["id"], item_id(ItemRef("claude", Kind.MCP, name)))
        self.assertEqual((row["state"], row["sync_action"]), ("local_only", "none"))
        self.assertEqual(len(row["blockers"]), 1)


class LeftOutTests(unittest.TestCase):
    """`_common.left_out`: what of a stored entry the shared config would not get."""

    def left_out(self, entry: dict, fresh: dict | None = None) -> LeftOut:
        def view(held):
            return {key: value for key, value in held.items() if key.startswith("own")}

        return left_out(entry, fresh or {}, ("own_a", "own_b"), view)

    def test_a_field_of_the_shared_config(self):
        for value in (0, False, 5, "x", ["x"], {"b": 0}):
            with self.subTest(value=value):
                name = "own_a.b" if isinstance(value, dict) else "own_a"
                self.assertEqual(self.left_out({"own_a": value}), LeftOut(unread=(name,)))
                self.assertEqual(self.left_out({"own_a": value}, {"own_a": value}), LeftOut())
        for value in (None, "", [], {}):
            with self.subTest(value=value):
                self.assertEqual(self.left_out({"own_a": value}), LeftOut())
                self.assertEqual(self.left_out({"own_a": value}, {"own_a": 5}), LeftOut())

    def test_a_setting_that_only_the_tool_knows(self):
        for value in ("", {}, 0, 5, True, "x", [0]):
            with self.subTest(value=value):
                self.assertEqual(self.left_out({"x": value}), LeftOut(tool_only=("x",)))
        self.assertEqual(self.left_out({"x": []}), LeftOut(tool_only=("x",), empty=("x",)))
        self.assertEqual(self.left_out({"x": False}), LeftOut(tool_only=("x",), off=("x",)))
        nested = self.left_out({"x": {"y": [], "z": None}})
        self.assertEqual(nested, LeftOut(tool_only=("x.y",), empty=("x.y",)))
        self.assertEqual(self.left_out({"x": None}), LeftOut())
        self.assertEqual(self.left_out({}), LeftOut())


if __name__ == "__main__":
    unittest.main()
