"""`all-agents resolve` for MCP servers (docs/decisions/0026), against the four real adapters.

Each action is checked the same way: only what was chosen changes, `status` and a following `sync`
have nothing left to do for it, and `undo` gives everything back.
"""

import json
import unittest
from dataclasses import replace
from unittest import mock

import _bootstrap  # noqa: F401  (adds src/ to sys.path)
from one_setup_all_agents import adapters
from one_setup_all_agents.commands import _decide
from one_setup_all_agents.commands import resolve as command
from one_setup_all_agents.config_source import MCP_NAME, ServerEntry, SourceError
from one_setup_all_agents.engine import journal, plan, preflight
from one_setup_all_agents.engine.errors import PlaceError
from one_setup_all_agents.model import UNKNOWN, ItemRef, Kind, McpServer, OwnedView, RunCli, Scope
from resolve_support import KEEP, NEW, OLD, SECRET, ActionCase, readable
from status_support import TOOLS


class ConflictTests(ActionCase):
    def test_disable_variant_projects_only_policy_switch_differences(self):
        entry = dict(OLD, disabled_for=["codex"])
        self.source(text=None, servers={"change": entry})
        self.sync()
        self.write_servers("codex", {"change": dict(NEW, enabled=False)})
        self.set_commands("agy", {"change": "new"})
        shown = self.settle("codex", "change", "promote")
        self.assertNotIn("Which version", shown)
        self.undo()
        self.set_commands("agy", {"change": "another"})
        shown = self.settle("codex", "change", "promote", "2")
        self.assertEqual(self.shared()["change"], dict(entry, command="another"))
        self.assertIn("version of Antigravity", shown)

    def test_variant_disappears_while_showing_validated_versions(self):
        self.source(text=None, servers={"change": dict(OLD, disabled_for=["codex"])})
        self.sync()
        self.write_servers("codex", {"change": dict(NEW, enabled=False)})
        self.set_commands("agy", {"change": "another"})
        number = self.actions("codex", "change").index("promote") + 1
        say = command.say

        def disappear(ctx, line):
            say(ctx, line)
            if line.startswith("Other tools have their own version"):
                self.write_servers("codex", {})
                self.before = self.everything()

        with mock.patch.object(command, "say", disappear):
            code, out, err = self.resolve("codex", answers=[str(number), "1"])
        self.assertEqual(code, 4, out + err)
        self.assertEqual(self.everything(), self.before)
        versions = out.split("Other tools have their own version")[1]
        self.assertIn('"command": "new"', versions)
        self.assertIn('"command": "another"', versions)
        self.assertNotIn('"enabled": false', versions)

    def test_unreadable_selectors_only_get_their_own_disable_reason(self):
        self.source(text=None, servers={"held": dict(OLD, disabled_for=["claude"]), "ok": NEW})
        self.break_mcp("claude")
        ordinary = self.preview("claude", "--item", "ok", expect=3)
        held = self.preview("claude", "--item", "held", expect=3)
        for result in (ordinary, held):
            self.assertEqual(len(result["choices"]), 1)
            self.assertEqual(result["choices"][0]["state"], "unreadable")
            self.assertEqual(result["choices"][0]["actions"], ["skip"])
        errors = [b["reason"] for b in ordinary["blockers"]]
        self.assertTrue(errors)
        self.assertNotIn("disabled_for", str(errors))
        reasons = [b["reason"] for b in held["blockers"]]
        self.assertIn("cannot parse", errors[0])
        self.assertCountEqual(reasons, [*errors, next(r for r in reasons if "disabled_for" in r)])

    def test_absent_protected_server_is_an_issue_without_a_difference(self):
        self.source(text=None, servers={"held": dict(OLD, disabled_for=["claude"])})
        code, out, err = self.run_command(
            "resolve", "--tool", "claude", "--preview", "--item", "held"
        )
        self.assertEqual(code, 0, out + err)
        self.assertIn("1 item(s) need attention", out)
        self.assertIn("disabled_for", out)
        self.assertNotIn("differ from the shared config", out)

    def test_disable_ambiguous_name_and_unreadable_selection(self):
        self.source(
            text=None, servers={"held": dict(OLD, disabled_for=["claude"])}, skills=("held",)
        )
        self.break_mcp("claude")
        code, out, err = self.run_command(
            "resolve", "--tool", "claude", "--preview", "--item", "held"
        )
        self.assertEqual(code, 2, out + err)
        self.assertIn("more than one item", out + err)
        result = self.preview("claude", "--item", self.id("claude", "held"), expect=3)
        self.assertIn("disabled_for", str(result["blockers"]))
        self.assertEqual(result["choices"][0]["actions"], ["skip"])

    def test_protected_name_or_id_only_allows_policy_and_skip(self):
        self.source(text=None, servers={"held": dict(OLD, disabled_for=["claude"]), "ok": NEW})
        for selector in ("held", self.id("claude", "held")):
            result = self.preview("claude", "--item", selector)
            self.assertEqual(result["choices"][0]["actions"], ["disable", "enable", "skip"])
        self.preview("claude", "--item", "ok")

    def test_promote_disabled_origin_preserves_policy_and_undo(self):
        entry = dict(OLD, disabled_for=["codex"], description="keep")
        self.source(text=None, servers={"change": entry})
        self.sync()
        self.write_servers("codex", {"change": dict(NEW, enabled=False)})
        before = self.files()
        self.settle("codex", "change", "promote")
        self.assertEqual(self.shared()["change"], dict(entry, command="new"))
        self.undo()
        self.assertEqual(self.files(), before)
        self.write_servers("codex", {"change": NEW})
        self.assertNotIn("promote", self.actions("codex", "change"))

    """Every conflict that the recorded versions of 0024 can make has a way out."""

    def edited(self, tool: str) -> None:
        self.source(servers={"keep": KEEP, "change": OLD})
        self.sync()
        self.edit_tool(tool)

    def test_a_server_that_somebody_edited_in_the_tool(self):
        def check(tool):
            self.edited(tool)
            self.assertEqual(
                self.actions(tool, "change"), ["apply-shared", "promote", "remove-shared", "skip"]
            )
            for action in ("apply-shared", "promote", "remove-shared"):
                shown = self.act(tool, "change", action)
                self.assertNotIn("From now on", shown, "all-agents looks after it already")

        self.in_each_tool(check)

    def test_what_each_action_writes_for_it(self):
        def check(tool):
            for action, local, shared in (
                ("apply-shared", "old", OLD),
                ("promote", "by-hand", {"command": "by-hand"}),
                ("remove-shared", None, None),
            ):
                self.edited(tool)
                self.settle(tool, "change", action)
                self.assertEqual(self.commands(tool).get("change"), local)
                self.assertEqual(self.commands(tool)["keep"], "keep")
                self.assertEqual(self.shared().get("change"), shared)
                owned = (tool, "mcp", "change") in journal.owned_items(self.state)
                self.assertEqual(owned, shared is not None)
                self.setUp()

        self.in_each_tool(check)

    def test_a_server_that_somebody_deleted_in_the_tool(self):
        def check(tool):
            self.source(servers={"keep": KEEP, "gone": OLD})
            self.sync()
            self.set_commands(tool, {"keep": "keep"})
            self.assertEqual(self.actions(tool, "gone"), ["install", "remove-shared", "skip"])
            self.act(tool, "gone", "install")
            shown = self.act(tool, "gone", "remove-shared")
            self.assertIn("has it no more, so all-agents stops looking after it there", shown)

        self.in_each_tool(check)

    def test_a_server_without_a_recorded_version(self):
        """After an upgrade the versions are missing, so an item that differs was a conflict."""

        def check(tool):
            for action in ("apply-shared", "promote"):
                self.source(servers={"keep": KEEP, "change": OLD})
                self.sync()
                self.source(servers={"keep": KEEP, "change": NEW})
                self.version_1()
                self.act(tool, "change", action)
                self.settle(tool, "change", action)
                self.assertIn((tool, "mcp", "change"), self.baselines())
                self.setUp()

        self.in_each_tool(check)

    def test_a_timeout_that_the_shared_config_dropped_and_set_again(self):
        with_timeout = {**OLD, "startup_timeout_sec": 9}
        for tool in ("codex", "opencode"):
            for action in ("apply-shared", "promote"):
                with self.subTest(tool=tool, action=action):
                    self.setUp()
                    self.source(servers={"change": OLD})
                    self.sync()
                    path = self.paths(tool).mcp
                    text = path.read_text("utf-8")
                    old, new = (
                        ("command = ", "startup_timeout_sec = 77\ncommand = ")
                        if tool == "codex"
                        else ('"command": ', '"timeout": {"startup": 77000}, "command": ')
                    )
                    path.write_text(text.replace(old, new), "utf-8")
                    self.source(servers={"change": with_timeout})
                    code, out, _err = self.run_command("sync", "--yes")
                    self.assertEqual(code, 3, out)
                    self.act(tool, "change", action)
                    self.settle(tool, "change", action)
                    seconds = 9 if action == "apply-shared" else 77
                    self.assertEqual(self.shared()["change"]["startup_timeout_sec"], seconds)
                    held = adapters.get_adapter(tool).read_mcp(self.env, Scope.GLOBAL)["change"]
                    self.assertEqual(held.startup_timeout_sec, seconds)

    def test_a_server_the_shared_config_dropped_after_somebody_edited_it(self):
        def check(tool):
            self.edited(tool)
            self.source(servers={"keep": KEEP})
            self.assertEqual(self.actions(tool, "change"), ["apply-shared", "import", "skip"])
            shown = self.act(tool, "change", "apply-shared")
            self.assertIn("because the shared config does not have it for this tool", shown)
            self.act(tool, "change", "import", "1")  # the others have the old one

        self.in_each_tool(check)


