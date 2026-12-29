"""The baseline of an owned item: `sync` changes it only while nobody else did (0024, 0027).

The commands run against the four real adapters in a temporary home.
"""

import io
import json
import os
import shutil
import unittest
from unittest import mock

import _bootstrap  # noqa: F401  (adds src/ to sys.path)
from adapter_contract import snapshot
from engine_support import can_make_dir_link
from one_setup_all_agents import adapters
from one_setup_all_agents.cli import main
from one_setup_all_agents.context import CommandContext
from one_setup_all_agents.detect import ProbeResult
from one_setup_all_agents.engine import apply, baseline, fsops, journal, plan
from one_setup_all_agents.engine.clistep import fingerprint
from one_setup_all_agents.model import UNKNOWN, Kind, OwnedView
from status_support import INSTRUCTIONS_KEY, TEXT, TOOLS, StatusCase

KEEP, OLD, NEW = {"command": "keep"}, {"command": "old"}, {"command": "new"}
WAY_OUT = "Make the tool and the shared config equal, then run `all-agents sync`"


class BaselineCase(StatusCase):
    def setUp(self) -> None:
        super().setUp()
        if not can_make_dir_link(self.root):
            self.skipTest("this machine cannot create a directory link")
        self.state = self.env.state_dir

    def baselines(self) -> dict[tuple, dict]:
        return dict(journal.tables(self.state)[journal.BASELINE])

    def operations(self) -> list[str]:
        return [op["id"] for op in journal.list_operations(self.state)]

    def last(self) -> journal.Operation:
        return journal.load(self.state, self.operations()[0])

    def yes(self, *flags: str, expect: int = 0) -> str:
        code, out, err = self.run_command("sync", "--yes", *flags)
        self.assertEqual(code, expect, out + err)
        return out

    def assert_in_sync(self) -> None:
        """Nothing is left to do, not even in the ledger, and every owned item has its baseline."""
        self.assertIn("Nothing to do", self.yes())
        self.assertEqual(self.rows(), {})
        self.assertEqual(self.baselines().keys(), journal.owned_items(self.state))

    def version_1(self) -> None:
        """The state directory as 0.1.2 leaves it: format 1 and no baseline."""
        path = journal.ledger_path(self.state)
        ledger = json.loads(path.read_text("utf-8"))
        ledger["version"] = 1
        del ledger["baseline"]
        path.write_text(json.dumps(ledger), "utf-8")

    def first(self) -> None:
        self.source(servers={"keep": KEEP, "change": OLD, "drop": OLD}, skills=("one", "drop"))
        self.sync()

    def edited(self, **options) -> None:
        """Every kind of change in the shared config at once."""
        servers = {"keep": KEEP, "change": NEW, "new": NEW}
        self.source(text=TEXT + "More.\n", servers=servers, skills=("one", "two"), **options)

    def edit_tool(self, tool: str, name: str = "change", command: str = "by-hand") -> None:
        """Somebody changes one server in the tool's own file."""
        stored = adapters.get_adapter(tool).read_mcp(self.env, adapters.base.Scope.GLOBAL)
        commands = {key: server.command for key, server in stored.items()}
        self.set_commands(tool, {**commands, name: command})

    def set_commands(self, tool: str, commands: dict[str, str]) -> None:
        opencode = {n: {"type": "local", "command": [c]} for n, c in commands.items()}
        plain = {n: {"command": c} for n, c in commands.items()}
        if tool == "claude":  # as its CLI writes them
            plain = {n: {"type": "stdio", "args": [], "env": {}, **e} for n, e in plain.items()}
        self.write_servers(tool, opencode if tool == "opencode" else plain)


