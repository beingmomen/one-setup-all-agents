"""What stops `resolve` (docs/decisions/0026): versions that cannot be taken, and changes that come
between the question and the answer."""

import json
import unittest
from unittest import mock

import _bootstrap  # noqa: F401  (adds src/ to sys.path)
from one_setup_all_agents import adapters
from one_setup_all_agents.adapters.base import ConfigUnreadable
from one_setup_all_agents.commands import resolve as command
from one_setup_all_agents.config_source import MCP_NAME
from one_setup_all_agents.engine import journal
from one_setup_all_agents.model import UNKNOWN, McpServer, Scope
from resolve_support import KEEP, NEW, OLD, SECRET, ActionCase
from status_support import TOOLS
from test_resolve_shown import LIMITED, URL, http, stdio

HAND = "by-hand"


def others(tool: str) -> list[str]:
    return [t for t in TOOLS if t != tool]


class LateChangeTests(ActionCase):
    """Something changes while the question `Do this?` is on the screen."""

    def ends_stale(self, tool: str, answers: list[str], meddle, name: str = "change") -> str:
        """`meddle` runs before the last answer. The run must write nothing after it."""

        def late() -> str:
            meddle()
            self.before = self.files(), self.ledger(), len(self.operations())
            return "y"

        code, out, err = self.resolve(
            tool, "--item", self.id(tool, name), answers=[*answers, late]
        )
        self.assertEqual(code, 4, out + err)
        self.assertNotIn("Traceback", err)
        self.assertEqual((self.files(), self.ledger(), len(self.operations())), self.before)
        return err

    def number(self, tool: str, action: str, name: str = "change") -> str:
        return str(self.actions(tool, name).index(action) + 1)

    def conflict(self, tool: str) -> None:
        self.setUp()
        self.source(servers={"keep": KEEP, "change": OLD})
        self.sync()
        self.edit_tool(tool)

    def add_other_case(self, tool: str) -> None:
        """A server whose name differs only in upper case, and nothing else changes."""
        path = self.paths(tool).mcp
        text = path.read_text("utf-8")
        if tool == "codex":
            text += '\n[mcp_servers.Change]\ncommand = "x"\n'
        else:
            entry = json.dumps(stdio(tool, "x"))
            text = text.replace('"change":', f'"Change": {entry}, "change":')
        path.write_text(text, "utf-8")
        self.assertIn("Change", self.commands(tool))

    def test_a_field_that_no_tool_gets(self):
        """It changes no plan, and what was shown is not true any more all the same."""
        for tool in TOOLS:
            for action in ("apply-shared", "promote", "remove-shared", "install"):
                with self.subTest(tool=tool, action=action):
                    self.conflict(tool)
                    name = "new" if action == "install" else "change"
                    servers = {"keep": KEEP, "change": OLD, "new": NEW}
                    self.source(servers=servers)
                    number = self.number(tool, action, name)
                    later = {**servers, name: {**servers[name], "description": "Demo"}}
                    err = self.ends_stale(
                        tool, [number], lambda s=later: self.source(servers=s), name
                    )
                    self.assertIn("the shared config changed", err)
                    self.assertIn("nothing was written", err)

    def test_a_server_that_goes_away_needs_every_tool_to_be_clear(self):
        for tool in TOOLS:
            for where in TOOLS:
                for meddle in (self.break_mcp, self.add_other_case):
                    with self.subTest(tool=tool, where=where, meddle=meddle.__name__):
                        self.conflict(tool)
                        number = self.number(tool, "remove-shared")
                        self.ends_stale(tool, [number], lambda w=where, m=meddle: m(w))

    def test_a_server_that_goes_away_and_another_kind_that_cannot_be_read(self):
        def check(tool):
            self.conflict(tool)
            number = self.number(tool, "remove-shared")
            skills = self.paths("agy").mcp.with_name("skills.json")
            err = self.ends_stale(tool, [number], lambda: skills.write_text("{broken", "utf-8"))
            self.assertIn("the skills of Antigravity cannot be read", err)

        self.in_each_tool(check)

    def test_a_result_for_another_file(self):
        for tool in ("agy", "codex", "opencode"):  # the CLI of the other one writes no plan
            with self.subTest(tool=tool):
                self.conflict(tool)
                adapter = adapters.get_adapter(tool)
                wanted = {"change": McpServer(name="change", command="new")}
                owned = frozenset({"change"})
                ops = adapter.plan_mcp(self.env, Scope.GLOBAL, wanted, owned)
                self.assertIn(
                    b"new", adapter.planned_member(self.env, Scope.GLOBAL, "change", ops)
                )
                self.edit_tool(tool, command="later")
                planned = adapter.planned_member(self.env, Scope.GLOBAL, "change", ops)
                self.assertIs(planned, UNKNOWN)

    def versions(self, tool: str, origin: str) -> list[str]:
        """Two tools with a version of their own; the answers that take the one of `origin`."""
        self.setUp()
        self.source(servers={"change": OLD}, off=[t for t in TOOLS if t not in (tool, origin)])
        self.sync()
        self.edit_tool(tool, command="mine")
        self.edit_tool(origin, command="theirs")
        return [self.number(tool, "promote"), "2"]

    def test_the_tool_whose_version_was_chosen(self):
        for origin in TOOLS:
            tool = others(origin)[0]
            entry = stdio(origin, "theirs")

            def ignored(where=origin, held=entry):  # the neutral reading stays the same
                self.write_servers(where, {"change": {**held, "extra_setting": 1}})

            def gone(where=origin):
                self.write_servers(where, {})

            def broken(where=origin):
                self.break_mcp(where)

            for meddle in (ignored, gone, broken):
                with self.subTest(origin=origin, meddle=meddle.__name__):
                    answers = self.versions(tool, origin)
                    err = self.ends_stale(tool, answers, meddle)
                    self.assertIn("Run the command again", err.replace("run", "Run"))

    def test_the_version_of_the_other_tool_is_taken_when_nothing_happens(self):
        for origin in TOOLS:
            with self.subTest(origin=origin):
                tool = others(origin)[0]
                self.versions(tool, origin)
                self.settle(tool, "change", "promote", "2")
                self.assertEqual(self.commands(tool)["change"], "theirs")

    def test_the_record_of_an_item_that_no_step_touches(self):
        """An adopted and a given-up item have no step, and their record is written all the same."""

        def forget(tool):
            journal.set_owned(self.state, tool, "mcp", set())

        def other_version(tool):
            path = journal.ledger_path(self.state)
            ledger = json.loads(path.read_text("utf-8"))
            ledger["baseline"][tool]["mcp"]["change"]["view"] = "0" * 64
            path.write_text(json.dumps(ledger), "utf-8")

        def check(tool):
            for meddle in (forget, other_version):
                self.conflict(tool)
                self.ends_stale(tool, [self.number(tool, "promote")], lambda m=meddle: m(tool))
                self.conflict(tool)
                self.set_commands(tool, {"keep": "keep"})
                number = self.number(tool, "remove-shared")
                self.ends_stale(tool, [number], lambda m=meddle: m(tool))

        self.in_each_tool(check)

    def test_the_shared_config_while_the_person_chooses(self):
        """It was an endless question: every choice was refused, and asked again."""

        def check(tool):
            for action in ("promote", "remove-shared"):
                self.conflict(tool)
                number = self.number(tool, action)

                def late(number=number) -> str:
                    self.source(servers={"keep": KEEP, "change": OLD, "more": NEW})
                    return number

                code, out, err = self.resolve(
                    tool, "--item", self.id(tool, "change"), answers=[late]
                )
                self.assertEqual(code, 4, out + err)
                self.assertIn(f"{MCP_NAME} changed just now", err)

        self.in_each_tool(check)