class ForeignServerTests(ActionCase):
    """Servers that all-agents never wrote."""

    def mine(self, tool: str, **shared) -> None:
        self.source(servers={"keep": KEEP})
        self.sync()
        self.set_commands(tool, {"keep": "keep", "mine": "user-cmd"})
        self.source(servers={"keep": KEEP, **shared})

    def test_a_server_that_only_the_tool_has(self):
        def check(tool):
            self.mine(tool)
            self.assertEqual(self.actions(tool, "mine"), ["delete-local", "import", "skip"])
            self.act(tool, "mine", "delete-local")
            self.act(tool, "mine", "import")
            before = readable(self.files())
            self.settle(tool, "mine", "import")
            self.assertEqual(self.shared()["mine"], {"command": "user-cmd"})
            self.assertIn((tool, "mcp", "mine"), journal.owned_items(self.state))
            after = readable(self.files())
            changed = {name for name in after if after[name] != before.get(name)}
            self.assertEqual(changed, {f"config/{MCP_NAME}"}, "an import writes no tool")

        self.in_each_tool(check)

    def test_delete_local_claims_nothing(self):
        def check(tool):
            self.mine(tool)
            before = self.ledger()
            shown = self.settle(tool, "mine", "delete-local")
            self.assertNotIn("From now on", shown)
            self.assertEqual(self.commands(tool), {"keep": "keep"})
            self.assertEqual((self.ledger(), self.shared()), (before, {"keep": KEEP}))

        self.in_each_tool(check)

    def test_a_server_that_differs_and_is_the_users(self):
        def check(tool):
            self.mine(tool, mine=NEW)
            for action in ("apply-shared", "promote"):
                shown = self.act(tool, "mine", action)
                self.assertIn("From now on all-agents looks after it in", shown)

        self.in_each_tool(check)

    def test_remove_shared_keeps_the_version_of_the_user(self):
        def check(tool):
            self.mine(tool, mine=NEW)
            shown = self.settle(tool, "mine", "remove-shared")
            self.assertIn("is not changed.", shown)
            self.assertNotIn("mine", self.shared())
            self.assertEqual(self.commands(tool)["mine"], "user-cmd")
            self.assertNotIn((tool, "mcp", "mine"), journal.owned_items(self.state))

        self.in_each_tool(check)

    def test_a_server_the_tool_never_had(self):
        def check(tool):
            self.source(servers={"new": NEW})
            self.act(tool, "new", "install")
            self.act(tool, "new", "remove-shared")

        self.in_each_tool(check)