class CommonFlowTests(BaselineCase):
    def test_disable_partial_apply_and_undo_leave_the_protected_record_alone(self):
        self.source(text=None, servers={"held": OLD})
        self.sync()
        self.edit_tool("claude", "held")
        key = ("claude", "mcp", "held")
        before = self.baselines()
        self.source(text=None, servers={"held": dict(NEW, disabled_for=["claude"]), "other": KEEP})
        def members():
            adapter = adapters.get_adapter("claude")
            return {name: adapter.raw_member(self.env, adapters.base.Scope.GLOBAL, Kind.MCP, name)
                    for name in ("held", "other")}

        original = members()
        self.sync(expect=3)
        self.assertEqual(members()["held"], original["held"])
        self.assertIsNotNone(members()["other"])
        row = self.rows("--details")[key]
        self.assertTrue(row["owned"])
        self.assertEqual((row["sync_action"], row["recommendation"]), ("none", "inspect"))
        self.assertFalse(row["details"]["diff"])
        self.assertEqual(self.baselines()[key], before[key])
        code, out, err = self.run_command("undo")
        self.assertEqual(code, 0, out + err)
        self.assertEqual(self.baselines(), before)
        self.assertEqual(members(), original)

    def test_global_disable_replan_keeps_one_gap_and_the_edited_member(self):
        self.source(text=None, servers={"change": OLD, "remove": OLD})
        self.sync()
        self.edit_tool("claude")
        off = dict(OLD, enabled=False)
        self.source(text=None, servers={"change": off, "remove": off, "other": dict(NEW, cwd="d")})
        _, data = self.status("--tool", "claude", "--details")
        reasons = data["tools"][0]["kinds"]["mcp"]["reasons"]
        self.assertIn("change: blocked and kept", str(reasons))
        self.assertIn("remove: removal planned", str(reasons))
        self.assertIn("cwd", str(reasons))
        shown = self.yes("--tool", "claude", expect=3)
        self.assertEqual(shown.count("change: disabled in the source"), 1)
        self.assertEqual(shown.count("remove: disabled in the source"), 1)
        self.assertIn(("claude", "mcp", "change"), journal.owned_items(self.state))

    def test_blocked_owned_never_reaches_reconciliation_even_on_replan(self):
        self.source(text=None, servers={"held": OLD, "changed": OLD})
        self.sync()
        self.edit_tool("claude", "changed")
        self.source(
            text=None,
            servers={
                "held": dict(OLD, disabled_for=["claude"]),
                "changed": NEW,
                "independent": KEEP,
            },
        )
        key = ("claude", "mcp", "held")
        before = self.baselines()[key]
        adapter = type(adapters.get_adapter("claude"))
        original = adapter.plan_mcp
        calls = []

        def spy(tool, env, scope, desired, owned):
            calls.append((set(desired), set(owned)))
            return original(tool, env, scope, desired, owned)

        with mock.patch.object(adapter, "plan_mcp", spy):
            self.sync(expect=3)
            self.sync(expect=3)
        self.assertGreaterEqual(len(calls), 4)
        for wanted, owned in calls:
            self.assertNotIn("held", wanted | owned)
        self.assertEqual(before, self.baselines()[key])
        self.assertIn(key, journal.owned_items(self.state))
        self.version_1()
        self.write_servers("claude", {})
        self.yes("--tool", "claude", expect=3)
        self.assertNotIn(key, self.baselines())
        self.assertIn(key, journal.owned_items(self.state))

    """Ordinary use never meets a conflict, in any of the four tools."""

    def test_init_and_then_sync(self):
        for tool in TOOLS:
            path = self.paths(tool).instructions
            path.write_text(TEXT, "utf-8")
            self.set_commands(tool, {"mine": "user-cmd"})
        code, out, err = self.run_command("init", "--yes")
        self.assertEqual(code, 0, out + err)
        self.assertTrue(journal.owned_items(self.state))
        self.assertEqual(self.baselines().keys(), journal.owned_items(self.state))
        self.yes()
        self.assert_in_sync()
        servers = {"mine": {"command": "changed"}, "other": NEW}
        self.source(text=TEXT + "More.\n", servers=servers)
        self.yes()
        self.assert_in_sync()

    def test_a_tool_that_cannot_list_its_items_and_changes_while_init_asks(self):
        with mock.patch.object(type(adapters.get_adapter("codex")), "raw_keys", return_value=UNKNOWN):
            self.test_a_tool_that_changes_while_init_asks()

    def test_a_tool_that_changes_while_init_asks(self):
        """`init` takes over what it showed and nothing else."""
        self.set_commands("codex", {"mine": "user-cmd"})

        def answer(*_args) -> bool:
            self.set_commands("codex", {"mine": "changed"})
            return True

        with mock.patch("one_setup_all_agents.commands.init.confirm", answer):
            code, _out, err = self.run_command("init")
        self.assertEqual(code, 1)
        self.assertIn("files changed during init", err)
        self.assertEqual((journal.owned_items(self.state), self.operations()), (set(), []))

    def test_an_edit_while_init_asks_its_first_question(self):
        """The proposal was made before the edit. It is refused, whatever the person answers next."""
        for tool, text in (("codex", "core\n"), ("opencode", "core\n"), ("claude", "other\n")):
            self.paths(tool).instructions.write_text(text, "utf-8")
        edited, mine = self.paths("opencode").instructions, "core\nedited meanwhile\n"
        for replace_others in "ny":
            with self.subTest(replace_others=replace_others):
                edited.write_text("core\n", "utf-8")

                def answer(prompt: str, replace_others=replace_others) -> str:
                    if "Choose tool" in prompt:
                        edited.write_text(mine, "utf-8")
                        lines = [line for line in prompt.splitlines() if "Codex" in line]
                        return lines[0].strip()[0]
                    return replace_others if "replace the other" in prompt else "y"

                out = io.StringIO()
                context = CommandContext(
                    env=self.env,
                    read_line=answer,
                    run_cli=self.cli,
                    probe=lambda *_args: ProbeResult(0, "1.2.3\n", ""),
                    is_interactive=True,
                    out=out,
                    err=out,
                )
                self.assertEqual(main(["init"], context=context), 1, out.getvalue())
                self.assertIn("nothing was taken over; run `all-agents init` again", out.getvalue())
                self.assertEqual(edited.read_text("utf-8"), mine)
                self.assertEqual((journal.owned_items(self.state), self.operations()), (set(), []))
                self.assertFalse((self.env.config_dir / "config.toml").exists())

    def test_edit_the_shared_config_and_sync(self):
        self.first()
        self.assert_in_sync()
        self.edited()
        self.yes()
        self.assert_in_sync()
        self.source(text=TEXT)  # and take everything away again
        self.yes()
        self.assert_in_sync()

    def test_one_tool_and_later_all(self):
        for tool in TOOLS:
            with self.subTest(tool=tool):
                self.first()
                self.edited()
                self.yes("--tool", tool)
                self.assertFalse({key for key in self.rows() if key[0] == tool})
                self.yes()
                self.assert_in_sync()

    def test_one_kind_and_later_all(self):
        self.first()
        self.edited()
        for kind in ("skills", "mcp", "instructions"):
            self.yes("--only", kind)
        self.assert_in_sync()

    def test_sync_undo_sync(self):
        self.first()
        before = self.baselines()
        self.edited()
        self.yes()
        after = self.baselines()
        self.assertNotEqual(before, after)
        for _ in range(2):
            self.assertEqual(self.run_command("undo")[0], 0)
            self.assertEqual(self.baselines(), before)
            self.yes()
            self.assertEqual(self.baselines(), after)
        self.assert_in_sync()

    def test_a_failed_run_and_then_sync(self):
        self.first()
        before, home = self.baselines(), snapshot(self.env.home)
        self.edited()
        real, calls = apply.atomic_write, []

        def third_write_fails(*args, **kwargs):
            calls.append(args)
            if len(calls) == 3:
                raise OSError("the disk is full")
            return real(*args, **kwargs)

        with mock.patch.object(apply, "atomic_write", third_write_fails):
            code, _out, err = self.run_command("sync", "--yes")
        self.assertEqual(code, 1)
        self.assertIn("everything this run changed was put back", err)
        self.assertEqual((self.baselines(), snapshot(self.env.home)), (before, home))
        self.yes()
        self.assert_in_sync()

    def test_a_clean_state_of_0_1_2(self):
        self.first()
        baselines = self.baselines()
        self.version_1()
        home = snapshot(self.env.home)
        self.yes()  # the first run of the new version
        self.assertEqual((self.baselines(), snapshot(self.env.home)), (baselines, home))
        self.edited()
        self.yes()
        self.assert_in_sync()

    def test_disable_a_tool_and_enable_it_again(self):
        for tool in TOOLS:
            with self.subTest(tool=tool):
                self.first()
                self.edited(off=(tool,))
                self.yes()
                self.edited()
                self.yes()
                self.assert_in_sync()

    def test_exclude_a_skill_and_include_it_again(self):
        self.source(skills=("one",))
        self.sync()
        for tools in (("codex",), ("codex", "opencode"), TOOLS):
            with self.subTest(tools=tools):
                self.source(skills=("one",), exclude={tool: ["one"] for tool in tools})
                self.yes()
                self.assert_in_sync()
                self.source(skills=("one",))
                self.yes()
                self.assert_in_sync()

    def test_a_tool_that_rewrites_its_own_file(self):
        """Codex Desktop did this in #14: other bytes, more settings, the same items."""
        self.first()
        for tool in TOOLS:
            path = self.paths(tool).mcp
            if tool == "codex":
                text = path.read_text("utf-8")
                path.write_text('model = "demo"\n\n' + text + '\n[tui]\ntheme = "dark"\n', "utf-8")
            else:
                document = {"theme": "dark", **json.loads(path.read_text("utf-8"))}
                path.write_text(json.dumps(document, indent=7), "utf-8")
        self.assert_in_sync()
        self.edited()
        self.yes()
        self.assert_in_sync()
        for tool in TOOLS:
            self.assertIn("dark", self.paths(tool).mcp.read_text("utf-8"), tool)