class OriginTests(ActionCase):
    """The version of another tool must pass all that a `promote` from that tool must pass."""

    def both(self, tool: str, origin: str, theirs: dict, shared: dict = OLD) -> tuple[str, str]:
        """What the screen says about the version of `origin`, and why that tool refuses it."""
        self.setUp()
        self.source(servers={"mine": shared})
        self.write_servers(tool, {"mine": http(tool, f"{URL}/mine")})
        self.write_servers(origin, {"mine": theirs})
        number = str(self.actions(tool, "mine").index("promote") + 1)
        _code, out, _err = self.resolve(tool, "--item", self.id(tool, "mine"), answers=[number, ""])
        return out, self.reasons(origin, "mine", "promote")

    def test_every_refusal_counts(self):
        for origin in TOOLS:
            tool = others(origin)[0]
            fields = [LIMITED[origin], stdio(origin, "x", "${DEMO}")]
            if origin == "codex":
                fields.append({"command": "x", "startup_timeout_sec": 1.5})
            for theirs in fields:
                with self.subTest(origin=origin, theirs=theirs):
                    out, reason = self.both(tool, origin, theirs)
                    self.assertTrue(reason)
                    self.assertIn("These cannot be used:", out)
                    self.assertIn(reason, out)

    def test_a_shared_field_that_the_origin_cannot_hold(self):
        """It was left out of the new version without a word."""
        header = {"url": URL, "headers": {"Authorization": "Basic ${DEMO}"}}
        cases = {
            "agy": header,
            "codex": header,
            "claude": {**OLD, "env": {"NOTE": "${"}},
        }  # OpenCode holds every server that the shared config can have
        for origin, shared in cases.items():
            with self.subTest(origin=origin):
                theirs = stdio(origin, "x") if "command" in shared else http(origin, f"{URL}/new")
                out, _reason = self.both(others(origin)[-1], origin, theirs, shared)
                self.assertIn("These cannot be used:", out)
                self.assertIn("this tool cannot hold the whole server", out)
                self.assertNotIn("promote", self.actions(origin, "mine"))

    def test_a_version_that_the_tool_has_already_as_far_as_it_can(self):
        """Nothing is written there; all-agents only looks after it from now on."""
        more = {"claude": {"cwd": "/demo"}, "agy": {"env_vars": ["DEMO"]}}  # not stored there
        for tool, field in more.items():
            with self.subTest(tool=tool):
                self.setUp()
                self.source(text=None, servers={"mine": OLD})
                self.set_commands(tool, {"mine": "x"})
                self.write_servers("codex", {"mine": {**stdio("codex", "x"), **field}})
                before = self.raw(tool, "mine")
                number = self.actions(tool, "mine").index("promote") + 1
                code, out, err = self.resolve(tool, answers=[str(number), "2", "y"])
                if code != 0:
                    self.fail(out + err)
                self.assertEqual(self.raw(tool, "mine"), before)
                self.assertEqual(self.shared()["mine"], {"command": "x", **field})
                self.assertIn((tool, "mcp", "mine"), journal.owned_items(self.state))


