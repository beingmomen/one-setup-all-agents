"""What `all-agents resolve` carries to the other tools in the same run (docs/decisions/0039).

A temporary home with the four real tools. The question about other tools is answered from
`spread`; its options are in the order of `OTHERS`, without the tools that are not offered.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import unittest
from dataclasses import replace
from pathlib import Path
from unittest import mock

import _bootstrap  # noqa: F401  (adds src/ to sys.path)
from one_setup_all_agents import adapters
from one_setup_all_agents.commands import _decide
from one_setup_all_agents.commands._cli import cli_observer
from one_setup_all_agents.config_source import INSTRUCTIONS_NAME, MCP_NAME
from one_setup_all_agents.drift import preview, resolve
from one_setup_all_agents.engine import apply as engine_apply
from one_setup_all_agents.engine import fsops, journal
from one_setup_all_agents.engine.errors import PlanError
from one_setup_all_agents.model import UNKNOWN, Kind
from resolve_support import NEW, OLD, SECRET, ActionCase, readable
from status_support import TEXT, TOOLS
from test_resolve_shown import stdio

LABELS = {tool: adapters.get_adapter(tool).label for tool in TOOLS}
MINE, THEIRS = "mine-command", "theirs-command"


class SpreadCase(ActionCase):
    def setUp(self) -> None:
        super().setUp()
        self.source(text=None)

    def synced(self, **servers) -> None:
        self.source(text=None, servers=servers)
        self.sync()

    def only_for(self, tools: tuple[str, ...], **servers) -> None:
        """The shared config says `servers`, and the last `sync` ran for `tools` alone."""
        self.source(text=None, servers=servers)
        for tool in tools:
            code, out, err = self.run_command("sync", "--yes", "--tool", tool)
            self.assertEqual(code, 0, out + err)

    def number(self, tool: str, action: str, kind: Kind, name: str) -> str:
        rows = [
            row
            for row in self.preview(tool)["choices"]
            if (row["kind"], row["name"]) == (kind.value, name)
        ]
        self.assertEqual(len(rows), 1, rows)
        return str(rows[0]["actions"].index(action) + 1)

    def run_spread(
        self,
        tool: str,
        name: str,
        action: str,
        *more: str,
        spread=("all",),
        kind: Kind = Kind.MCP,
        confirm: str = "y",
        expect: int = 0,
    ) -> str:
        number = self.number(tool, action, kind, name)
        code, out, err = self.resolve(
            tool,
            "--item",
            self.id(tool, name, kind),
            answers=[number, *more, confirm],
            spread=spread,
        )
        self.assertEqual(code, expect, out + err)
        self.assertNotIn("Traceback", out + err)
        return out + err

    # -- the screen ------------------------------------------------------------------------------

    def asked(self, shown: str) -> list[list[str]]:
        """The labels offered, each time the question was asked."""
        found = []
        for part in shown.split(resolve.SPREAD_QUESTION + "\n")[1:]:
            labels = []
            for line in part.split("\n"):
                option = re.fullmatch(r"  \d+\. (.+): \d+ of \d+ items?", line)
                if option is None:
                    break
                labels.append(option[1])
            found.append(labels)
        return found

    def offered(self, shown: str) -> list[str]:
        times = self.asked(shown)
        self.assertEqual(len(times), 1, shown)
        return times[0]

    def also(self, shown: str) -> list[str]:
        return re.findall(r"^  also now in (.+):$", shown, re.MULTILINE)

    def refusal(self, shown: str, tool: str) -> str:
        """The line that says why `tool` is not offered."""
        lines = shown.split(resolve.SPREAD_REFUSED_HEAD + "\n")[-1].split("\n")
        found = [line for line in lines if line.startswith(f"  {LABELS[tool]}, ")]
        self.assertEqual(len(found), 1, shown)
        return found[0]

    def assert_advised(self, shown: str, tool: str) -> None:
        """The command that settles what `tool` cannot take is said, once for the tool."""
        advice = resolve.SPREAD_RUN_RESOLVE.format(label=LABELS[tool], tool=tool)
        self.assertEqual(shown.split("\n").count(f"  {advice}"), 1, shown)
        self.assertEqual(shown.count(f"`all-agents resolve --tool {tool}`"), 1, shown)

    # -- state -----------------------------------------------------------------------------------

    def owners(self, name: str, kind: Kind = Kind.MCP) -> set[str]:
        return {t for t, k, key in self.ledger()[0] if (k, key) == (kind.value, name)}

    def state_of(self) -> tuple[dict, tuple]:
        return readable(self.files()), self.ledger()

    def assert_nothing_written(self, before: tuple, count: int) -> None:
        self.assertEqual(self.state_of(), before)
        self.assertEqual(len(self.operations()), count)

    def assert_one_undo(self, before: tuple, count: int) -> None:
        self.assertEqual(len(self.operations()), count + 1, "one run, one operation")
        self.undo()
        self.assertEqual(self.state_of(), before)

    def snapshot(self) -> tuple[tuple, int]:
        return self.state_of(), len(self.operations())

    def assert_sync_leaves(self, kind: Kind, *tools: str) -> None:
        """A plain `sync` has nothing more to do for `tools`."""
        before, count = self.snapshot()
        for tool in tools:
            code, out, err = self.run_command(
                "sync", "--yes", "--tool", tool, "--only", kind.value
            )
            self.assertEqual(code, 0, out + err)
        self.assert_nothing_written(before, count)

    def file_bytes(self, tool: str) -> bytes | None:
        path = self.paths(tool).mcp
        return path.read_bytes() if path.exists() else None


class QuestionTests(SpreadCase):
    def setUp(self) -> None:
        super().setUp()
        self.source(text=None, servers={"new": NEW})

    def test_enter_keeps_scope_to_the_selected_tool(self):
        before, count = self.snapshot()
        others = {tool: self.file_bytes(tool) for tool in TOOLS if tool != "codex"}
        shown = self.run_spread("codex", "new", "install", spread=("",))
        self.assertEqual(self.offered(shown), ["Antigravity", "Claude Code", "OpenCode"])
        self.assertIn(resolve.SPREAD_NONE.format(label="Codex"), shown)
        self.assertEqual(self.also(shown), [])
        self.assertEqual({tool: self.file_bytes(tool) for tool in others}, others)
        self.assertEqual(self.owners("new"), {"codex"})
        self.assert_one_undo(before, count)

    def test_unreadable_answer_means_none(self):
        for answer in ("1x", "9", "yes", "1 nope"):
            with self.subTest(answer=answer):
                self.setUp()
                shown = self.run_spread("codex", "new", "install", spread=(answer,))
                self.assertIn(resolve.SPREAD_NONE.format(label="Codex"), shown)
                self.assertEqual(self.owners("new"), {"codex"})

    def test_only_the_chosen_tools_are_written(self):
        others = {tool: self.file_bytes(tool) for tool in ("agy", "claude")}
        shown = self.run_spread("codex", "new", "install", spread=("3",))
        self.assertEqual(self.also(shown), ["OpenCode"])
        self.assertEqual({tool: self.file_bytes(tool) for tool in others}, others)
        self.assertEqual(self.owners("new"), {"codex", "opencode"})

    def test_question_not_asked_when_no_tool_is_eligible(self):
        self.synced(change=OLD)
        self.write_servers("claude", {"change": stdio("claude", MINE)})
        shown = self.run_spread("claude", "change", "apply-shared")
        self.assertEqual(self.asked(shown), [])
        self.assertNotIn(resolve.SPREAD_REFUSED_HEAD, shown)

    def test_the_reasons_are_shown_when_no_tool_can_be_chosen(self):
        for tool in ("agy", "claude", "opencode"):
            self.user_server(tool, "new", "not-ours")
        shown = self.run_spread("codex", "new", "install")
        self.assertEqual(self.asked(shown), [])
        for tool in ("agy", "claude", "opencode"):
            self.assert_advised(shown, tool)

    def test_the_command_that_settles_a_tool_is_said_once_for_all_its_items(self):
        self.source(text=None, servers={"one": NEW, "two": NEW})
        theirs = {"command": "not-ours"}
        self.write_servers("codex", {"one": theirs, "two": theirs})
        flags = ["--item", self.id("claude", "one"), "--item", self.id("claude", "two")]
        # one action for both: `install`
        code, out, err = self.resolve("claude", *flags, answers=["2", "y"], spread=("",))
        self.assertEqual(code, 0, out + err)
        refused = out.split(resolve.SPREAD_REFUSED_HEAD)[1].split(resolve.SPREAD_QUESTION)[0]
        self.assertEqual(refused.count(f"  {LABELS['codex']}, "), 2, out)
        self.assert_advised(out, "codex")

    def test_only_the_items_that_can_reach_another_tool_are_counted(self):
        self.source(text=None, servers={"new": NEW})
        self.write_servers("claude", {"mine": stdio("claude", MINE)})
        flags, numbers = [], []
        for row in self.preview("claude")["choices"]:  # in the order of the questions
            action = {"new": "install", "mine": "delete-local"}[row["name"]]
            numbers.append(str(row["actions"].index(action) + 1))
            flags += ["--item", self.id("claude", row["name"])]
        code, out, err = self.resolve("claude", *flags, answers=[*numbers, "y"], spread=("",))
        self.assertEqual(code, 0, out + err)
        options = out.split(resolve.SPREAD_QUESTION)[1]
        self.assertIn("  1. Antigravity: 1 of 1 item\n", options)
        self.assertNotIn("of 2", options)

    def test_eof_at_the_question_cancels_with_exit_0(self):
        before, count = self.snapshot()
        number = self.number("codex", "install", Kind.MCP, "new")
        for stop in (EOFError, KeyboardInterrupt):
            with self.subTest(stop=stop.__name__):
                code, out, err = self.resolve(
                    "codex",
                    "--item",
                    self.id("codex", "new"),
                    answers=[number],
                    spread=(stop,),
                )
                self.assertEqual((code, err), (0, ""), out)
                self.assertIn("Cancelled. Nothing was written.", out)
                self.assert_nothing_written(before, count)

    def test_status_does_no_spread_work(self):
        fail = AssertionError("status must not look for consumers")
        with mock.patch.object(_decide.World, "consumers", side_effect=fail):
            with mock.patch.object(_decide.World, "_after_plan", side_effect=fail):
                _code, data = self.status()
        self.assertTrue(data["changes"])


class McpTests(SpreadCase):
    def test_disable_protects_recipient_until_shared_entry_is_removed(self):
        self.synced(change=OLD)
        self.source(text=None, servers={"change": dict(NEW, disabled_for=["claude"])})
        before = self.file_bytes("claude")
        shown = self.run_spread("codex", "change", "apply-shared")
        self.assertNotIn("Claude Code", self.offered(shown))
        self.assertIn("disabled_for", shown)
        self.assertEqual(self.file_bytes("claude"), before)
        self.set_commands("codex", {})
        shown = self.run_spread("codex", "change", "remove-shared")
        self.assertIn("Claude Code", self.offered(shown))
        self.assertNotIn("change", self.commands("claude"))

    def test_install_spreads_to_owned_and_absent_consumers(self):
        self.only_for(("codex",), new=OLD)
        self.source(text=None, servers={"new": NEW})
        before, count = self.snapshot()
        shown = self.run_spread("claude", "new", "install")
        self.assertEqual(self.offered(shown), ["Antigravity", "Codex", "OpenCode"])
        self.assertEqual(self.also(shown), ["Antigravity", "Codex", "OpenCode"])
        for tool in ("agy", "codex", "opencode"):
            self.assertIn(f"    | +++ {LABELS[tool]} after\n", shown)
            claimed = preview.LOOKS_AFTER.format(label=LABELS[tool])
            self.assertEqual(claimed in shown, tool != "codex", tool)  # Codex is looked after
        for tool in TOOLS:
            self.assertEqual(self.commands(tool), {"new": "new"}, tool)
        self.assertEqual(self.owners("new"), set(TOOLS))
        self.assertEqual({k[0] for k in self.baselines() if k[2] == "new"}, set(TOOLS))
        self.assert_sync_leaves(Kind.MCP, *TOOLS)
        self.assert_one_undo(before, count)

    def test_apply_shared_removal_spreads_to_owned_consumers_only(self):
        self.synced(keep={"command": "keep"}, drop=OLD)
        self.source(text=None, servers={"keep": {"command": "keep"}})
        self.write_servers(
            "claude", {"keep": stdio("claude", "keep"), "drop": stdio("claude", MINE)}
        )
        # Antigravity does not have it, and all-agents never wrote it there
        self.write_servers("agy", {"keep": stdio("agy", "keep")})
        self.own("agy", Kind.MCP, "keep")
        agy = self.file_bytes("agy")
        before, count = self.snapshot()
        shown = self.run_spread("claude", "drop", "apply-shared")
        self.assertEqual(self.offered(shown), ["Codex", "OpenCode"])
        for tool in ("claude", "codex", "opencode"):
            self.assertEqual(self.commands(tool), {"keep": "keep"}, tool)
        self.assertEqual(self.file_bytes("agy"), agy)
        self.assertEqual(self.owners("drop"), set())
        self.assert_one_undo(before, count)

    def test_import_spreads_and_claims_the_consumers(self):
        self.synced(keep={"command": "keep"})
        mine = {"keep": {"command": "keep"}, "mine": {"command": MINE}}
        self.set_commands("claude", {n: e["command"] for n, e in mine.items()})
        before, count = self.snapshot()
        shown = self.run_spread("claude", "mine", "import")
        self.assertEqual(self.offered(shown), ["Antigravity", "Codex", "OpenCode"])
        self.assertEqual(self.shared()["mine"]["command"], MINE)
        for tool in TOOLS:
            self.assertEqual(self.commands(tool), {"keep": "keep", "mine": MINE}, tool)
        self.assertEqual(self.owners("mine"), set(TOOLS))
        self.assert_sync_leaves(Kind.MCP, *TOOLS)
        self.assert_one_undo(before, count)

    def test_promote_keeps_every_other_server_of_each_file(self):
        self.synced(keep={"command": "keep"}, change=OLD)
        for tool in TOOLS:
            self.set_commands(
                tool, {"keep": "keep", "change": "old", f"own-{tool}": f"cmd-{tool}"}
            )
        self.set_commands(
            "claude", {"keep": "keep", "change": MINE, "own-claude": "cmd-claude"}
        )
        kept = {
            (tool, name): self.raw(tool, name)
            for tool in TOOLS
            for name in ("keep", f"own-{tool}")
        }
        before, count = self.snapshot()
        shown = self.run_spread("claude", "change", "promote")
        self.assertEqual(self.offered(shown), ["Antigravity", "Codex", "OpenCode"])
        for tool in TOOLS:
            self.assertEqual(self.commands(tool)["change"], MINE, tool)
        self.assertEqual({key: self.raw(*key) for key in kept}, kept)
        self.assertNotIn("is not changed now", shown)
        self.assert_sync_leaves(Kind.MCP, *TOOLS)
        self.assert_one_undo(before, count)

    def test_promote_of_another_tools_version_adopts_it_in_scope_only(self):
        for spread, adopted in (("all", True), ("", False)):
            with self.subTest(spread=spread):
                self.setUp()
                self.synced(change=OLD)
                self.write_servers("claude", {"change": stdio("claude", MINE)})
                self.write_servers("codex", {"change": stdio("codex", THEIRS)})
                codex, record = self.file_bytes("codex"), self.record("codex", "change")
                before, count = self.snapshot()
                # the version of Codex, the second in the list
                shown = self.run_spread("claude", "change", "promote", "2", spread=(spread,))
                self.assertIn("Codex", self.offered(shown))
                self.assertEqual(self.commands("claude"), {"change": THEIRS})
                self.assertEqual(self.file_bytes("codex"), codex, "Codex is never written")
                only_record = preview.RECORD_ONLY.format(label="Codex")
                if adopted:
                    self.assertIn(only_record, shown)
                    self.assertNotEqual(self.record("codex", "change"), record)
                    self.assertNotIn(("codex", "mcp", "change"), self.rows())
                    self.assert_sync_leaves(Kind.MCP, *TOOLS)
                else:
                    self.assertNotIn(only_record, shown)
                    self.assertEqual(self.record("codex", "change"), record)
                self.assert_one_undo(before, count)

    def test_remove_shared_withdraws_the_owned_consumers_in_scope(self):
        self.synced(keep={"command": "keep"}, drop=OLD)
        self.set_commands("claude", {"keep": "keep"})
        opencode = self.file_bytes("opencode")
        before, count = self.snapshot()
        shown = self.run_spread("claude", "drop", "remove-shared", spread=("1,2",))
        self.assertEqual(self.offered(shown), ["Antigravity", "Codex", "OpenCode"])
        self.assertNotIn("drop", self.shared())
        self.assertEqual(self.commands("agy"), {"keep": "keep"})
        self.assertEqual(self.commands("codex"), {"keep": "keep"})
        self.assertEqual(self.file_bytes("opencode"), opencode)
        self.assertEqual(self.owners("drop"), {"opencode"})
        self.assert_one_undo(before, count)

    def test_remove_shared_disowns_an_absent_owned_consumer_in_scope_only(self):
        for spread, left in (("all", set()), ("", {"agy", "codex", "opencode"})):
            with self.subTest(spread=spread):
                self.setUp()
                self.synced(keep={"command": "keep"}, drop=OLD)
                self.set_commands("claude", {"keep": "keep"})
                self.set_commands("codex", {"keep": "keep"})
                codex = self.file_bytes("codex")
                before, count = self.snapshot()
                shown = self.run_spread("claude", "drop", "remove-shared", spread=(spread,))
                self.assertIn("Codex", self.offered(shown))
                self.assertEqual(self.file_bytes("codex"), codex)
                self.assertEqual(self.owners("drop"), left)
                given_up = preview.GIVEN_UP.format(label="Codex")
                self.assertEqual(given_up in shown, spread == "all", shown)
                self.assert_one_undo(before, count)

    def test_remove_shared_leaves_an_unowned_consumer(self):
        self.synced(keep={"command": "keep"}, drop=OLD)
        self.set_commands("claude", {"keep": "keep"})
        self.own("agy", Kind.MCP, "keep")
        agy = self.file_bytes("agy")
        shown = self.run_spread("claude", "drop", "remove-shared")
        self.assertEqual(self.offered(shown), ["Codex", "OpenCode"])
        self.assertIn("Antigravity", shown)
        self.assertIn("keeps it there, because all-agents did not put it there", shown)
        self.assertEqual(self.file_bytes("agy"), agy)

    def test_unowned_or_edited_consumer_is_not_offered_and_says_why(self):
        self.synced(change=OLD)
        self.write_servers("claude", {"change": stdio("claude", MINE)})
        self.write_servers("codex", {"change": stdio("codex", THEIRS)})
        self.user_server("opencode", "change", "not-ours")
        self.disown("opencode", Kind.MCP)
        kept = {tool: self.file_bytes(tool) for tool in ("codex", "opencode")}
        records = {tool: self.record(tool, "change") for tool in kept}
        shown = self.run_spread("claude", "change", "promote", "1")
        self.assertEqual(self.offered(shown), ["Antigravity"])
        for tool in kept:
            with self.subTest(tool=tool):
                self.refusal(shown, tool)
                self.assert_advised(shown, tool)
                self.assertEqual(self.file_bytes(tool), kept[tool])
                self.assertEqual(self.record(tool, "change"), records[tool])

    def test_consumer_with_a_gap_is_offered_and_the_gap_is_shown(self):
        limited = {"command": "c", "env_vars": ["DEMO_VAR"], "cwd": "somewhere"}
        self.write_servers("codex", {"gappy": limited})
        before, count = self.snapshot()
        shown = self.run_spread("codex", "gappy", "import")
        self.assertEqual(self.offered(shown), ["Antigravity", "Claude Code", "OpenCode"])
        self.assertEqual(self.owners("gappy"), set(TOOLS))
        screen = shown.split("This is what will happen:")[1]
        self.assertRegex(screen, r"Antigravity.*env_vars")
        self.assertRegex(screen, r"Claude Code.*cwd")
        self.assert_sync_leaves(Kind.MCP, *TOOLS)
        self.assert_one_undo(before, count)

    def test_consumer_whose_command_is_held_back_as_secret_is_not_offered(self):
        self.source(text=None, servers={"new": NEW})
        claude = self.file_bytes("claude")
        with mock.patch("one_setup_all_agents.engine.plan.runcli_has_secret", return_value=True):
            shown = self.run_spread("codex", "new", "install")
        self.assertEqual(self.offered(shown), ["Antigravity", "OpenCode"])
        self.assert_advised(shown, "claude")
        self.assertEqual(self.file_bytes("claude"), claude)
        self.assertEqual(self.owners("new"), {"agy", "codex", "opencode"})

    def test_consumer_that_cannot_take_the_server_is_told_as_the_next_sync_would(self):
        self.source(text=None, servers={"new": {"command": "c", "env": {"API_KEY": "${DEMO}"}}})
        shown = self.run_spread("codex", "new", "install")
        self.assertEqual(self.offered(shown), ["Antigravity", "OpenCode"])
        line = self.refusal(shown, "claude")
        self.assertIn(resolve.SPREAD_AS_SYNC.format(effect="does not add it there"), line)
        self.assertIn("API_KEY", line)
        # nothing there is in conflict, so there is no command to give
        self.assertNotIn("`all-agents resolve --tool claude`", shown)

    def test_a_consumer_that_cannot_be_read_is_not_offered(self):
        self.source(text=None, servers={"new": NEW})
        self.break_mcp("opencode")
        broken = self.file_bytes("opencode")
        shown = self.run_spread("codex", "new", "install")
        self.assertEqual(self.offered(shown), ["Antigravity", "Claude Code"])
        self.assertIn("cannot be read", self.refusal(shown, "opencode"))
        self.assertEqual(self.file_bytes("opencode"), broken)

    def test_an_item_made_while_the_question_is_open_is_stale(self):
        self.source(text=None, servers={"new": NEW})
        after = []

        def then() -> str:
            # `install` there would replace what somebody has just made
            self.user_server("opencode", "new", "meanwhile")
            after.append(self.snapshot())
            return "all"

        number = self.number("codex", "install", Kind.MCP, "new")
        code, out, err = self.resolve(
            "codex", "--item", self.id("codex", "new"), answers=[number], spread=(then,)
        )
        self.assertEqual(code, 4, out + err)
        self.assertIn("an item of opencode changed since it was shown", err)
        self.assert_nothing_written(*after[0])

    def test_an_entry_that_comes_back_while_the_question_is_open_is_stale(self):
        self.synced(keep={"command": "keep"}, drop=OLD)
        self.set_commands("claude", {"keep": "keep"})
        self.set_commands("codex", {"keep": "keep"})
        after = []

        def then() -> str:
            # all-agents would stop looking after it, although it is there again
            self.set_commands("codex", {"keep": "keep", "drop": "old"})
            after.append(self.snapshot())
            return "all"

        number = self.number("claude", "remove-shared", Kind.MCP, "drop")
        code, out, err = self.resolve(
            "claude", "--item", self.id("claude", "drop"), answers=[number], spread=(then,)
        )
        self.assertEqual(code, 4, out + err)  # and no preview of it was shown
        self.assertIn("an item of codex changed since it was shown", err)
        self.assert_nothing_written(*after[0])

    def test_a_comment_that_goes_away_in_another_tool_is_shown(self):
        self.synced(change=OLD)
        self.set_commands("claude", {"change": MINE})
        path = self.paths("codex").mcp
        text = path.read_text("utf-8")
        path.write_text(text.replace('command = "old"', 'command = "old"  # kept-note'), "utf-8")
        self.assertIn("kept-note", path.read_text("utf-8"))
        shown = self.run_spread("claude", "change", "promote")
        self.assertNotIn("kept-note", path.read_text("utf-8"))
        lost = shown.split("These comments in the file of Codex are lost:\n")
        self.assertEqual(len(lost), 2, shown)
        self.assertIn("kept-note", lost[1])

    def test_no_secret_of_a_consumer_reaches_the_screen(self):
        self.synced(change=OLD)
        self.set_commands("claude", {"change": MINE})
        hidden = {"autoApprove": ["demo"], "note_token": SECRET}
        self.write_servers("codex", {"change": {"command": "old", **hidden}})
        self.write_servers("agy", {"change": {"command": "old", **hidden}})
        shown = self.run_spread("claude", "change", "promote")
        self.assertNotIn(SECRET, shown)

    def test_one_look_at_the_next_sync_for_one_set_of_choices(self):
        self.source(text=None, servers={"new": NEW})
        number = self.number("codex", "install", Kind.MCP, "new")
        with mock.patch.object(_decide, "build_plan", wraps=_decide.build_plan) as built:
            code, out, err = self.resolve(
                "codex", "--item", self.id("codex", "new"), answers=[number, "y"], spread=("1",)
            )
        self.assertEqual(code, 0, out + err)
        self.assertEqual(built.call_count, 1)

    def test_a_consumer_whose_item_cannot_be_read_is_not_offered(self):
        self.source(text=None, servers={"new": NEW})
        codex = type(adapters.get_adapter("codex"))
        with mock.patch.object(codex, "raw_member", return_value=UNKNOWN):
            shown = self.run_spread("claude", "new", "install")
        self.assertEqual(self.offered(shown), ["Antigravity", "OpenCode"])
        self.assertIn(_decide.CANNOT_READ, self.refusal(shown, "codex"))
        self.assertEqual(self.commands("codex"), {})

    def test_a_disabled_tool_is_never_offered(self):
        self.source(text=None, servers={"new": NEW}, off=("agy",))
        shown = self.run_spread("codex", "new", "install")
        self.assertEqual(self.offered(shown), ["Claude Code", "OpenCode"])
        self.assertEqual(self.owners("new"), {"claude", "codex", "opencode"})


class InstructionsTests(SpreadCase):
    ITEM = "instructions"

    def text_file(self, tool: str) -> Path:
        return self.paths(tool).instructions

    def appendix(self, *tools: str, text: str | None = None) -> None:
        for tool in tools:
            body = text if text is not None else f"Only for {tool}.\n"
            (self.env.config_dir / resolve.appendix_name(tool)).write_text(body, "utf-8")

    def synced_text(self, *tools: str) -> None:
        """All synced; `tools` have a part of their own."""
        self.source(text=TEXT)
        self.appendix(*tools)
        self.sync()

    def edit_claude(self) -> None:
        path = self.text_file("claude")
        path.write_bytes(path.read_bytes().replace(TEXT.encode(), (TEXT + "Mine.\n").encode()))

    def behind(self, *tools: str) -> None:
        """All synced, then the file of `claude` edited by hand."""
        self.synced_text(*tools)
        self.edit_claude()

    def settle(self, action: str, *more: str, spread=("all",), expect: int = 0) -> str:
        return self.run_spread(
            "claude",
            self.ITEM,
            action,
            *more,
            spread=spread,
            kind=Kind.INSTRUCTIONS,
            expect=expect,
        )

    def test_promote_spreads_with_each_appendix(self):
        self.behind("claude", "codex")
        before, count = self.snapshot()
        shown = self.settle("promote")
        self.assertEqual(self.offered(shown), ["Antigravity", "Codex", "OpenCode"])
        codex = self.text_file("codex").read_text("utf-8")
        self.assertIn("Mine.\n", codex)
        self.assertIn("Only for codex.", codex)
        self.assertNotIn("Only for claude.", codex)
        for tool in ("agy", "opencode"):
            self.assertNotIn("Only for", self.text_file(tool).read_text("utf-8"))
        self.assertEqual(self.owners(self.ITEM, Kind.INSTRUCTIONS), set(TOOLS))
        self.assert_sync_leaves(Kind.INSTRUCTIONS, *TOOLS)
        self.assert_one_undo(before, count)

    def test_promote_of_another_tools_version_writes_nothing_there(self):
        self.synced_text()
        self.edit_claude()
        theirs = b"# Theirs\n"
        self.text_file("codex").write_bytes(theirs)
        before, count = self.snapshot()
        # the version of Codex, the second in the list
        shown = self.settle("promote", "2")
        self.assertIn(preview.RECORD_ONLY.format(label="Codex"), shown)
        self.assertNotIn(".codex", shown.split("Files and commands, in this order:")[1])
        self.assertEqual(self.text_file("codex").read_bytes(), theirs)
        self.assertNotIn(("codex", "instructions", "instructions"), self.rows())
        self.assert_sync_leaves(Kind.INSTRUCTIONS, *TOOLS)
        self.assert_one_undo(before, count)

    def one_file(self, tool: str, other: str) -> None:
        """From now on the instructions file of `tool` is a link to that of `other`."""
        self.text_file(tool).unlink()
        os.symlink(self.text_file(other), self.text_file(tool))

    @unittest.skipUnless(fsops.can_create_symlinks(), "no symlinks")
    def test_two_consumers_of_one_file_get_one_edit(self):
        self.behind()
        self.one_file("codex", "opencode")
        before, count = self.snapshot()
        shown = self.settle("promote")
        self.assertEqual(self.offered(shown), ["Antigravity", "Codex", "OpenCode"])
        # the shared config, Antigravity and the one file of the two others
        self.assertEqual(shown.count(": write the shared instructions\n"), 3, shown)
        self.assertEqual(len(self.also(shown)), 3, shown)
        self.assertEqual(self.text_file("codex").read_bytes(), (TEXT + "Mine.\n").encode())
        self.assertTrue(self.text_file("codex").is_symlink())
        self.assertEqual(self.owners(self.ITEM, Kind.INSTRUCTIONS), set(TOOLS))
        self.assert_sync_leaves(Kind.INSTRUCTIONS, *TOOLS)
        self.assert_one_undo(before, count)

    @unittest.skipUnless(fsops.can_create_symlinks(), "no symlinks")
    def test_a_tool_that_reads_the_written_file_is_not_said_to_change_later(self):
        self.behind()
        self.one_file("codex", "opencode")
        shown = self.settle("promote", spread=("2",))  # Codex alone
        self.assertEqual(self.also(shown), ["Codex"])
        self.assertIn("The same file holds the instructions of OpenCode", shown)
        self.assertNotIn("OpenCode is not changed now", shown)

    @unittest.skipUnless(fsops.can_create_symlinks(), "no symlinks")
    def test_a_file_that_holds_the_text_already_is_adopted_for_both_of_its_tools(self):
        self.synced_text()
        self.one_file("codex", "opencode")
        self.source(text=TEXT + "New.\n")
        theirs = (TEXT + "New.\n").encode()
        self.text_file("opencode").write_bytes(theirs)
        before, count = self.snapshot()
        records = self.ledger()[1]
        # no `sync` writes such a file, so neither tool is offered; the plan must still hold up
        with mock.patch.object(_decide.World, "_verdict", return_value=(True, None)):
            shown = self.settle("apply-shared")
        self.assertEqual(self.also(shown), ["Antigravity", "Codex", "OpenCode"])
        self.assertEqual(self.text_file("opencode").read_bytes(), theirs)
        for tool in ("codex", "opencode"):
            self.assertIn(preview.RECORD_ONLY.format(label=LABELS[tool]), shown)
            key = (tool, "instructions", "instructions")
            self.assertNotEqual(self.ledger()[1][key], records[key], tool)
        self.assert_one_undo(before, count)

    @unittest.skipUnless(fsops.can_create_symlinks(), "no symlinks")
    def test_two_consumers_of_one_file_that_need_different_text_are_refused(self):
        self.synced_text()
        self.one_file("codex", "opencode")
        self.appendix("codex")
        self.edit_claude()
        shared = self.text_file("opencode").read_bytes()
        shown = self.settle("promote")
        self.assertEqual(self.offered(shown), ["Antigravity"])
        for tool in ("codex", "opencode"):
            self.refusal(shown, tool)
        self.assertEqual(self.text_file("opencode").read_bytes(), shared)

    @unittest.skipUnless(fsops.can_create_symlinks(), "no symlinks")
    def test_a_consumer_of_the_file_of_the_selected_tool_is_not_planned_again(self):
        self.synced_text()
        self.one_file("codex", "claude")
        self.source(text=TEXT + "New.\n")
        shown = self.settle("apply-shared")
        self.assertEqual(self.offered(shown), ["Antigravity", "OpenCode"])
        self.assertIn(
            resolve.SAME_FILE_IN_SCOPE.format(label="Claude Code"), self.refusal(shown, "codex")
        )
        self.assertEqual(self.text_file("codex").read_bytes(), (TEXT + "New.\n").encode())

    @unittest.skipUnless(fsops.can_create_symlinks(), "no symlinks")
    def test_a_consumer_file_that_leads_into_the_shared_config_is_not_offered(self):
        self.behind()
        inside = self.env.config_dir / "notes.md"
        inside.write_bytes(TEXT.encode())
        self.text_file("codex").unlink()
        os.symlink(inside, self.text_file("codex"))
        shown = self.settle("promote")
        self.assertNotIn("Codex", self.offered(shown))
        self.assertEqual(inside.read_bytes(), TEXT.encode())


class SizeTests(SpreadCase):
    def test_a_version_that_a_tool_cannot_hold_is_not_offered_to_the_shared_config(self):
        self.source(text=TEXT)
        self.sync()
        self.paths("claude").instructions.write_bytes(b"x" * 24_000 + b"\n")
        data = self.preview("claude")
        [row] = [r for r in data["choices"] if r["kind"] == "instructions"]
        self.assertNotIn("promote", row["actions"])
        reasons = " ".join(b["reason"] for b in data["blockers"])
        self.assertIn("Antigravity could not hold", reasons)


class SkillTests(SpreadCase):
    def setUp(self) -> None:
        super().setUp()
        self.source(text=None, skills=("demo",))

    def entry(self, tool: str) -> Path:
        return self.paths(tool).skills_dir / "demo"

    def shared_skill(self) -> Path:
        return self.env.config_dir / "skills" / "demo"

    def settle(self, tool: str, action: str, *, spread=("all",), expect: int = 0) -> str:
        return self.run_spread(
            tool, "demo", action, spread=spread, kind=Kind.SKILLS, expect=expect
        )

    def assert_leads_to_shared(self, *tools: str) -> None:
        for tool in tools:
            self.assertTrue(fsops.same_target(self.entry(tool), self.shared_skill()), tool)

    def listed(self) -> list[str]:
        manifest = self.paths("agy").skills_dir.parent / "skills.json"
        if not manifest.exists():
            return []
        return [e["path"] for e in json.loads(manifest.read_text("utf-8"))["entries"]]

    def test_install_makes_one_link_for_two_claims(self):
        before, count = self.snapshot()
        shown = self.settle("codex", "install")
        self.assertEqual(self.offered(shown), ["Antigravity", "Claude Code", "OpenCode"])
        self.assertEqual(self.entry("codex"), self.entry("opencode"))
        commands = shown.split("Files and commands, in this order:")[1]
        links = re.findall(r"^  \d+\. link (.+?) -> ", commands, re.MULTILINE)
        self.assertEqual(len(links), len(set(links)), commands)
        self.assertEqual(len(links), 2, commands)  # one for Claude Code, one for the two others
        self.assert_leads_to_shared("claude", "codex", "opencode")
        self.assertTrue(
            any(fsops.same_target(path, self.shared_skill()) for path in self.listed()),
            self.listed(),
        )
        self.assertEqual(self.owners("demo", Kind.SKILLS), set(TOOLS))
        self.assert_sync_leaves(Kind.SKILLS, *TOOLS)
        self.assert_one_undo(before, count)

    def test_a_sharer_of_the_folder_that_is_not_chosen_is_named_as_before(self):
        shown = self.settle("codex", "install", spread=("",))
        self.assertIn("so it gets this skill too.", shown)
        shown = self.settle("claude", "install", spread=("",))
        self.assertIn(resolve.SPREAD_QUESTION, shown)

    def test_a_chosen_sharer_is_not_said_to_get_it_by_the_way(self):
        shown = self.settle("codex", "install", spread=("3",))  # OpenCode
        self.assertEqual(self.also(shown), ["OpenCode"])
        self.assertNotIn("so it gets this skill too.", shown)

    def move_shared_config(self) -> None:
        """The shared config is in another folder from now on: every link and the manifest entry
        lead to the old one, as all-agents left them."""
        moved = self.root / "moved-config"
        shutil.copytree(self.env.config_dir, moved)
        self.env = replace(self.env, config_dir=moved)

    def test_apply_shared_relinks_the_links_and_the_manifest_of_consumers(self):
        self.sync()
        self.move_shared_config()
        before, count = self.snapshot()
        shown = self.settle("claude", "apply-shared")
        self.assertEqual(self.offered(shown), ["Antigravity", "Codex", "OpenCode"])
        self.assert_leads_to_shared("claude", "codex", "opencode")
        self.assertTrue(
            all(fsops.same_target(path, self.shared_skill()) for path in self.listed()),
            self.listed(),
        )
        self.assert_sync_leaves(Kind.SKILLS, *TOOLS)
        self.assert_one_undo(before, count)

    def test_a_consumer_with_a_folder_of_its_own_is_not_offered(self):
        self.skill(self.entry("claude"))
        (self.entry("claude") / "mine.md").write_text("by hand", "utf-8")
        kept = self.everything()
        shown = self.settle("codex", "install")
        self.assertEqual(self.offered(shown), ["Antigravity", "OpenCode"])
        self.assert_advised(shown, "claude")
        after = self.everything()
        name = (self.entry("claude") / "mine.md").relative_to(self.root).as_posix()
        self.assertEqual(after[name], kept[name])

    def test_skill_import_never_offers_other_tools(self):
        self.source(text=None)
        self.skill(self.entry("claude"))
        shown = self.settle("claude", "import")
        self.assertEqual(self.asked(shown), [])
        self.assertIn(resolve.SKILL_IMPORT_LATER, shown)
        for tool in ("agy", "codex", "opencode"):
            self.assertFalse(os.path.lexists(self.entry(tool)), tool)

    def test_delete_local_never_offers_other_tools(self):
        self.sync()
        # a `sync` would remove it from all three; `delete-local` is about the one that was named
        tools = ("claude", "codex", "opencode")
        self.source(text=None, skills=("demo",), exclude={tool: ["demo"] for tool in tools})
        shown = self.settle("claude", "delete-local")
        self.assertEqual(self.asked(shown), [])
        self.assertTrue(os.path.lexists(self.entry("codex")))

    def test_a_consumer_folder_that_leads_into_the_shared_config_is_not_offered(self):
        inside = self.env.config_dir / "linked"
        inside.mkdir()
        folder = self.paths("claude").skills_dir
        shutil.rmtree(folder, ignore_errors=True)
        fsops.create_dir_link(folder, inside)
        shown = self.settle("codex", "install")
        self.assertEqual(self.offered(shown), ["Antigravity", "OpenCode"])
        self.assertIn("leads into the shared config folder", self.refusal(shown, "claude"))
        self.assertEqual(list(inside.iterdir()), [])


class PlanTests(SpreadCase):
    """`World.batch` and `World.check_again` as the command calls them."""

    def planned(self, *, spread=("",)) -> list[tuple]:
        """`(world, decisions, scope, batch)` of every plan of one run that is not confirmed."""
        found, real = [], _decide.World.batch

        def record(world, decisions, **options):
            batch = real(world, decisions, **options)
            found.append((world, decisions, options.get("spread"), batch))
            return batch

        number = self.number("claude", "install", Kind.MCP, "new")
        with mock.patch.object(_decide.World, "batch", record):
            code, out, err = self.resolve(
                "claude", "--item", self.id("claude", "new"), answers=[number, "n"], spread=spread
            )
        self.assertEqual(code, 0, out + err)
        return found

    def test_disable_rechecked_for_origin_and_forced_scope(self):
        self.source(text=None, servers={"new": NEW, "held": dict(OLD, disabled_for=["claude"])})
        world, decisions, _, batch = self.planned()[-1]
        ref = replace(next(iter(decisions)), key="held")
        for choice in (resolve.Choice.DELETE_LOCAL, resolve.Choice.REMOVE_SHARED):
            refused = world.batch({ref: world.decision(choice)})
            self.assertIn("disabled_for", str(refused.blockers))
            self.assertFalse(refused.grants or refused.disown or refused.plan.work)
        other = replace(world, tool="codex")
        theirs = replace(ref, tool="codex")
        decision = other.decision(resolve.Choice.PROMOTE, "claude")
        self.assertTrue(other.batch({theirs: decision}).blockers)
        forced = _decide.Spread(offered={"claude": (theirs,)})
        for action in (decision, other.decision(resolve.Choice.REMOVE_SHARED)):
            widened = other._widened({theirs: action}, world.source, world.desired, forced)
            self.assertFalse(widened.adopt or widened.disown)
            self.assertTrue(widened.parts[0].blockers)
        self.source(text=None, servers={"new": NEW, "held": OLD})
        with self.assertRaisesRegex(PlanError, "shared config changed"):
            world.check_again(batch, cli_observer(self.env))

    def test_disable_still_reports_lossy_and_fatal_storage(self):
        remote = {"url": "https://example.org", "headers": {"X-Key": "${DEMO_VAR}"}}
        for fields, field in ((dict(NEW, env_vars=["DEMO_VAR"]), "env_vars"), (remote, "header")):
            self.source(text=None, servers={"new": dict(fields, disabled_for=["agy"])})
            world, decisions, _, batch = self.planned()[-1]
            desired, plan = world._after_plan(batch)
            ref = replace(next(iter(decisions)), tool="agy")
            effect = world._later_effect(plan, ref, desired["agy"].mcp["new"])
            self.assertIn(field, effect)

    def test_no_other_tool_in_scope_plans_as_without_the_argument(self):
        self.source(text=None, servers={"new": NEW})
        world, decisions, _scope, _batch = self.planned()[-1]
        plain, none = world.batch(decisions), world.batch(decisions, spread=_decide.Spread())
        self.assertEqual(
            [op.description for op in plain.plan.ops], [op.description for op in none.plan.ops]
        )
        self.assertEqual(plain.settled, none.settled)
        self.assertEqual(plain.plan.observed, none.plan.observed)
        self.assertEqual({ref.tool for ref in [*none.settled, *none.plan.observed]}, {"claude"})

    def test_check_again_sees_a_change_in_another_tool(self):
        self.source(text=None, servers={"new": NEW})
        world, _decisions, scope, batch = self.planned(spread=("all",))[-1]
        self.assertIn("codex", scope.offered)
        observer = cli_observer(self.env)
        world.check_again(batch, observer)  # as it was shown
        self.user_server("codex", "new", "meanwhile")
        with self.assertRaisesRegex(PlanError, "an item of codex changed"):
            world.check_again(batch, observer)


class MixedTests(SpreadCase):
    def setUp(self) -> None:
        super().setUp()
        self.source(text=TEXT, servers={"new": NEW}, skills=("demo",))

    def settle_all(self, *, spread=("all",), expect: int = 0, confirm: str = "y", at_confirm=None):
        """`install`/`apply-shared` of the three items of Claude Code."""
        items = (("new", Kind.MCP), ("instructions", Kind.INSTRUCTIONS), ("demo", Kind.SKILLS))
        rows = {(r["kind"], r["name"]): r for r in self.preview("claude")["choices"]}
        numbers, flags = [], []
        for row in self.preview("claude")["choices"]:
            key = (row["kind"], row["name"])
            action = "apply-shared" if "apply-shared" in row["actions"] else "install"
            numbers.append(str(rows[key]["actions"].index(action) + 1))
            flags += ["--item", self.id("claude", row["name"], Kind(row["kind"]))]
        self.assertEqual(len(numbers), len(items), rows)

        def answer() -> str:
            if at_confirm is not None:
                at_confirm()
            return confirm

        code, out, err = self.resolve(
            "claude", *flags, answers=[*numbers, answer], spread=spread
        )
        self.assertEqual(code, expect, out + err)
        self.assertNotIn("Traceback", out + err)
        return out + err

    def linked_config(self) -> tuple[Path, str] | None:
        """The MCP file of Codex as a relative link, where this account can make one."""
        if not fsops.can_create_symlinks():
            return None
        path = self.paths("codex").mcp
        kept = path.parent / "kept" / path.name
        kept.parent.mkdir(parents=True)
        kept.write_bytes(b"# mine\n")
        relative = os.path.join("kept", path.name)
        os.symlink(relative, path)
        return path, relative

    def test_one_operation_for_every_kind_and_tool_and_one_undo(self):
        linked = self.linked_config()
        before, count = self.snapshot()
        shown = self.settle_all(spread=("1,2",))  # Antigravity and Codex
        self.assertEqual(self.offered(shown), ["Antigravity", "Codex", "OpenCode"])
        self.assertEqual(len(self.operations()), count + 1)
        for tool in ("claude", "codex", "agy"):
            self.assertEqual(self.commands(tool), {"new": "new"}, tool)
            self.assertIn(TEXT.strip(), self.paths(tool).instructions.read_text("utf-8"))
        self.assertEqual(self.commands("opencode"), {})
        self.assertFalse(self.paths("opencode").instructions.exists())
        commands = shown.split("Files and commands, in this order:")[1]
        self.assertLess(commands.index("run "), commands.index("create file"), commands)
        self.assert_sync_leaves(Kind.MCP, "claude", "codex", "agy")
        self.assert_sync_leaves(Kind.INSTRUCTIONS, "claude", "codex", "agy")
        self.assert_sync_leaves(Kind.SKILLS, "claude", "codex", "agy")
        self.assert_one_undo(before, count)
        if linked:
            path, relative = linked
            self.assertEqual(os.readlink(path), relative)
            self.assertEqual(path.read_bytes(), b"# mine\n")

    def test_preview_names_every_extra_file_and_command(self):
        shown = self.settle_all(confirm="n")
        self.assertIn("Cancelled. Nothing was written.", shown)
        commands = shown.split("Files and commands, in this order:")[1]
        for tool in TOOLS:
            if tool != "claude":  # its servers are written by its own CLI
                self.assertIn(self.paths(tool).mcp.name, commands, tool)
            self.assertIn(self.paths(tool).instructions.name, commands, tool)
        self.assertIn("mcp add-json", commands)

    def test_an_item_of_a_consumer_changed_before_the_confirmation_is_stale(self):
        changes = {
            "server file": lambda: self.user_server("codex", "new", "meanwhile"),
            "instructions": lambda: self.paths("codex").instructions.write_text("x", "utf-8"),
            "skill entry": lambda: self.skill(self.paths("codex").skills_dir / "demo"),
            "manifest": lambda: (self.paths("agy").skills_dir.parent / "skills.json").write_text(
                json.dumps({"entries": [{"path": (self.root / "x" / "demo").as_posix()}]}), "utf-8"
            ),
        }
        for what, change in changes.items():
            with self.subTest(what=what):
                self.setUp()
                for tool in ("codex", "agy"):
                    self.paths(tool).instructions.parent.mkdir(parents=True, exist_ok=True)
                after = []

                def then() -> None:
                    change()
                    after.append(self.snapshot())

                shown = self.settle_all(at_confirm=then, expect=4)
                self.assertIn("nothing was written", shown)
                self.assert_nothing_written(*after[0])

    def test_the_record_of_a_consumer_changed_under_the_lock_is_stale(self):
        real = engine_apply.apply_plan
        after = []

        def meanwhile(*args, **kwargs):
            journal.set_owned(self.env.state_dir, "codex", "mcp", {"new"})
            after.append(self.snapshot())
            return real(*args, **kwargs)

        with mock.patch("one_setup_all_agents.commands.resolve.apply_plan", side_effect=meanwhile):
            self.settle_all(expect=4)
        self.assert_nothing_written(*after[0])

    def test_a_consumer_that_reads_back_differently_reverts_the_run(self):
        before, count = self.snapshot()
        real = _decide.World.read_back

        def lying(world, batch, observer):
            def view(ref, member, wanted):
                found = observer.view(ref, member, wanted)
                return replace(found, local=b"other") if ref.tool == "codex" else found

            return real(world, batch, replace(observer, view=view))

        with mock.patch.object(_decide.World, "read_back", lying):
            shown = self.settle_all(expect=4)
        self.assertIn("an item of codex is not as it was shown", shown)
        self.assertEqual(self.state_of(), before, shown)

    def test_a_blocker_of_one_tool_after_the_choice_asks_again_without_it(self):
        codex = type(adapters.get_adapter("codex"))
        with mock.patch.object(codex, "planned_member", return_value=UNKNOWN):
            shown = self.run_spread("claude", "new", "install", spread=("all", "all"))
        first, second = self.asked(shown)
        self.assertEqual(first, ["Antigravity", "Codex", "OpenCode"])
        self.assertEqual(second, ["Antigravity", "OpenCode"])
        blocked = shown.split(resolve.SPREAD_BLOCKED_HEAD)[1].split(resolve.SPREAD_QUESTION)[0]
        self.assertIn("Codex", blocked)
        self.assertEqual(self.owners("new"), {"claude", "agy", "opencode"})
        self.assertEqual(self.commands("codex"), {})

    def test_choosing_none_after_a_blocker_writes_the_selected_tool_alone(self):
        codex = type(adapters.get_adapter("codex"))
        with mock.patch.object(codex, "planned_member", return_value=UNKNOWN):
            shown = self.run_spread("claude", "new", "install", spread=("all", ""))
        self.assertIn(resolve.SPREAD_NONE.format(label="Claude Code"), shown)
        self.assertEqual(self.owners("new"), {"claude"})

    def test_a_blocker_of_the_selected_tool_is_a_clash_with_the_choice(self):
        real = _decide.World.batch

        def clash(world, decisions, **options):
            found = real(world, decisions, **options)
            if "codex" not in getattr(options.get("spread"), "offered", ()):
                return found
            return replace(found, blockers={next(iter(decisions)): ("demo reason",)})

        with mock.patch.object(_decide.World, "batch", clash):
            shown = self.run_spread("claude", "new", "install", spread=("all", ""))
        said = resolve.SPREAD_CLASH.format(label="Claude Code")
        self.assertIn(f"{said}\n  MCP server new: demo reason\n", shown)
        self.assertNotIn(resolve.SPREAD_BLOCKED_HEAD, shown)
        first, second = self.asked(shown)
        self.assertEqual(first, second)
        self.assertEqual(self.owners("new"), {"claude"})

    @unittest.skipUnless(fsops.can_create_symlinks(), "no symlinks")
    def test_two_tools_whose_files_are_one_place_are_asked_again(self):
        claude = self.paths("claude").mcp
        claude.write_bytes(b'{"mcpServers": {}}')
        agy = self.paths("agy").mcp
        agy.parent.mkdir(parents=True, exist_ok=True)
        os.symlink(claude, agy)
        shown = self.run_spread("agy", "new", "install", spread=("1", "3"))
        said = resolve.SPREAD_CLASH.format(label="Antigravity")
        self.assertIn(f"{said}\n  all of them: ", shown)
        self.assertNotIn(resolve.SPREAD_BLOCKED_HEAD, shown)
        first, second = self.asked(shown)
        self.assertEqual(first, second)
        self.assertEqual(self.owners("new"), {"agy", "opencode"})

    def test_only_new_shared_text_leaves_the_shared_files_as_one_tool_would(self):
        self.settle_all()
        shared = (self.env.config_dir / INSTRUCTIONS_NAME).read_bytes()
        self.assertEqual(shared, TEXT.encode())
        servers = json.loads((self.env.config_dir / MCP_NAME).read_text("utf-8"))["servers"]
        self.assertEqual(list(servers), ["new"])


if __name__ == "__main__":
    unittest.main()