class ConflictTests(BaselineCase):
    """An owned item that somebody changed in the tool is left alone, also with `--yes`."""

    def setUp(self) -> None:
        super().setUp()
        self.first()

    def change_everything_by_hand(self) -> None:
        for tool in TOOLS:
            path = self.paths(tool).instructions
            path.write_text("mine\n", "utf-8")
            self.edit_tool(tool)
        for folder in (".agents", ".claude"):
            entry = self.env.home / folder / "skills" / "drop"
            fsops.remove_link(entry)
            fsops.create_dir_link(entry, self.skill(self.root / "mine" / "drop"))

    def test_every_kind_in_every_tool_and_the_rest_still_syncs(self):
        self.change_everything_by_hand()
        self.edited()
        rows = self.rows()
        blocked = {key for key, row in rows.items() if row["blockers"]}
        expected = {(tool, "mcp", "change") for tool in TOOLS}
        expected |= {(tool, "instructions", INSTRUCTIONS_KEY) for tool in TOOLS}
        expected |= {(tool, "skills", "drop") for tool in TOOLS if tool != "agy"}
        self.assertEqual(blocked, expected)
        for key in blocked:
            self.assertEqual((rows[key]["origin"], rows[key]["sync_action"]), ("both", "none"), key)
            self.assertIn("somebody changed it in the tool", rows[key]["blockers"][0])
            self.assertIn(WAY_OUT, rows[key]["blockers"][0])
        before = self.baselines()
        out = self.yes(expect=3)
        self.assertIn("somebody changed it in the tool", out)
        left = {key for key, row in self.rows().items() if row["blockers"]}
        self.assertEqual(left, expected, "the other items did not wait for these")
        for tool in TOOLS:
            servers = adapters.get_adapter(tool).read_mcp(self.env, adapters.base.Scope.GLOBAL)
            self.assertEqual(
                {name: server.command for name, server in servers.items()},
                {"keep": "keep", "change": "by-hand", "new": "new"},
                tool,
            )
            self.assertEqual(self.paths(tool).instructions.read_text("utf-8"), "mine\n")
        for key in blocked:
            self.assertEqual(self.baselines()[key], before[key], "an old agreement stays known")

    def test_a_removal_too(self):
        self.edit_tool("codex", "drop")
        self.source(servers={"keep": KEEP, "change": OLD}, skills=("one", "drop"))
        out = self.yes(expect=3)
        self.assertIn("codex mcp 'drop'", out)
        self.assertIn("by-hand", self.paths("codex").mcp.read_text("utf-8"))
        self.assertNotIn('"drop"', self.paths("claude").mcp.read_text("utf-8"))

    def test_only_the_tool_changed(self):
        for tool in TOOLS:
            self.edit_tool(tool)
        rows = self.rows()
        for tool in TOOLS:
            self.assertEqual(rows[(tool, "mcp", "change")]["origin"], "local")
        self.yes(expect=3)

    def test_an_item_that_was_deleted_by_hand_is_not_put_back(self):
        self.set_commands("claude", {"keep": "keep", "drop": "old"})
        row = self.rows()[("claude", "mcp", "change")]
        self.assertEqual((row["state"], row["origin"]), ("shared_only", "local"))
        self.yes(expect=3)
        self.assertNotIn("change", self.paths("claude").mcp.read_text("utf-8"))

    def test_a_timeout_that_only_the_new_rule_covers(self):
        """The case of 0027: the recorded rule did not look at the timeout, so somebody set it."""
        for tool, line in (("codex", "startup_timeout_sec = 77"), ("opencode", '"timeout": 77000')):
            with self.subTest(tool=tool):
                path = self.paths(tool).mcp
                text = path.read_text("utf-8")
                at = text.index("change")
                anchor = "command = " if tool == "codex" else '"command": '
                at = text.index(anchor, at)
                more = line + ("\n" if tool == "codex" else ", ")
                path.write_text(text[:at] + more + text[at:], "utf-8")
                self.assertNotIn((tool, "mcp", "change"), self.rows(), "it is no managed field")
        servers = {"keep": KEEP, "change": {**OLD, "startup_timeout_sec": 5}, "drop": OLD}
        self.source(servers=servers, skills=("one", "drop"))
        self.yes(expect=3)
        self.assertIn("77", self.paths("codex").mcp.read_text("utf-8"))
        self.assertIn("77000", self.paths("opencode").mcp.read_text("utf-8"))

    def test_the_first_and_the_last_timeout_of_an_item_that_nobody_changed(self):
        first, second = ({"startup_timeout_sec": seconds} for seconds in (5, 6))
        for change, drop in (
            ({**OLD, **first}, {**OLD, **first}),
            ({**OLD, **second}, {**OLD, **second}),
            (NEW, OLD),  # the timeout goes together with a change, and alone
        ):
            with self.subTest(change=change):
                servers = {"keep": KEEP, "change": change, "drop": drop}
                self.source(servers=servers, skills=("one", "drop"))
                self.yes()
                self.assert_in_sync()

    def test_an_item_that_changes_between_the_plan_and_the_apply(self):
        """Not only the link itself: also what the plan compared with the baseline."""
        self.source(servers={"keep": KEEP, "change": OLD, "drop": OLD}, skills=("one",))
        entry = self.env.home / ".claude" / "skills" / "drop"
        other = self.skill(self.root / "mine" / "drop")
        real = apply.engine_lock

        def lock(*args, **kwargs):
            fsops.remove_link(entry)
            fsops.create_dir_link(entry, other)
            return real(*args, **kwargs)

        with mock.patch.object(apply, "engine_lock", lock):
            code, _out, err = self.run_command("sync", "--yes")
        self.assertEqual(code, 1)
        self.assertIn("changed since it was planned; nothing was written", err)
        self.assertTrue(fsops.same_target(entry, other))