class OtherToolsTests(ActionCase):
    def test_the_preview_says_what_the_next_sync_does_there(self):
        self.source(servers={"keep": KEEP, "change": OLD})
        self.sync()
        self.edit_tool("codex")
        self.edit_tool("agy", command="mine")
        shown = self.settle("codex", "change", "promote", "1")
        self.assertIn(
            "Claude Code is not changed now. The next `all-agents sync` changes it", shown
        )
        self.assertIn("Antigravity is not changed now. The next `all-agents sync` leaves it", shown)
        self.assertEqual(self.commands("claude")["change"], "old")
        self.yes(expect=3)
        self.assertEqual(self.commands("claude")["change"], "by-hand")
        self.assertEqual(self.commands("agy")["change"], "mine")

    def test_remove_shared_says_where_else_it_goes_away(self):
        self.source(servers={"keep": KEEP, "change": OLD})
        self.sync()
        self.edit_tool("codex")
        shown = self.settle("codex", "change", "remove-shared")
        self.assertIn("removes it there, if nobody has changed it by then", shown)
        self.assertEqual(self.commands("claude")["change"], "old")

    def test_remove_shared_looks_at_tools_that_are_turned_off(self):
        self.source(servers={"change": OLD})
        self.sync()
        self.source(servers={"change": OLD}, off=("agy",))
        self.edit_tool("codex")
        shown = self.settle("codex", "change", "remove-shared")
        self.assertIn("Antigravity: turned off in the shared config; it has this server too", shown)
        self.source(servers={"change": OLD}, off=("agy",))
        self.break_mcp("agy")
        shown = self.settle("codex", "change", "install", expect=0)
        self.source(servers={"change": NEW}, off=("agy",))
        shown = self.settle("codex", "change", "remove-shared")
        self.assertIn("it cannot be told whether it has this server", shown)

    def test_remove_shared_says_what_stays_in_another_tool(self):
        self.source(servers={"mine": OLD})
        self.set_commands("agy", {"mine": "old"})  # equal, and all-agents did not write it
        shown = self.settle("codex", "mine", "remove-shared")
        self.assertIn("keeps it there, because all-agents did not put it there", shown)
        self.yes()
        self.assertEqual(self.commands("agy"), {"mine": "old"})

    def test_a_tool_that_the_shared_server_is_not_for_has_no_version_to_offer(self):
        self.source(servers={"change": {**OLD, "tools": ["codex"]}})
        self.sync()
        self.edit_tool("codex")
        self.set_commands("agy", {"change": "mine"})
        self.assertNotIn("Other tools have their own", self.settle("codex", "change", "promote"))

    def variants(self) -> None:
        self.source(servers={"keep": KEEP})
        self.sync()
        self.set_commands("codex", {"keep": "keep", "mine": "one"})
        self.set_commands("agy", {"keep": "keep", "mine": "two"})

    def test_the_version_of_another_tool_can_be_chosen(self):
        self.variants()
        files, ledger = self.files(), self.ledger()
        shown = self.settle("codex", "mine", "import", "2")
        self.assertIn("Other tools have their own version of MCP server mine", shown)
        self.assertIn("the version of Antigravity is added to the shared config.", shown)
        self.assertEqual(self.shared()["mine"], {"command": "two"})
        self.assertEqual(
            (self.commands("codex")["mine"], self.commands("agy")["mine"]), ("two",) * 2
        )
        self.assertNotIn(("codex", "mcp", "mine"), self.rows())
        self.assertNotIn(("agy", "mcp", "mine"), journal.owned_items(self.state))
        self.undo()
        self.assertEqual((self.files(), self.ledger()), (files, ledger))

    def test_no_version_chosen_means_skipped(self):
        self.variants()
        before = self.everything()
        code, out, _err = self.resolve("codex", answers=["2", "nonsense"])
        self.assertEqual((code, self.everything()), (0, before))
        self.assertIn("Nothing chosen", out)

    def test_a_version_with_a_secret_is_explained_and_not_offered(self):
        self.variants()
        self.write_servers("agy", {"mine": {"command": "two", "env": {"DEMO_TOKEN": SECRET}}})
        code, out, _err = self.resolve("codex", answers=["2", "1", "n"])
        self.assertEqual(code, 0)
        self.assertIn("These cannot be used:\n  Antigravity: these values cannot go", out)
        self.assertNotIn("the version of Antigravity", out)
        self.assertNotIn(SECRET, out)

    def test_the_other_tool_changes_before_the_answer(self):
        self.variants()
        number = self.actions("codex", "mine").index("import") + 1

        def late() -> str:
            self.set_commands("agy", {"keep": "keep", "mine": "three"})
            self.before = self.files(), self.ledger()
            return "y"

        code, out, err = self.resolve("codex", answers=[str(number), "2", late])
        self.assertEqual(code, 4, out + err)
        self.assertEqual((self.files(), self.ledger()), self.before)