class DefaultTests(ActionCase):
    def test_a_default_that_is_written_out_does_not_stop_promote(self):
        local = {"args": [], "env": {}, "env_vars": [], "cwd": ""}
        remote = {"headers": {}}

        def check(tool):
            for shared, entry in (
                ({**OLD, **local}, stdio(tool, HAND)),
                ({**OLD, **local}, http(tool, URL)),
                ({"url": f"{URL}/old", **remote}, http(tool, URL)),
                ({"url": f"{URL}/old", **remote}, stdio(tool, HAND)),
            ):
                with self.subTest(shared=shared, entry=entry):
                    self.source(servers={"mine": shared})
                    self.write_servers(tool, {"mine": entry})
                    self.act(tool, "mine", "promote")
                    self.settle(tool, "mine", "promote")
                    self.assertNotIn((tool, "mcp", "mine"), self.rows())
                    self.assertIn(self.shared()["mine"].get("url"), (None, URL))

        self.in_each_tool(check)


class BadValueTests(ActionCase):
    """One value that cannot be processed stops as little as possible, and never with a traceback."""

    def test_half_of_a_surrogate_pair(self):
        for tool in ("agy", "claude", "opencode"):  # no TOML file can hold one
            with self.subTest(tool=tool):
                self.setUp()
                self.source(servers={"keep": KEEP})
                self.sync()
                self.write_servers(
                    tool, {"keep": stdio(tool, HAND), "mine": stdio(tool, "x", "\ud800")}
                )
                self.assertNotIn("import", self.actions(tool, "mine"))
                self.assertIn("no text file can hold", self.reasons(tool, "mine", "import"))
                self.act(tool, "keep", "promote")
                self.settle(tool, "keep", "apply-shared")
                self.assertEqual(self.commands(tool)["keep"], "keep")
                if tool == "claude":  # its CLI would have to bring the server back
                    reason = self.reasons(tool, "mine", "delete-local")
                    self.assertIn("does not store args as it is", reason)
                else:
                    self.act(tool, "mine", "delete-local")

    def test_a_value_of_another_type(self):
        fields = {
            "agy": ("command", "args", "env", "cwd", "serverUrl", "headers", "disabled"),
            "claude": ("type", "command", "args", "env", "url", "headers", "oauth"),
            "codex": ("command", "args", "env", "env_vars", "cwd", "url", "enabled",
                      "http_headers"),
            "opencode": ("type", "command", "environment", "cwd", "url", "headers", "enabled"),
        }

        def check(tool):
            self.source(servers={"mine": OLD, "keep": KEEP})
            for field in fields[tool]:
                for value in (["stdio"], {"a": ["b"]}, 5, True):
                    with self.subTest(field=field, value=value):
                        self.write_servers(tool, {"mine": {**stdio(tool, "x"), field: value}})
                        self.preview(tool)
                        self.preview(others(tool)[0])
                        code, _out, err = self.run_command("status", "--json")
                        self.assertEqual((code in (0, 2), err), (True, ""))

        self.in_each_tool(check)

    def test_a_field_without_a_name(self):
        """The CLI of Claude Code would drop it, so nothing may go through it."""
        for owned in (True, False):
            with self.subTest(owned=owned):
                self.setUp()
                self.source(servers={"mine": OLD})
                if owned:
                    self.sync()
                self.write_servers("claude", {"mine": {**stdio("claude", "x"), "": "x"}})
                self.assertNotIn("apply-shared", self.actions("claude", "mine"))
                reason = self.reasons("claude", "mine", "apply-shared")
                self.assertIn("does not store a field without a name as it is", reason)
        self.source()
        self.write_servers("claude", {"mine": {**stdio("claude", "x"), "": "x"}})
        reason = self.reasons("claude", "mine", "delete-local")
        self.assertIn("does not store a field without a name as it is", reason)
        self.write_servers("claude", {"mine": {**stdio("claude", "x"), "": SECRET}})
        self.assertIn("secret-looking", self.reasons("claude", "mine", "delete-local"))

    def one_document(self, code: int, state: str) -> dict:
        before = self.everything()
        got, out, err = self.run_command("resolve", "--tool", "codex", "--preview", "--json")
        self.assertEqual((got, err, self.everything()), (code, "", before))
        data = json.loads(out)
        self.assertEqual((data["schema"], data["state"]), (1, state))
        got, out, err = self.run_command("resolve", "--tool", "codex")
        self.assertEqual((got, out), (code, ""))
        self.assertNotIn("Traceback", err)
        return data

    def test_no_exception_leaves_the_command(self):
        self.source(servers={"change": OLD})
        for error in (
            ConfigUnreadable("codex: demo"),
            UnicodeEncodeError("utf-8", "\ud800", 0, 1, "demo"),
            RecursionError("demo"),
        ):
            for place in ("read_all", "observe", "build_plan"):
                with (
                    self.subTest(error=type(error).__name__, place=place),
                    mock.patch.object(command, place, side_effect=error),
                ):
                    data = self.one_document(1, "error")
                    self.assertEqual(len(data["blockers"]), 1)

    def test_a_file_that_is_nested_too_deep(self):
        deep = 100_000

        def check(tool):
            self.source(servers={"change": OLD})
            self.sync()
            text = '{"a":' * deep + "1" + "}" * deep
            if tool == "codex":
                text = f"a = {'[' * deep}{']' * deep}\n"
            self.paths(tool).mcp.write_text(text, "utf-8")
            code, out, err = self.run_command("resolve", "--tool", tool, "--preview", "--json")
            self.assertEqual((code, err), (0, ""))
            self.assertEqual(json.loads(out)["state"], "blocked")
            first = others(tool)[0]
            self.edit_tool(first)
            self.assertIn("cannot be read", self.reasons(first, "change", "remove-shared"))

        self.in_each_tool(check)


class StateTests(ActionCase):
    def test_a_choice_is_required_only_where_there_is_one(self):
        def check(tool):
            self.source(servers={"change": OLD})
            self.sync()
            self.assertEqual(self.preview(tool)["state"], "noop")
            self.edit_tool(tool)
            self.assertEqual(self.preview(tool)["state"], "selection_required")
            self.break_mcp(tool)
            data = self.preview(tool)
            self.assertEqual(data["state"], "blocked")
            self.assertEqual([row["actions"] for row in data["choices"]], [["skip"]])
            out = self.run_command("resolve", "--tool", tool)[1]
            self.assertNotIn("To choose, run this", out)

        self.in_each_tool(check)

    def test_a_tool_that_was_not_found(self):
        self.source(servers={"change": OLD})
        with mock.patch.object(command, "active_tools", return_value=["agy"]):
            data = self.preview("codex")
            code, out, err = self.run_command("resolve", "--tool", "codex")
        self.assertEqual((data["state"], data["blockers"], data["changes"]), ("noop", [], []))
        self.assertEqual((code, err), (0, ""))
        self.assertIn("Codex", out)


if __name__ == "__main__":
    unittest.main()