class EditWhilePlanningTests(BaselineCase):
    """An open conflict makes the plan read the tool a second time. What changed since the first
    reading was compared with nothing."""

    def setUp(self) -> None:
        super().setUp()
        self.source(servers={"a": OLD, "b": OLD})
        self.sync()
        for tool in TOOLS:
            self.set_commands(tool, {"a": "by-hand", "b": "old"})
        self.source(servers={"a": NEW, "b": NEW})

    def editing(self, tool: str, times: int):
        """`b` of `tool` changes before the second reading, `times` times."""
        real, self.tries = plan._plan_rest, 0

        def rest(adapter, *args):
            if adapter.id == tool:
                self.tries += 1
                if self.tries <= times:
                    self.set_commands(tool, {"a": "by-hand", "b": f"late-{self.tries}"})
            return real(adapter, *args)

        return mock.patch.object(plan, "_plan_rest", rest)

    def command(self, tool: str) -> str:
        return adapters.get_adapter(tool).read_mcp(self.env, adapters.base.Scope.GLOBAL)["b"].command

    def test_the_edit_is_a_conflict_and_stays(self):
        for tool in TOOLS:
            with self.subTest(tool=tool), self.editing(tool, 1):
                out = self.yes(expect=3)
                self.assertIn(f"{tool} mcp 'b'", out)
                self.assertEqual(self.command(tool), "late-1")
                self.set_commands(tool, {"a": "by-hand", "b": "new"})
        self.assertEqual({self.command(tool) for tool in TOOLS}, {"new"})

    def test_a_tool_that_never_stops_changing(self):
        before, operations = self.baselines(), self.operations()
        for argv in (["sync", "--yes"], ["status"], ["status", "--json"]):
            with self.subTest(argv=argv), self.editing("codex", 99):
                code, out, err = self.run_command(*argv)
                self.assertEqual(code, 1)
                self.assertIn("the mcp items of codex keep changing", out + err)
                self.assertEqual(self.tries, 3)
        self.assertEqual((self.baselines(), self.operations()), (before, operations))
        self.assertEqual(self.command("claude"), "old")