class SourceTests(ActionCase):
    """The shared config is edited in place."""

    TEXT = """// my servers
{
  "version": 1, /* format */
  "servers": {
    // keep this
    "keep": {"command": "keep", "tools": ["codex", "claude", "agy", "opencode"]},
    "change": {
      // why it is here
      "description": "demo",
      "command": "old", // the old one
      "env": {
        "A": "1", // first
        "B": "2"
      },
      "auth": "none"
    },
  },
}
"""

    def commented(self, newline: str = "\n") -> None:
        self.source()
        data = self.TEXT.replace("\n", newline).encode("utf-8")
        (self.env.config_dir / MCP_NAME).write_bytes(data)
        self.sync()

    def text(self) -> str:
        return (self.env.config_dir / MCP_NAME).read_bytes().decode("utf-8")

    def test_only_the_changed_fields_are_written(self):
        for newline in ("\n", "\r\n"):
            with self.subTest(newline=newline):
                self.setUp()
                self.commented(newline)
                entry = {"command": "new", "env": {"A": "1", "B": "3"}}
                self.write_servers("agy", {"keep": KEEP, "change": entry})
                self.settle("agy", "change", "promote")
                expected = self.TEXT.replace('"old"', '"new"').replace('"B": "2"', '"B": "3"')
                self.assertEqual(self.text(), expected.replace("\n", newline))

    def test_import_and_remove_leave_the_rest_alone(self):
        self.commented()
        self.set_commands("agy", {"keep": "keep", "mine": "m"})
        self.settle("agy", "mine", "import")
        self.assertIn('"mine": {\n      "command": "m"\n    }', self.text())
        start = self.TEXT.index('    "change"')
        self.assertTrue(self.text().startswith(self.TEXT[: self.TEXT.index("  },\n}")]))
        self.settle("agy", "change", "remove-shared")
        self.assertTrue(self.text().startswith(self.TEXT[:start]))
        self.assertNotIn("change", self.shared_names())

    def shared_names(self) -> list[str]:
        from one_setup_all_agents.config_source import load_source

        return list(load_source(self.env.config_dir, list(TOOLS)).servers)

    def test_promote_keeps_what_the_tool_cannot_hold(self):
        """Antigravity stores no timeout and no variable names, and no tool stores the rest."""
        only_here = {
            "description": "demo",
            "startup_timeout_sec": 5,
            "env_vars": ["DEMO_VAR"],
            "auth": "none",
            "tools": ["agy"],
        }
        self.source(servers={"change": {**OLD, **only_here}})
        self.sync()
        self.edit_tool("agy")
        self.settle("agy", "change", "promote")
        self.assertEqual(self.shared()["change"], {"command": "by-hand", **only_here})

    def test_promote_keeps_the_timeout_with_the_older_layout_of_opencode(self):
        """That layout has no place for one, so the tool says nothing about it."""
        only_here = {"startup_timeout_sec": 5}
        self.source(servers={"change": {**OLD, **only_here}})
        path = self.paths("opencode").mcp
        entry = {"type": "local", "command": ["by-hand"], "enabled": True}
        path.write_text(json.dumps({"mcp": {"change": entry}}), "utf-8")
        demo = McpServer(name="demo", command="x")
        stored = adapters.get_adapter("opencode").mcp_stored_fields(demo, self.env)
        self.assertNotIn("startup_timeout_sec", stored)
        self.settle("opencode", "change", "promote")
        self.assertEqual(self.shared()["change"], {"command": "by-hand", **only_here})

    def test_a_server_with_a_name_that_is_there_twice_is_refused(self):
        self.commented()
        self.edit_tool("agy")
        twice = self.text().replace('"command": "old",', '"command": "old", "command": "old",')
        (self.env.config_dir / MCP_NAME).write_bytes(twice.encode("utf-8"))
        row = self.choice("agy", "change")
        self.assertEqual(row["actions"], ["apply-shared", "remove-shared", "skip"])
        self.assertIn("twice", self.reasons("agy", "change", "promote"))

    def test_a_missing_source_file_is_created_by_an_import(self):
        self.source()
        (self.env.config_dir / MCP_NAME).unlink()
        self.user_server("agy", "mine")
        self.settle("agy", "mine", "import")
        self.assertEqual(self.shared(), {"mine": {"command": "user-cmd"}})
        self.undo()
        self.assertFalse((self.env.config_dir / MCP_NAME).exists())


class SecretTests(ActionCase):
    def refused(self, tool: str, entry: dict, name: str = "mine", action: str = "import") -> str:
        """The reason why `entry` cannot go into the shared config."""
        self.source(text=None)
        self.write_servers(tool, {name: entry})
        before = self.everything()
        code, out, err = self.run_command("resolve", "--tool", tool, "--preview", "--json")
        with mock.patch.object(command, "choose", return_value=None):
            text, terminal_err = self.resolve(tool)[1:]
        for shown in (out, err, text, terminal_err):
            self.assertNotIn(SECRET, shown)
        self.assertEqual((code, self.everything()), (0, before))
        data = json.loads(out)
        row = next(row for row in data["choices"] if row["kind"] == "mcp")
        self.assertNotIn(action, row["actions"])
        return next(b["reason"] for b in data["blockers"] if b["action"] == action)

    def test_a_secret_never_goes_into_the_shared_config(self):
        remote = {"url": "https://example.test/mcp"}
        cases = {
            "agy": [
                {"command": "x", "env": {"DEMO_TOKEN": SECRET}},
                {"serverUrl": remote["url"], "headers": {"X-Demo": "a literal value"}},
            ],
            "claude": [
                {"type": "stdio", "command": "x", "args": [], "env": {"DEMO_TOKEN": SECRET}},
                {"type": "http", **remote, "headers": {"X-Demo": "a literal value"}},
            ],
            "codex": [{"command": "x", "args": ["--token", SECRET]}],
            "opencode": [
                {"type": "local", "command": ["x"], "environment": {"DEMO_TOKEN": SECRET}},
                {"type": "remote", **remote, "headers": {"X-Demo": "a literal value"}},
            ],
        }
        for tool, entries in cases.items():
            for entry in entries:
                with self.subTest(tool=tool, entry=list(entry)):
                    self.setUp()
                    self.refused(tool, entry)

    def test_the_reason_names_the_place_and_not_the_value(self):
        reason = self.refused("agy", {"command": "x", "env": {"DEMO_TOKEN": SECRET}})
        self.assertIn("env 'DEMO_TOKEN'", reason)
        self.assertIn("environment variable", reason)

    def test_a_secret_argument_is_named_by_its_place(self):
        reason = self.refused("codex", {"command": "x", "args": ["--token", SECRET]})
        self.assertIn("its args looks like it holds a secret", reason)

    def test_a_command_line_with_a_secret_is_never_planned(self):
        """The adapter refuses it already; this is the check of the engine behind it."""
        self.source(servers={"new": NEW})
        ref = ItemRef("claude", Kind.MCP, "new")
        step = RunCli(["claude", "--token", SECRET], ["claude"], "add new", claims=(ref,))
        with mock.patch.object(plan, "_plan_kind", return_value=[step]):
            self.assertEqual(self.actions("claude", "new"), ["remove-shared", "skip"])
            self.assertIn("secret", self.reasons("claude", "new", "install"))

    def test_a_name_that_is_a_secret(self):
        reason = self.refused("agy", {"command": "x"}, name=SECRET)
        self.assertIn("its name looks like a secret", reason)

    def test_a_server_with_such_a_name_is_not_deleted_either(self):
        """The journal of the run would hold the name."""

        def check(tool):
            self.source(text=None)
            self.set_commands(tool, {SECRET: "x"})
            before = self.everything()
            code, out, err = self.resolve(tool)
            self.assertEqual((code, self.everything()), (0, before))
            self.assertIn("delete-local is not possible: its name looks like a secret", out)
            self.assertIn("delete the server by hand", out)
            self.assertNotIn(SECRET, out + err)

        self.in_each_tool(check)

    def test_promote_is_refused_too(self):
        self.source(servers={"change": OLD})
        self.sync()
        self.write_servers("agy", {"change": {"command": "x", "env": {"DEMO_TOKEN": SECRET}}})
        self.assertEqual(self.actions("agy", "change"), ["apply-shared", "remove-shared", "skip"])
        self.assertIn("DEMO_TOKEN", self.reasons("agy", "change", "promote"))

    def test_a_reference_is_no_secret(self):
        url, headers = "https://example.test/mcp", {"Authorization": "Bearer ${DEMO_TOKEN}"}
        entry = {"type": "remote", "url": url}
        entry["headers"] = {"Authorization": "Bearer {env:DEMO_TOKEN}"}
        self.source()
        self.write_servers("opencode", {"mine": entry})
        self.settle("opencode", "mine", "import")
        self.assertEqual(self.shared()["mine"], {"url": url, "headers": headers})

    def test_a_field_that_the_reader_leaves_out_is_not_lost_without_a_word(self):
        """Antigravity expands no variable, so its headers are never read, not even these."""
        headers = {"Authorization": "Bearer ${DEMO_TOKEN}"}
        entry = {"serverUrl": "https://example.test/mcp", "headers": headers}
        self.assertIn("headers", self.refused("agy", entry))