class WayOutTests(BaselineCase):
    """What a person can do about a conflict before `resolve` exists. The docs describe these."""

    def setUp(self) -> None:
        super().setUp()
        self.first()

    def conflict(self, tool: str) -> None:
        self.edit_tool(tool)
        self.source(servers={"keep": KEEP, "change": NEW, "drop": OLD}, skills=("one", "drop"))
        self.assertIn(WAY_OUT, self.yes(expect=3))

    def test_the_version_of_the_tool_goes_into_the_shared_config(self):
        for tool in TOOLS:
            with self.subTest(tool=tool):
                self.first()
                self.conflict(tool)
                servers = {"keep": KEEP, "change": {"command": "by-hand"}, "drop": OLD}
                self.source(servers=servers, skills=("one", "drop"))
                self.yes()
                self.assert_in_sync()
                self.edited()
                self.yes()
                self.assert_in_sync()

    def test_the_version_of_the_shared_config_goes_into_the_tool(self):
        for tool in TOOLS:
            with self.subTest(tool=tool):
                self.first()
                self.conflict(tool)
                self.edit_tool(tool, command="new")
                self.yes()
                self.assert_in_sync()
                self.edited()
                self.yes()
                self.assert_in_sync()

    def test_the_instructions(self):
        for keep, shared, local in (("tool", "mine\n", "mine\n"), ("shared", "ours\n", "ours\n")):
            for tool in TOOLS:
                with self.subTest(keep=keep, tool=tool):
                    servers = {"keep": KEEP, "change": OLD, "drop": OLD}
                    options = {"servers": servers, "skills": ("one", "drop")}
                    self.source(text="start\n", **options)
                    self.yes()
                    path = self.paths(tool).instructions
                    path.write_text("mine\n", "utf-8")
                    self.source(text="ours\n", **options)
                    self.assertIn(WAY_OUT, self.yes(expect=3))
                    self.source(text=shared, **options)
                    path.write_bytes(local.encode())
                    self.yes()
                    self.assert_in_sync()

    def test_take_it_out_on_both_sides_and_put_it_back(self):
        for tool in TOOLS:
            with self.subTest(tool=tool):
                self.first()
                self.conflict(tool)
                self.set_commands(tool, {"keep": "keep", "drop": "old"})
                self.source(servers={"keep": KEEP, "drop": OLD}, skills=("one", "drop"))
                self.yes()
                servers = {"keep": KEEP, "change": NEW, "drop": OLD}
                self.source(servers=servers, skills=("one", "drop"))
                self.yes()
                self.assert_in_sync()

    def test_a_skill_that_a_person_replaced_and_keeps_under_another_name(self):
        servers = {"keep": KEEP, "change": OLD, "drop": OLD}
        entry = self.env.home / ".claude" / "skills" / "one"
        fsops.remove_link(entry)
        self.skill(entry)
        self.source(servers=servers, skills=("drop",))
        self.yes(expect=3)
        entry.rename(entry.with_name("mine"))
        self.source(servers=servers, skills=("one", "drop"), exclude={"claude": ["one"]})
        self.yes()
        self.source(servers=servers, skills=("one", "drop"))
        self.yes()
        self.assertIn("Nothing to do", self.yes())
        self.assertTrue(fsops.same_target(entry, self.env.config_dir / "skills" / "one"))
        self.assertTrue((entry.with_name("mine") / "SKILL.md").is_file())

    def test_a_skill_that_was_deleted_by_hand(self):
        entry = self.env.home / ".claude" / "skills" / "one"
        fsops.remove_link(entry)
        self.yes(expect=3)
        servers = {"keep": KEEP, "change": OLD, "drop": OLD}
        self.source(servers=servers, skills=("one", "drop"), exclude={"claude": ["one"]})
        self.yes()
        self.source(servers=servers, skills=("one", "drop"))
        self.yes()
        self.assertTrue(entry.is_dir())
        self.assert_in_sync()

    def test_an_item_that_differed_when_the_new_version_first_ran(self):
        """The cost of the upgrade, and that the same steps get out of it."""
        self.edited()
        self.version_1()
        out = self.yes(expect=3)
        self.assertIn("there is no record that the two were ever equal", out)
        self.assertIn(WAY_OUT, out)
        blocked = {key for key, row in self.rows().items() if row["blockers"]}
        self.assertIn(("agy", "mcp", "change"), blocked)
        self.first()  # back to what the tools have: the two sides are equal
        self.assert_in_sync()
        self.edited()
        self.yes()
        self.assert_in_sync()


class BackfillTests(BaselineCase):
    def setUp(self) -> None:
        super().setUp()
        self.first()

    def test_it_is_previewed_and_recorded_without_a_tool_op(self):
        baselines, home = self.baselines(), snapshot(self.env.home)
        self.version_1()
        out = self.yes()
        self.assertIn("record that codex mcp agrees with the shared config: change, drop, keep", out)
        self.assertIn("no change in the tool", out)
        self.assertNotIn("Nothing to do", out)
        self.assertEqual((self.baselines(), snapshot(self.env.home)), (baselines, home))
        op = self.last()
        self.assertEqual((op.entries, op.status, list(op.data["tables"])), ([], "done", ["baseline"]))
        affected = {(pair["tool"], pair["kind"]) for pair in op.data["affected"]}
        self.assertEqual(affected, {item[:2] for item in baselines})

    def test_a_person_can_say_no_and_nothing_is_written(self):
        self.version_1()
        before = self.everything()
        for argv in (("status",), ("status", "--details"), ("sync", "--dry-run"), ("sync",)):
            with self.subTest(argv=argv):
                self.run_command(*argv)
                self.assertEqual(self.everything(), before)

    def test_status_does_not_ask_for_it(self):
        self.version_1()
        code, data = self.status()
        self.assertEqual((code, data["changes"]), (0, []))

    def test_undo_says_that_no_tool_changed(self):
        self.version_1()
        self.yes()
        home = snapshot(self.env.home)
        _code, out, _err = self.run_command("undo", "--list")
        self.assertIn("only records", out)
        code, out, _err = self.run_command("undo")
        self.assertEqual(code, 0)
        self.assertIn("no tool was changed", out)
        self.assertEqual((self.baselines(), snapshot(self.env.home)), ({}, home))

    def test_only_what_was_selected(self):
        self.version_1()
        self.yes("--tool", "codex", "--only", "mcp")
        self.assertEqual({item[:2] for item in self.baselines()}, {("codex", "mcp")})

    def test_an_item_that_cannot_be_read_proves_nothing(self):
        self.version_1()
        adapter = type(adapters.get_adapter("codex"))
        with mock.patch.object(adapter, "raw_member", return_value=adapters.base.UNKNOWN):
            self.yes()
            self.assertNotIn("codex", {item[0] for item in self.baselines()})
        self.yes()
        self.assertIn("codex", {item[0] for item in self.baselines()})

    def test_a_kind_that_is_not_managed_proves_nothing(self):
        """The shared text is gone, so nobody can say that the tool should have none."""
        for tool in TOOLS:
            self.paths(tool).instructions.unlink()
        self.source(text=None, servers={"keep": KEEP, "change": OLD, "drop": OLD}, skills=("one", "drop"))
        before = self.baselines()
        self.assertIn("Nothing to do", self.yes())
        self.assertEqual(self.baselines(), before)

    def test_an_item_that_changes_when_the_operation_is_open(self):
        """Its old content is not recorded, and no operation without an effect can be undone."""
        self.version_1()
        real = apply.journal.begin

        def begin(*args, **kwargs):
            operation = real(*args, **kwargs)
            self.edit_tool("codex")
            return operation

        operations = journal.list_undoable(self.state)
        with mock.patch.object(apply.journal, "begin", begin):
            code, _out, err = self.run_command("sync", "--yes")
        self.assertEqual(code, 1)
        self.assertIn("an item of codex changed since it was planned", err)
        self.assertEqual(self.baselines(), {})
        self.assertEqual(self.last().status, journal.FAILED)
        self.assertEqual(journal.find_unfinished(self.state), [])
        self.assertEqual(journal.list_undoable(self.state), operations)
        self.yes(expect=3)

    def test_the_run_itself_changes_the_rule_of_an_item(self):
        """OpenCode v1: without its last server the file has no layout, and `b` has another basis."""
        off = tuple(tool for tool in TOOLS if tool != "opencode")
        path = self.paths("opencode").mcp
        other = {"zz": {"type": "local", "command": ["x"]}}
        path.write_text(json.dumps({"mcp": other}), "utf-8")
        self.source(servers={"a": OLD, "b": OLD}, off=off)
        self.yes()
        servers = json.loads(path.read_text("utf-8"))["mcp"]
        path.write_text(json.dumps({"mcp": {"a": servers["a"]}}), "utf-8")
        self.source(off=off)
        self.yes()
        self.assertEqual(json.loads(path.read_text("utf-8")), {"mcp": {}})
        self.yes()
        self.assertIn("Nothing to do", self.yes())

    def test_the_run_itself_changes_a_file_that_two_tools_share(self):
        """The text of Claude Code agrees until the run writes the one of Codex into the file."""
        mine, codex = self.paths("claude").instructions, self.paths("codex").instructions
        mine.unlink()
        try:
            os.symlink(codex, mine)
        except OSError:
            self.skipTest("this machine cannot create a file symlink")

        def forget(ledger: dict) -> None:
            del ledger["baseline"]["claude"]["instructions"]

        journal.update_ledger(self.state, forget)
        (self.env.config_dir / "instructions.codex.md").write_text("Only Codex.\n", "utf-8")
        for _ in range(2):  # the two tools can never both be right, and that is a conflict
            self.assertIn("claude", self.yes(expect=3))
        self.assertIn("Only Codex.", codex.read_text("utf-8"))
        self.assertNotIn(("claude", "instructions", "instructions"), self.baselines())

    def test_it_is_checked_again_under_the_lock(self):
        self.version_1()
        real = apply.engine_lock

        def lock(*args, **kwargs):
            self.edit_tool("codex")
            return real(*args, **kwargs)

        with mock.patch.object(apply, "engine_lock", lock):
            code, _out, err = self.run_command("sync", "--yes")
        self.assertEqual(code, 1)
        self.assertIn("an item of codex changed since it was planned", err)
        self.assertEqual(self.baselines(), {})
        self.assertEqual(journal.read_ledger(self.state)["version"], 1, "no upgrade either")