class RefusalTests(ActionCase):
    def test_a_server_that_is_turned_off_is_not_shared(self):
        self.source(servers={"change": OLD})
        self.sync()
        off = {"command": "old", "disabled": True}
        self.write_servers("agy", {"change": off, "mine": off})
        self.assertIn("turned off", self.reasons("agy", "mine", "import"))
        self.assertIn("turned off", self.reasons("agy", "change", "promote"))

    def test_import_does_not_replace_a_shared_server(self):
        """The shared config has the name for other tools only."""
        self.source(servers={"mine": OLD})
        self.sync()
        self.source(servers={"mine": {**NEW, "tools": ["claude"]}})
        self.set_commands("agy", {"mine": "by-hand"})
        self.assertEqual(self.actions("agy", "mine"), ["apply-shared", "skip"])
        self.assertIn("already has a server", self.reasons("agy", "mine", "import"))

    def test_remove_shared_needs_every_tool_to_be_readable(self):
        self.source(servers={"change": OLD})
        self.sync()
        self.edit_tool("codex")
        self.break_mcp("agy")
        self.assertEqual(self.actions("codex", "change"), ["apply-shared", "promote", "skip"])
        self.assertIn(
            "mcp of Antigravity cannot be read", self.reasons("codex", "change", "remove-shared")
        )

    def test_remove_shared_when_a_stored_item_cannot_be_inspected(self):
        self.source(servers={"change": OLD})
        self.sync()
        self.edit_tool("codex")
        agy = type(adapters.get_adapter("agy"))
        for method in ("raw_member", "raw_keys"):
            with self.subTest(method=method):
                # only the inventory asks by hand; the plan and the rows of codex do not
                with mock.patch.object(agy, method, lambda *_a: UNKNOWN):
                    reason = self.reasons("codex", "change", "remove-shared")
                self.assertIn("cannot be told whether Antigravity has this server", reason)

    def test_an_entry_that_is_no_server(self):
        self.source()
        self.write_servers("agy", {"mine": {"note": "no command"}})
        self.assertEqual(self.actions("agy", "mine"), ["delete-local", "skip"])
        self.assertIn("cannot be read as an MCP server", self.reasons("agy", "mine", "import"))

    def test_a_value_that_the_shared_config_cannot_hold_exactly(self):
        """The reader makes text of a number and skips a timeout that is no number."""
        for tool, entry in (
            ("agy", {"command": "x", "args": [1]}),
            ("codex", {"command": "x", "startup_timeout_sec": "soon"}),
            ("codex", {"command": "x", "startup_timeout_sec": 7.5}),
        ):
            with self.subTest(tool=tool, entry=entry):
                self.setUp()
                self.source()
                self.write_servers(tool, {"mine": entry})
                self.assertEqual(self.actions(tool, "mine"), ["delete-local", "skip"])
                self.assertIn("exactly", self.reasons(tool, "mine", "import"))

    def test_changes_that_meet_in_one_place(self):
        self.source(servers={"new": NEW})
        meet = PlaceError("two changes meet", ())
        refusing = mock.Mock(wraps=preflight)  # for the decision only, not for the plan of `sync`
        refusing.finalize.side_effect = meet
        with mock.patch.object(_decide, "preflight", refusing):
            self.assertIn("two changes meet", self.reasons("codex", "new", "install"))
        with mock.patch.object(command, "apply_plan", side_effect=meet):
            code, _out, err = self.resolve("codex", "--item", "new", answers=["1", "y"])
        self.assertEqual(code, 3)
        self.assertIn("two changes meet", err)

    def test_remove_shared_with_a_name_in_another_case(self):
        self.source(servers={"change": OLD})
        self.sync()
        self.edit_tool("codex")
        self.set_commands("agy", {"change": "old", "Change": "mine"})
        self.assertNotIn("remove-shared", self.actions("codex", "change"))
        self.assertIn(
            "differs only in upper or lower case", self.reasons("codex", "change", "remove-shared")
        )

    def test_remove_shared_when_a_tool_cannot_tell_its_servers_apart(self):
        self.source(servers={"change": OLD})
        self.sync()
        self.edit_tool("codex")
        agy = type(adapters.get_adapter("agy"))
        with mock.patch.object(agy, "raw_keys", lambda *_a: frozenset()):
            self.assertIn(
                "cannot be told whether Antigravity has this server",
                self.reasons("codex", "change", "remove-shared"),
            )

    def test_a_skill_that_a_person_made_is_not_replaced(self):
        self.source(text=None, skills=("demo",))
        self.skill(self.paths("codex").skills_dir / "demo")
        data = self.preview("codex")
        self.assertEqual({row["kind"] for row in data["choices"]}, {"skills"})
        for row in data["choices"]:
            self.assertEqual(row["actions"], ["skip"])
            self.preview("codex", "--item", row["id"], expect=3)
        self.assertIn("was not made by all-agents", self.reasons("codex", "demo", None))

    def test_a_missing_program_blocks_only_what_needs_it(self):
        self.source(servers={"new": NEW})
        self.env.environ["ALL_AGENTS_CLAUDE_BIN"] = str(self.root / "gone")
        self.env.environ["PATH"] = ""
        self.assertEqual(self.actions("claude", "new"), ["remove-shared", "skip"])
        self.assertIn("CLI was not found", self.reasons("claude", "new", "install"))
        self.settle("claude", "new", "remove-shared")
        self.assertEqual((self.shared(), self.cli.calls), ({}, []))

    def test_an_action_the_tool_cannot_hold(self):
        """What would never be equal afterwards is not offered."""
        self.source(servers={"change": OLD})
        self.sync()
        self.edit_tool("agy")
        with mock.patch.object(_decide.World, "_agrees", lambda *_a: False):
            self.assertEqual(
                self.actions("agy", "change"), ["apply-shared", "remove-shared", "skip"]
            )
            self.assertIn("exactly", self.reasons("agy", "change", "promote"))


class SelectionTests(ActionCase):
    def several(self) -> None:
        self.source(servers={"a": OLD, "b": OLD, "c": OLD})
        self.sync()
        self.set_commands("codex", {name: "hand" for name in "abc"})

    def test_one_action_for_several_servers_is_one_operation(self):
        self.several()
        before, count = (self.files(), self.ledger()), len(self.operations())
        code, out, _err = self.resolve("codex", answers=["1,3", "2", "y"])
        self.assertEqual(code, 0)
        self.assertEqual(self.commands("codex"), {"a": "old", "b": "hand", "c": "old"})
        self.assertEqual(len(self.operations()), count + 1)
        self.assertNotIn("MCP server b: apply-shared", out)
        self.undo()
        self.assertEqual((self.files(), self.ledger()), before)

    def test_a_different_action_for_each(self):
        self.several()
        code, _out, err = self.resolve("codex", answers=["all", "1", "1", "2", "3", "y"])
        self.assertEqual(code, 0, err)
        self.assertEqual(self.commands("codex"), {"a": "old", "b": "hand"})
        self.assertEqual(self.shared(), {"a": OLD, "b": {"command": "hand"}})

    def test_one_action_that_means_two_things_is_asked_one_by_one(self):
        """`apply-shared` writes one of these and removes the other."""
        self.several()
        self.source(servers={"a": OLD, "b": OLD})
        code, out, err = self.resolve("codex", answers=["1,3", "1", "1", "y"])
        self.assertEqual(code, 0, err)
        self.assertNotIn("One action for all", out)
        self.assertEqual(self.commands("codex"), {"a": "old", "b": "hand"})

    def test_skipped_servers_stay_as_they_are(self):
        self.several()
        code, _out, _err = self.resolve("codex", answers=["2-3", "1", "4", "1", "y"])
        self.assertEqual(code, 0)
        self.assertEqual(self.commands("codex"), {"a": "hand", "b": "hand", "c": "old"})

    def test_nothing_chosen_writes_nothing(self):
        self.several()
        before = self.everything()
        for answers in (
            [
                "",
            ],
            ["9"],
            ["1", "4"],
            ["1", "x"],
            ["1", "1", "n"],
            ["1", "1", ""],
        ):
            with self.subTest(answers=answers):
                code, _out, err = self.resolve("codex", answers=answers)
                self.assertEqual((code, err, self.everything()), (0, "", before))

    def test_leaving_at_any_question_writes_nothing(self):
        self.several()
        before = self.everything()
        for stop in (EOFError, KeyboardInterrupt):
            for answers in ([stop], ["1", stop], ["all", stop], ["1", "1", stop]):
                with self.subTest(stop=stop.__name__, answers=len(answers)):
                    code, out, err = self.resolve("codex", answers=answers)
                    self.assertEqual((code, err, self.everything()), (0, "", before))
                    self.assertIn("Cancelled. Nothing was written.", out)

    def test_an_item_by_name_or_id(self):
        self.several()
        for selector in ("b", self.id("codex", "b")):
            data = self.preview("codex", "--item", selector)
            self.assertEqual([row["name"] for row in data["choices"]], ["b"])

    def test_a_name_that_two_kinds_have(self):
        self.source(servers={"demo": OLD}, skills=("demo",))
        data = self.preview("codex", "--item", "demo", expect=2)
        self.assertEqual(data["state"], "error")
        self.assertIn("more than one item", data["blockers"][0]["reason"])
        self.assertIn(self.id("codex", "demo"), data["blockers"][0]["reason"])

    def test_a_batch_that_does_not_fit_is_chosen_again(self):
        self.several()
        real, calls = _decide.World.batch, []

        def batch(world, decisions, **options):
            done = real(world, decisions, **options)
            if len(decisions) > 1 and not calls:
                calls.append(1)
                return _decide.Batch(decisions, {None: ("they meet in one place",)})
            return done

        with mock.patch.object(_decide.World, "batch", batch):
            code, out, _err = self.resolve("codex", answers=["1-2", "2", "1", "4", "1", "y"])
        self.assertEqual(code, 0)
        self.assertIn("all of them: they meet in one place", out)
        self.assertEqual(self.commands("codex"), {"a": "hand", "b": "old", "c": "hand"})