class AbsentTests(BaselineCase):
    """An item that is gone on both sides is recorded as absent, so nobody else's is removed."""

    def gone_on_both_sides(self) -> None:
        self.first()
        for tool in TOOLS:
            self.set_commands(tool, {"keep": "keep", "drop": "old"})
        for folder in (".agents", ".claude"):
            fsops.remove_link(self.env.home / folder / "skills" / "one")
        self.source(servers={"keep": KEEP, "drop": OLD}, skills=("drop",))

    def test_an_absent_item_is_recorded_and_one_made_again_by_hand_is_left_alone(self):
        self.gone_on_both_sides()
        self.yes("--tool", "agy", "--only", "skills")  # it has a list, which still names the skill
        home = snapshot(self.env.home)
        out = self.yes()
        self.assertIn("record that claude mcp agrees with the shared config: change", out)
        self.assertEqual((snapshot(self.env.home), self.last().entries), (home, []))
        baselines = self.baselines()
        for tool in TOOLS:
            self.assertEqual(baselines[(tool, "mcp", "change")]["view"], "absent")
        for tool in ("claude", "codex", "opencode"):
            self.assertEqual(baselines[(tool, "skills", "one")]["view"], "absent")
        self.assertIn("Nothing to do", self.yes())

        for tool in TOOLS:
            self.edit_tool(tool)
        own = self.skill(self.root / "mine" / "one")
        for folder in (".agents", ".claude"):
            fsops.create_dir_link(self.env.home / folder / "skills" / "one", own)
        home, operations = snapshot(self.env.home), self.operations()
        out = self.yes(expect=3)
        for tool in TOOLS:
            self.assertIn(f"{tool} mcp 'change'", out)
        for tool in ("claude", "codex", "opencode"):
            self.assertIn(f"{tool} skills 'one'", out)
        self.assertEqual((snapshot(self.env.home), self.operations()), (home, operations))

    def test_it_can_come_back_from_the_shared_config(self):
        self.gone_on_both_sides()
        self.yes()
        self.first()
        self.assert_in_sync()