class InspectionTests(ActionCase):
    """`--preview` and runs without a terminal."""

    def different(self) -> None:
        self.source(servers={"change": OLD})
        self.sync()
        self.edit_tool("codex")

    def test_json(self):
        self.different()
        before = self.everything()
        data = self.preview("codex")
        self.assertEqual(self.everything(), before)
        self.assertEqual(
            (data["state"], data["changes"], data["blockers"]), ("selection_required", [], [])
        )
        self.assertNotIn("operation_id", data)
        row = data["choices"][0]
        self.assertEqual((row["id"], row["state"]), (self.id("codex", "change"), "different"))
        self.assertTrue(row["details"]["diff"])

    def test_text_names_the_command_by_ids(self):
        self.different()
        before = self.everything()
        for flags in ((), ("--preview",)):
            with self.subTest(flags=flags):
                code, out, err = self.run_command("resolve", "--tool", "codex", *flags)
                self.assertEqual((code, err, self.everything()), (0, "", before))
                line = next(x for x in out.splitlines() if x.startswith("  all-agents"))
                self.assertTrue(line.endswith(" resolve --tool codex"), line)
                self.assertIn("Nothing was written.", out)
        _code, out, _err = self.run_command("resolve", "--tool", "codex", "--item", "change")
        self.assertIn(f"--item {self.id('codex', 'change')}\n", out)
        self.assertNotIn("--item change", out)

    def test_preview_in_a_terminal_asks_nothing(self):
        self.different()
        code, out, err = self.resolve("codex", "--preview")
        self.assertEqual((code, err), (0, ""))
        self.assertIn("you can choose:", out)

    def test_no_difference(self):
        self.source(servers={"change": OLD})
        self.sync()
        data = self.preview("codex")
        self.assertEqual((data["state"], data["choices"]), ("noop", []))
        code, out, _err = self.resolve("codex")
        self.assertEqual(code, 0)
        self.assertIn("There is nothing to choose.", out)
        named = self.preview("codex", "--item", "change")
        self.assertEqual(named["choices"][0]["actions"], ["disable", "skip"])

    def test_nothing_that_can_be_chosen_without_an_item(self):
        self.source(text=None, skills=("demo",))
        self.skill(self.paths("codex").skills_dir / "demo")
        self.assertEqual(self.preview("codex")["state"], "blocked")
        code, out, _err = self.resolve("codex")
        self.assertEqual(code, 0)
        self.assertIn("Nothing was written.", out)

    def test_a_long_run_reads_every_tool_once(self):
        self.different()
        with mock.patch.object(command, "read_all", wraps=command.read_all) as reader:
            self.preview("codex")
        self.assertEqual(reader.call_count, 1)


class ExitCodeTests(ActionCase):
    """The codes of 0026, in text and in JSON where both exist."""

    def ends(self, tool: str, *flags: str, code: int, state: str, says: str) -> dict:
        before = self.everything()
        data = self.preview(tool, *flags, expect=code)
        self.assertEqual(data["state"], state)
        self.assertEqual(data["changes"], [])
        got, out, err = self.run_command("resolve", "--tool", tool, *flags)
        self.assertEqual(got, code)
        terminal, t_out, t_err = self.resolve(tool, *flags)
        self.assertEqual(terminal, code)
        reasons = " ".join(blocker["reason"] for blocker in data["blockers"])
        for text in (reasons, out + err, t_out + t_err):
            self.assertIn(says, text)
        self.assertEqual(self.everything(), before)
        return data

    def conflict(self) -> None:
        self.source(servers={"change": OLD})
        self.sync()
        self.edit_tool("codex")

    def test_1_not_initialised_or_not_readable(self):
        self.ends("codex", code=1, state="error", says="all-agents init")
        self.source()
        (self.env.config_dir / MCP_NAME).write_text("{broken", "utf-8")
        self.ends("codex", code=1, state="error", says=MCP_NAME)

    def test_1_state_that_cannot_be_read(self):
        self.conflict()
        journal.ledger_path(self.state).write_text("{broken", "utf-8")
        self.ends("codex", code=1, state="error", says="ledger")

    def test_2_unknown_tool_or_item(self):
        self.source()
        self.ends("demo", code=2, state="error", says="unknown tool 'demo'")
        self.ends("codex", "--item", "demo", code=2, state="error", says="unknown item 'demo'")

    def test_2_an_unknown_item_of_a_kind_that_cannot_be_read(self):
        self.source()
        self.break_mcp("codex")
        self.ends(
            "codex", "--item", "demo", code=2, state="error", says="mcp of this tool cannot be read"
        )

    def test_2_json_without_preview(self):
        with self.assertRaises(SystemExit) as raised, mock.patch("sys.stderr"):
            self.run_command("resolve", "--tool", "codex", "--json")
        self.assertEqual(raised.exception.code, 2)

    def test_3_a_named_item_that_cannot_be_settled(self):
        self.source(servers={"change": OLD}, skills=("demo",))
        self.skill(self.paths("codex").skills_dir / "demo")
        self.ends(
            "codex", "--item", "demo", code=3, state="blocked", says="was not made by all-agents"
        )
        self.break_mcp("codex")
        self.ends("codex", "--item", "change", code=3, state="blocked", says="cannot be read")

    def test_3_one_of_two_named_items(self):
        self.source(servers={"change": OLD}, skills=("demo",))
        self.skill(self.paths("codex").skills_dir / "demo")
        self.ends(
            "codex", "--item", "demo", "--item", "change", code=3, state="blocked",
            says="was not made by all-agents",
        )

    def test_3_or_0_a_tool_that_is_not_active(self):
        self.source(servers={"change": OLD}, off=("codex",))
        data = self.preview("codex")
        self.assertEqual((data["state"], data["blockers"]), ("noop", []))
        code, out, err = self.run_command("resolve", "--tool", "codex")
        self.assertEqual((code, err), (0, ""))
        self.assertIn("turned off in the shared config", out)
        self.ends(
            "codex", "--item", "change", code=3, state="blocked", says="turned off in the shared"
        )

    def test_4_something_changed_after_the_preview(self):
        """Each of these is noticed before anything is written."""

        def tool():
            self.edit_tool("codex", command="later")

        def source():
            self.source(servers={"change": NEW})

        def settings():
            self.source(servers={"change": OLD}, off=("agy",))

        for meddle in (tool, source, settings):
            for action in ("1", "2", "3"):
                with self.subTest(meddle=meddle.__name__, action=action):
                    self.setUp()
                    self.conflict()

                    def late(meddle=meddle) -> str:
                        meddle()
                        self.before = self.files(), self.ledger()
                        return "y"

                    code, out, err = self.resolve("codex", answers=[action, late])
                    self.assertEqual(code, 4, out + err)
                    self.assertTrue(err)
                    self.assertEqual((self.files(), self.ledger()), self.before)

    def test_4_the_tool_changes_while_the_person_chooses(self):
        self.conflict()

        def late() -> str:
            self.edit_tool("codex", command="later")
            return "1"

        code, _out, err = self.resolve("codex", answers=[late])
        self.assertEqual(code, 4)
        self.assertIn("Run the command again", err)

    def test_4_the_result_is_not_what_was_shown(self):
        """The check after the last step puts everything back."""
        self.conflict()
        before = self.files(), self.ledger()
        load = _decide.load_source
        looks = []  # the first one is under the lock before anything is written

        def broken(*args):
            looks.append(1)
            if len(looks) == first:
                raise SourceError("demo")
            return load(*args)

        def other(*args):
            looks.append(1)
            if len(looks) != first:
                return load(*args)
            now = load(*args)  # the chosen server is right, and another one is there as well
            extra = replace(now.servers["change"].server, name="extra")
            return replace(now, servers={**now.servers, "extra": ServerEntry(extra)})

        def observer(env, make=command.cli_observer):
            return replace(make(env), view=lambda *_a: OwnedView("demo", b"1", b"2"))

        operations = len(self.operations())
        for name, first, wrong in (
            ("not readable at once", 1, mock.patch.object(_decide, "load_source", broken)),
            ("another one at once", 1, mock.patch.object(_decide, "load_source", other)),
            ("not readable", 2, mock.patch.object(_decide, "load_source", broken)),
            ("another one", 2, mock.patch.object(_decide, "load_source", other)),
            ("the item", 0, mock.patch.object(command, "cli_observer", observer)),
        ):
            with self.subTest(name), wrong:
                looks.clear()
                code, _out, err = self.resolve("codex", answers=["2", "y"])
                self.assertEqual(code, 4, err)
                self.assertEqual((self.files(), self.ledger()), before)
                if first == 1:
                    self.assertIn("the shared config changed", err)
                    self.assertEqual(len(self.operations()), operations)

    def test_1_and_5_a_step_that_fails(self):
        """The CLI of a tool runs before the shared config is written. It is put back, or the run
        stays open with the command that finishes it."""
        self.source(servers={"change": OLD, "keep": KEEP})
        self.sync()
        self.edit_tool("claude")
        files, ledger = self.files(), self.ledger()
        calls = []

        def broken(argv) -> bool:
            calls.append(argv)
            return False

        self.cli.fail_if = broken
        write = "one_setup_all_agents.engine.apply.atomic_write"
        for inverse_fails, expected in ((False, 1), (True, 5)):
            with self.subTest(inverse_fails=inverse_fails):
                calls.clear()
                self.cli.fail_if = lambda argv, bad=inverse_fails: (
                    broken(argv) or (bad and len(calls) > 1)
                )
                with mock.patch(write, side_effect=OSError("disk full")):
                    code, out, err = self.resolve("claude", answers=["3", "y"])
                self.assertEqual(code, expected, out + err)
                self.assertGreater(len(calls), 1, "nothing was put back")
                if expected == 1:
                    self.assertEqual(readable(self.files()), readable(files))
                    self.assertEqual(self.ledger(), ledger)
                else:
                    self.assertIn("undo --recover", err)
        self.cli.fail_if = None
        op_id = journal.find_unfinished(self.state)[-1]
        data = self.ends("claude", code=5, state="needs_inspection", says="undo --recover")
        self.assertEqual(data["operation_id"], op_id)
        (self.env.config_dir / MCP_NAME).write_text("{broken", "utf-8")
        self.ends("claude", code=5, state="needs_inspection", says="undo --recover")  # goes first
        self.ends("demo", code=2, state="error", says="unknown tool")  # arguments go first
        self.source(servers={"change": OLD, "keep": KEEP})

    def test_ctrl_c_while_writing(self):
        self.conflict()
        with mock.patch.object(command, "apply_plan", side_effect=KeyboardInterrupt):
            code, out, err = self.resolve("codex", answers=["1", "y"])
        self.assertEqual(code, 1)
        self.assertNotIn("Nothing was written", out)
        self.assertIn("all-agents status", err)

    def test_ctrl_c_that_leaves_an_unfinished_run(self):
        self.conflict()
        found = mock.patch.object(command.journal, "find_unfinished", side_effect=[[], ["demo-op"]])
        with found, mock.patch.object(command, "apply_plan", side_effect=KeyboardInterrupt):
            code, _out, err = self.resolve("codex", answers=["1", "y"])
        self.assertEqual(code, 5)
        self.assertIn("undo --recover demo-op", err)

    def test_ctrl_c_while_looking(self):
        self.conflict()
        with mock.patch.object(command, "read_all", side_effect=KeyboardInterrupt):
            data = self.preview("codex", expect=1)
        self.assertEqual(data["state"], "error")


if __name__ == "__main__":
    unittest.main()