class OriginTests(unittest.TestCase):
    OLD = {"basis": "rule/1", "view": fingerprint(b"old")}

    def test_which_side_moved(self):
        for local, shared, basis, expected in (
            (b"new", b"old", "rule/1", "local"),
            (b"old", b"new", "rule/1", "shared"),
            (None, b"new", "rule/1", "both"),
            (b"old", b"old", "rule/1", "unknown"),
            (b"new", b"old", "rule/2", "unknown"),
            (UNKNOWN, b"old", "rule/1", "unknown"),
            (b"new", UNKNOWN, "rule/1", "unknown"),
        ):
            with self.subTest(local=local, shared=shared, basis=basis):
                view = OwnedView(basis, local, shared)
                self.assertEqual(baseline.origin(self.OLD, view), expected)
                self.assertEqual(baseline.origin(None, view), "unknown")


class RecordTests(BaselineCase):
    def test_a_release_removes_it_and_undo_puts_it_back(self):
        self.first()
        before = self.baselines()
        self.source(servers={"keep": KEEP}, skills=("one",))
        self.yes()
        self.assertEqual(self.baselines().keys(), journal.owned_items(self.state))
        self.assertFalse({key for _tool, _kind, key in self.baselines()} & {"drop", "change"})
        self.assertEqual(self.run_command("undo")[0], 0)
        self.assertEqual(self.baselines(), before)
        self.edit_tool("codex", "drop")
        self.yes(expect=3)  # the restored baseline still guards the item
        self.assertIn("by-hand", self.paths("codex").mcp.read_text("utf-8"))

    def test_only_hashes_and_the_rule_are_stored(self):
        secret = "hunter2-demo-value"
        self.source(text=f"{secret}\n", servers={"a": {"command": secret, "args": ["-x"]}})
        self.sync()
        for record in self.baselines().values():
            self.assertEqual(record.keys(), {"basis", "view"})
            self.assertRegex(record["view"], r"^[0-9a-f]{64}$")
        ledger = journal.ledger_path(self.state).read_text("utf-8")
        self.assertNotIn(secret, ledger)
        self.assertNotIn(secret, json.dumps(self.last().data["tables"]))

    def test_a_disabled_tool_that_also_owned_a_removed_link(self):
        """Its entry stays in the ledger, and its baseline says that the link is gone."""
        self.first()
        servers = {"keep": KEEP, "change": OLD, "drop": OLD}
        self.source(servers=servers, skills=("drop",), off=("opencode",))
        self.yes()
        item = ("opencode", "skills", "one")
        self.assertIn(item, journal.owned_items(self.state))
        self.assertEqual(self.baselines()[item]["view"], "absent")
        self.source(servers=servers, skills=("drop",))
        self.yes()
        self.assertIn(item, journal.owned_items(self.state), "sync never disowns")
        self.first()
        self.assert_in_sync()

    def test_a_tool_that_was_uninstalled_and_came_back_empty(self):
        """Its files are gone while the ledger still owns them: a conflict, never a guess."""
        self.source(servers={"a": OLD})
        self.sync()
        folder = self.env.home / ".codex"
        shutil.rmtree(folder)
        self.assertIn("Nothing to do", self.yes())
        folder.mkdir()
        self.yes(expect=3)
        self.assertEqual(os.listdir(folder), [])
        self.assertIn(("codex", Kind.MCP.value, "a"), journal.owned_items(self.state))


if __name__ == "__main__":
    unittest.main()
