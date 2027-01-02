"""What `resolve` says is all that happens: a person confirms what the screen says.

`ActionCase.act` compares the whole stored entry before and after with the preview, so each test
here only has to bring in what a tool file can hold and the shared config cannot.
"""

import json
import unittest
from unittest import mock

import _bootstrap  # noqa: F401  (adds src/ to sys.path)
from one_setup_all_agents import adapters
from one_setup_all_agents.model import UNKNOWN
from resolve_support import KEEP, NEW, OLD, SECRET, ActionCase
from status_support import TOOLS

URL = "https://example.test/mcp"
#: `OLD` as each tool stores it, with values that are not in the neutral reading.
HIDDEN = {
    "agy": {
        "command": "old",
        "env": {"DEMO_TOKEN": SECRET, "NOTE": "x"},
        "headers": {"X-Demo": "demo-hidden"},
        "extra": {"deep": ["demo-hidden too", 7]},
    },
    "claude": {"type": "stdio", "command": "old", "args": [], "env": {"NOTE": "${DEMO_NAME}"}},
    "codex": {
        "command": "old",
        "env": {"DEMO_TOKEN": SECRET, "NOTE": "x"},
        "http_headers": {"X-Demo": "demo-hidden"},
        "enabled_tools": ["demo-hidden too"],
    },
    "opencode": {
        "type": "local",
        "command": ["old"],
        "environment": {"DEMO_TOKEN": SECRET, "NOTE": "{env:DEMO_NAME}"},
        "extra": {"deep": ["demo-hidden too", 7]},
    },
}
#: A server with a setting that only this tool knows, and the name of the setting.
OWN_SETTING = {
    "agy": ({"command": "x", "extra": {"deep": 1}}, "extra.deep"),
    "claude": ({"type": "sse", "url": URL}, "type"),
    "codex": ({"command": "x", "startup_timeout_ms": 5000}, "startup_timeout_ms"),
    "opencode": ({"type": "local", "command": ["x"], "extra": {"deep": 1}}, "extra.deep"),
}
#: What limits a server although it is empty, and what does not limit it although it sounds so.
EMPTY_LIMITS = ("enabled_tools", "enabledTools", "allowedTools", "tools")
NO_LIMITS = {"autoApprove": ["demo"], "alwaysAllow": [], "trusted": True, "read_only": False}
#: A server with a setting that limits it.
LIMITED = {
    "agy": {"command": "x", "disabledTools": ["demo"]},
    "claude": {"type": "stdio", "command": "x", "args": [], "env": {}, "allowedTools": ["demo"]},
    "codex": {"command": "x", "enabled_tools": ["demo"]},
    "opencode": {"type": "local", "command": ["x"], "tools": {"demo": False}},
}


def stdio(tool: str, command: str, *args: str) -> dict:
    """A stored server with arguments, in the form of `tool`."""
    if tool == "opencode":
        return {"type": "local", "command": [command, *args]}
    entry = {"command": command, "args": list(args)}
    return {"type": "stdio", "env": {}, **entry} if tool == "claude" else entry


def http(tool: str, url: str) -> dict:
    kind = {"claude": {"type": "http"}, "opencode": {"type": "remote"}}.get(tool, {})
    return {**kind, "serverUrl" if tool == "agy" else "url": url}


class StoredValueTests(ActionCase):
    """A stored value that goes away is on the screen, and its text is masked."""

    def held(self, tool: str, name: str, **shared) -> None:
        self.source(servers={"keep": KEEP, **shared})
        self.sync()
        self.write_servers(tool, {"keep": stdio(tool, "keep"), name: HIDDEN[tool]})

    def shown_by(self, tool: str, name: str, action: str) -> None:
        shown = self.act(tool, name, action)
        self.assertIn('"NOTE": ', shown)
        if tool != "claude":
            self.assertRegex(shown, r'- +"DEMO_TOKEN": "\*\*\*')
        for text in (SECRET, "demo-hidden"):
            self.assertNotIn(text, shown)

    def test_when_the_hidden_part_is_the_only_difference(self):
        def check(tool):
            self.held(tool, "change", change=OLD)
            for action in ("apply-shared", "remove-shared"):
                self.shown_by(tool, "change", action)

        self.in_each_tool(check)

    def test_when_the_server_is_deleted(self):
        def check(tool):
            self.held(tool, "mine")
            self.shown_by(tool, "mine", "delete-local")

        self.in_each_tool(check)

    def test_when_another_command_comes(self):
        def check(tool):
            self.held(tool, "change", change=OLD)
            self.source(servers={"keep": KEEP, "change": {**NEW, "env": {"NOTE": "y"}}})
            self.shown_by(tool, "change", "apply-shared")

        self.in_each_tool(check)

    def test_a_timeout_that_stays_is_not_shown_as_removed(self):
        for tool, own in (
            ("codex", {"startup_timeout_sec": 45}),
            ("opencode", {"timeout": {"startup": 45000}}),
        ):
            with self.subTest(tool=tool):
                self.setUp()
                self.source(servers={"change": NEW})
                self.write_servers(tool, {"change": {**stdio(tool, "hand"), **own}})
                shown = self.act(tool, "change", "apply-shared")
                self.assertRegex(shown, r"(?m)^  \|   +\"(startup_timeout_sec\": 45|startup\": 45000)")

    def test_a_result_that_is_not_known_is_not_offered(self):
        def check(tool):
            self.source(servers={"change": OLD, "new": NEW})
            self.sync()
            self.source(servers={"change": OLD, "new": NEW, "newer": NEW})
            self.edit_tool(tool)
            kind = type(adapters.get_adapter(tool))
            with mock.patch.object(kind, "planned_member", lambda *_a: UNKNOWN):
                self.assertEqual(self.actions(tool, "change"), ["promote", "skip"])
                self.assertIn(
                    "cannot show exactly what would change",
                    self.reasons(tool, "change", "apply-shared"),
                )
                self.assertEqual(self.actions(tool, "newer"), ["remove-shared", "skip"])

        self.in_each_tool(check)


class NotTakenOverTests(ActionCase):
    def own(self, tool: str, entry: dict, **shared) -> None:
        self.source(servers=shared)
        self.write_servers(tool, {"mine": entry})

    def test_a_setting_that_only_the_tool_knows_is_named(self):
        def check(tool):
            entry, name = OWN_SETTING[tool]
            label = adapters.get_adapter(tool).label
            text = f"the shared config does not get these settings of {label}: {name}"
            other = {"url": f"{URL}/old"} if tool == "claude" else OLD
            for action, shared in (("import", {}), ("promote", {"mine": other})):
                self.own(tool, entry, **shared)
                self.assertEqual(self.choice(tool, "mine")["not_taken_over"], [name])
                _code, out, _err = self.run_command("resolve", "--tool", tool)
                self.assertIn(text, out)
                self.assertIn(text, self.act(tool, "mine", action).split("This is what")[1])

        self.in_each_tool(check)

    def test_nothing_is_named_when_nothing_stays_behind(self):
        def check(tool):
            self.source()
            self.set_commands(tool, {"mine": "x"})
            self.assertEqual(self.choice(tool, "mine")["not_taken_over"], [])
            self.assertNotIn("does not get these settings", self.settle(tool, "mine", "import"))

        self.in_each_tool(check)

    def test_a_setting_that_limits_the_server_stops_it(self):
        def check(tool):
            for action, shared in (("import", {}), ("promote", {"mine": OLD})):
                self.own(tool, LIMITED[tool], **shared)
                self.assertNotIn(action, self.actions(tool, "mine"))
                self.assertIn(
                    "may limit what the server can do", self.reasons(tool, "mine", action)
                )

        self.in_each_tool(check)

    def test_an_empty_limit_stops_it_too(self):
        def check(tool):
            for name in EMPTY_LIMITS:
                for empty in ([], {}, ""):
                    with self.subTest(name=name, empty=empty):
                        self.own(tool, {**stdio(tool, "x"), name: empty})
                        self.assertNotIn("import", self.actions(tool, "mine"))
                        self.assertIn(
                            f"{name} may limit what the server can do",
                            self.reasons(tool, "mine", "import"),
                        )
            other = next(t for t in TOOLS if t != tool)
            self.source(servers={"mine": OLD})
            self.set_commands(other, {"mine": "other"})
            label = adapters.get_adapter(tool).label
            shown = self.resolve(
                other, "--item", self.id(other, "mine"),
                answers=[str(self.actions(other, "mine").index("promote") + 1), ""],
            )[1]
            self.assertIn(f"  {label}: tools may limit what the server can do", shown)

        self.in_each_tool(check)

    def test_an_empty_field_of_the_shared_config_says_nothing(self):
        for tool, entry in (
            ("agy", {**stdio("agy", "x"), "env": {}, "headers": {}}),
            ("claude", {**http("claude", URL), "headers": {}}),
            ("codex", {**stdio("codex", "x"), "env": {}, "env_vars": []}),
            ("opencode", {**stdio("opencode", "x"), "environment": {}}),
        ):
            with self.subTest(tool=tool):
                self.setUp()
                self.own(tool, entry)
                self.assertEqual(self.choice(tool, "mine")["not_taken_over"], [])
                self.act(tool, "mine", "import")

    def test_an_empty_list_of_what_is_forbidden_limits_nothing(self):
        def check(tool):
            names = ("disabledTools", "disabled_tools", "deny", "excluded_commands")
            self.own(tool, {**stdio(tool, "x"), **dict.fromkeys(names, [])})
            self.assertEqual(self.choice(tool, "mine")["not_taken_over"], list(names))
            self.act(tool, "mine", "import")

        self.in_each_tool(check)

    def test_a_setting_that_only_sounds_like_a_limit_is_named(self):
        def check(tool):
            settings = dict(NO_LIMITS)
            if tool in ("claude", "codex"):  # the other ones have it as a setting of their own
                settings["disabled"] = False
            self.own(tool, {**stdio(tool, "x"), **settings})
            self.assertEqual(self.choice(tool, "mine")["not_taken_over"], list(settings))
            self.act(tool, "mine", "import")

        self.in_each_tool(check)

    def test_a_field_of_the_shared_config_that_the_tool_does_not_have(self):
        self.own("claude", {**stdio("claude", "x"), "cwd": "/demo"})
        shown = self.act("claude", "mine", "import")
        self.assertIn("does not get these settings of Claude Code: cwd", shown)
        self.assertNotIn("only Claude Code knows", shown)

    def test_an_adapter_that_cannot_tell(self):
        def check(tool):
            self.source()
            self.set_commands(tool, {"mine": "x"})
            kind = type(adapters.get_adapter(tool))
            with mock.patch.object(kind, "mcp_left_out", lambda *_a: None):
                self.assertEqual(self.actions(tool, "mine"), ["delete-local", "skip"])

        self.in_each_tool(check)

    def test_a_reference_in_the_way_of_a_tool(self):
        def check(tool):
            entries = [stdio(tool, "x", text) for text in ("${DEMO}", "a{env:DEMO}", "{file:~/a}")]
            entries += [stdio(tool, "${DEMO}/x"), http(tool, URL + "/${DEMO}")]
            if tool in ("codex", "opencode"):
                entries.append({**stdio(tool, "x"), "cwd": "{env:DEMO}/x"})
            for entry in entries:
                shared = {"url": f"{URL}/old"} if entry.keys() & {"url", "serverUrl"} else OLD
                for action, servers in (("import", {}), ("promote", {"mine": shared})):
                    with self.subTest(entry=entry, action=action):
                        self.own(tool, entry, **servers)
                        self.assertNotIn(action, self.actions(tool, "mine"))
                        self.assertIn(
                            "a reference in the way of one tool",
                            self.reasons(tool, "mine", action),
                        )

        self.in_each_tool(check)

    def test_a_reference_that_the_shared_config_has_already(self):
        def check(tool):
            shared = {"command": "old", "args": ["{file:~/demo}", "1"]}
            self.source(servers={"mine": shared})
            self.write_servers(tool, {"mine": stdio(tool, "new", "{file:~/demo}", "1")})
            self.act(tool, "mine", "promote")
            self.settle(tool, "mine", "promote")
            self.assertEqual(self.shared()["mine"], {**shared, "command": "new"})

        self.in_each_tool(check)


class OtherToolTextTests(ActionCase):
    """What the next `sync` does in the tools that this run does not write."""

    def test_a_tool_that_cannot_take_the_new_version(self):
        secret_header = {"url": URL, "headers": {"X-Demo": "Token {env:DEMO}"}, "type": "remote"}
        self.source(servers={"mine": {"url": URL}})
        self.sync()
        self.write_servers("opencode", {"mine": secret_header})
        before = self.raw("agy", "mine"), self.raw("codex", "mine")
        shown = self.settle("opencode", "mine", "promote")
        for label in ("Antigravity", "Codex"):
            self.assertIn(
                f"{label} is not changed now. The next `all-agents sync` keeps the version that is "
                "there now. That tool cannot take this one: ",
                shown,
            )
        self.run_command("sync", "--yes")
        self.assertEqual((self.raw("agy", "mine"), self.raw("codex", "mine")), before)
        self.write_servers("agy", {})
        self.write_servers("opencode", {"mine": {**secret_header, "url": f"{URL}/2"}})
        shown = self.settle("opencode", "mine", "promote", "1")
        self.assertIn("does not add it there. That tool cannot take it: ", shown)

    def test_a_tool_that_can_store_only_a_part(self):
        self.source()
        self.write_servers("codex", {"mine": {**stdio("codex", "x"), "cwd": "/demo"}})
        shown = self.settle("codex", "mine", "import")
        gap = "that tool cannot store all of it: cwd not stored"
        self.assertIn(f"Claude Code is not changed now. The next `all-agents sync` adds it there, "
                      f"but {gap}", shown)
        self.assertNotIn("Antigravity is not changed now. The next `all-agents sync` adds it there"
                         ", but", shown)

    def test_a_tool_that_has_the_part_already(self):
        self.source()
        self.set_commands("claude", {"mine": "x"})
        self.write_servers("codex", {"mine": {**stdio("codex", "x"), "cwd": "/demo"}})
        shown = self.settle("codex", "mine", "import")
        self.assertIn("keeps it as it is there. That tool cannot store all of it: cwd", shown)


class WordTests(ActionCase):
    def listed(self, tool: str, *flags: str) -> str:
        return self.run_command("resolve", "--tool", tool, *flags)[1]

    def test_who_looks_after_a_server_that_only_the_tool_has(self):
        def check(tool):
            self.source(servers={"keep": KEEP})
            self.set_commands(tool, {"mine": "old"})
            self.settle(tool, "mine", "import")  # all-agents did not write it, but keeps it now
            self.source(servers={"keep": KEEP})
            self.edit_tool(tool, "mine")
            self.edit_tool(tool, "other")
            out = self.listed(tool)
            self.assertIn("not in the shared config (all-agents looks after it)", out)
            self.assertIn("not in the shared config (all-agents does not look after it)", out)
            self.assertNotIn("all-agents wrote it", out)

        self.in_each_tool(check)

    def test_a_server_that_the_shared_config_has_for_others(self):
        def check(tool):
            other = next(t for t in TOOLS if t != tool)
            self.source(servers={"mine": OLD})
            self.sync()
            self.source(servers={"mine": {**OLD, "tools": [other]}})
            self.edit_tool(tool, "mine")
            out = self.listed(tool)
            self.assertIn("but the shared config does not have it for this tool", out)

        self.in_each_tool(check)

    def test_a_shared_server_that_the_tool_cannot_hold(self):
        self.source(servers={"mine": {"url": URL}})
        self.sync()
        self.source(servers={"mine": {"url": URL, "headers": {"X-Demo": "${DEMO}"}}})
        out = self.listed("agy")
        self.assertIn(
            "in Antigravity, but Antigravity cannot hold the version of the shared config", out
        )
        self.assertNotIn("only in Antigravity", out)
        shown = self.settle("agy", "mine", "apply-shared")
        self.assertIn("because Antigravity cannot hold the shared version", shown)

    def test_an_item_that_the_shared_config_leaves_out_here(self):
        def check(tool):
            other = next(t for t in TOOLS if t != tool)
            self.source(servers={"mine": {**OLD, "tools": [other]}, "keep": KEEP})
            self.sync()
            out = self.listed(tool, "--item", "keep")
            label = adapters.get_adapter(tool).label
            self.assertIn(f"MCP server keep: {label} and the shared config are equal.", out)

        self.in_each_tool(check)
        self.setUp()
        self.source(skills=("demo",), exclude={"codex": ("demo",)}, off=("opencode",))
        self.skill(self.paths("codex").skills_dir / "demo")
        out = self.listed("codex", "--item", "demo")
        self.assertIn(
            "skill demo: the shared config has it, but not for Codex, so nothing is compared.", out
        )
        self.assertNotIn("equal", out)

    def test_a_name_that_claude_code_does_not_accept(self):
        self.source()
        self.write_servers("claude", {"a.b": stdio("claude", "x")})
        reason = self.reasons("claude", "a.b", "delete-local")
        self.assertIn("name", reason)
        self.assertIn("remove it by hand", reason)
        self.assertNotIn("owned entry", reason)
        reason = self.reasons("claude", "a.b", "import")
        self.assertIn("only letters, digits, hyphens and underscores in a name", reason)

    def test_an_entry_that_is_no_object(self):
        self.source()
        self.write_servers("claude", {"mine": "text"})
        self.assertIn("is not an object", self.reasons("claude", "mine", "delete-local"))


class CommentTests(ActionCase):
    def test_a_lost_comment_is_named(self):
        self.source()
        text = """{"version": 1, "servers": {"mine": {
          "command": "old", // stays
          "args": ["1", // goes away
            "2"]
        }}}"""
        (self.env.config_dir / "mcp.jsonc").write_text(text, "utf-8")
        for args, lost in ((("9",), True), (("1", "2"), False)):
            with self.subTest(args=args):
                self.write_servers("codex", {"mine": stdio("codex", "new", *args)})
                shown = self.settle("codex", "mine", "promote")
                heading = "These comments in the shared config are lost:"
                self.assertEqual(f"{heading}\n  | // goes away\n" in shown, lost)
                self.assertEqual(heading in shown, lost)
                self.assertNotIn("// stays", shown)
                self.undo()

    def test_a_lost_comment_of_the_tool_is_named(self):
        """Whether an edit loses a comment depends on the tool. What it loses is on the screen."""
        lost_in = {}
        for tool in ("agy", "codex", "opencode"):  # the file of the other one cannot hold any
            other = next(t for t in ("agy", "codex") if t != tool)
            label = adapters.get_adapter(tool).label
            for action, more in (
                ("apply-shared", ()), ("remove-shared", ()), ("promote", ("2",)),
                ("delete-local", ()), ("install", ()),
            ):
                with self.subTest(tool=tool, action=action):
                    self.setUp()
                    name = {"delete-local": "mine", "install": "new"}.get(action, "change")
                    self.source(servers={"change": {"command": "old", "args": ["1"]}})
                    self.sync()
                    if action in ("delete-local", "install"):
                        self.source(servers={"keep": KEEP, "new": NEW})
                        self.set_commands(tool, {"mine": "old"})
                    elif action in ("apply-shared", "remove-shared"):
                        self.source(servers={"change": NEW})
                    elif action == "promote":
                        self.set_commands(tool, {"change": "old"})
                        self.set_commands(other, {"change": "theirs"})
                    path, mark = self.paths(tool).mcp, "#" if tool == "codex" else "//"
                    text = path.read_text("utf-8")
                    text = text.replace('"old"', f'"old" {mark} the "first"\n', 1)
                    text = text.replace('"1"', f'"1" {mark} second\n', 1)
                    path.write_text(f"{mark} top\n{text}", "utf-8")
                    shown = self.settle(tool, name, action, *more)
                    after = path.read_text("utf-8")
                    lost = [
                        comment
                        for comment in (f"{mark} top", f'{mark} the "first"', f"{mark} second")
                        if comment in f"{mark} top{text}" and comment not in after
                    ]
                    heading = f"These comments in the file of {label} are lost:"
                    listed = shown.partition(heading)[2].partition("Do this?")[0]
                    self.assertEqual(listed.split("\n")[1:-1], [f"  | {c}" for c in lost])
                    lost_in[tool, action] = bool(lost)
        kept = {place for place, is_lost in lost_in.items() if not is_lost}
        installed = {(tool, "install") for tool in ("agy", "codex", "opencode")}
        self.assertEqual(kept, installed | {("agy", "promote")})  # only a text is replaced there


class HiddenByNameTests(ActionCase):
    """A value that its name makes one to keep back is on no screen, and a change of it still is."""

    #: Each contains no other one, so that none can hide behind the mask of another.
    VALUES = ("alpha-word", "bravo-word", "delta-word", "gamma-word", "kappa-word")

    def held(self, tool: str) -> None:
        alpha, bravo, delta, gamma, kappa = self.VALUES
        envs = "environment" if tool == "opencode" else "env"
        self.source(servers={"mine": {
            "command": "x", "args": ["--pat", alpha], "env": {"DB_PASS": bravo, "NPM_AUTH": delta},
        }})
        self.sync()
        entry = stdio(tool, "x", "--pat", gamma)
        self.write_servers(tool, {"mine": {**entry, envs: {"DB_PASS": kappa, "NPM_AUTH": delta}}})

    def test_in_the_list_and_in_the_preview(self):
        def check(tool):
            self.held(tool)
            listed = self.run_command("resolve", "--tool", tool)[1]
            data = json.dumps(self.preview(tool))
            status = self.run_command("status", "--tool", tool, "--json")[1]
            plan = self.run_command("sync", "--dry-run", "--tool", tool)[1]
            # `act` asks for every change to be visible: two hidden values do not look the same
            shown = [self.act(tool, "mine", action) for action in ("apply-shared", "remove-shared")]
            for text in (listed, data, status, plan, *shown):
                for value in self.VALUES:
                    self.assertNotIn(value, text)
            for text in (listed, data, shown[0]):
                self.assertIn("*** (2)", text)

        self.in_each_tool(check)

    def test_inside_a_value_that_is_shown_as_it_is(self):
        def check(tool):
            self.source(servers={"mine": {"command": "old", "args": ["DB_PASS=alpha-word"]}})
            self.sync()
            self.write_servers(tool, {"mine": stdio(tool, "new", "DB_PASS=alpha-word")})
            shown = self.act(tool, "mine", "apply-shared")
            self.assertIn("DB_PASS=***", shown)
            self.assertNotIn("alpha-word", shown)

        self.in_each_tool(check)

    def test_in_the_versions_to_choose_from(self):
        both = ["--pat", "alpha-word", "--pat", "bravo-word"]
        self.source(servers={"mine": {"command": "x", "args": both}})
        self.sync()
        self.write_servers("agy", {"mine": stdio("agy", "x", *both[:2])})
        self.write_servers("codex", {"mine": stdio("codex", "x", *both[2:])})
        number = self.actions("agy", "mine").index("promote") + 1
        shown = self.resolve("agy", "--item", self.id("agy", "mine"), answers=[str(number), ""])[1]
        versions = shown.partition("Other tools have their own version")[2]
        self.assertIn('"*** (2)"', versions)
        for value in both[1::2]:
            self.assertNotIn(value, shown)

    def test_in_the_instructions(self):
        self.source(text="DB_PASS=alpha-word\n")
        self.sync()
        path = self.paths("claude").instructions
        text = path.read_text("utf-8").replace("alpha-word", "bravo-word")
        path.write_text(text, "utf-8")
        listed = self.run_command("resolve", "--tool", "claude")[1]
        self.assertIn("DB_PASS=***\n", listed)
        self.assertIn("DB_PASS=*** (2)", listed)
        for value in ("alpha-word", "bravo-word"):
            self.assertNotIn(value, listed)

    def test_in_a_command_line(self):
        def server(command: str, value: str) -> dict:
            return {"mine": {"command": command, "env": {"DB_PASS": value}}}

        self.source(servers=server("old", "alpha-word"))
        self.sync()
        self.source(servers=server("new", "bravo-word"))
        plan = self.run_command("sync", "--dry-run", "--tool", "claude")[1]
        self.write_servers("claude", {"mine": {**stdio("claude", "own"),
                                               "env": {"DB_PASS": "delta-word"}}})
        shown = self.settle("claude", "mine", "apply-shared")
        for text in (plan, shown):
            for value in ("alpha-word", "bravo-word", "delta-word"):
                self.assertNotIn(value, text)
            # what is written and what `undo` would write back do not look the same
            self.assertRegex(text, r'add-json .*"DB_PASS": *"\*\*\*')
            self.assertRegex(text, r'add-json .*"DB_PASS": *"\*\*\* \(2\)"')

    def test_in_a_lost_comment_of_the_shared_config(self):
        self.source()
        text = """{"version": 1, "servers": {"mine": {"command": "old",
          "args": ["1", // DB_PASS = "alpha-word"
            "2"]}}}"""
        (self.env.config_dir / "mcp.jsonc").write_text(text, "utf-8")
        self.write_servers("codex", {"mine": stdio("codex", "new", "9")})
        shown = self.settle("codex", "mine", "promote")
        self.assertIn('  | // DB_PASS = "***"\n', shown)
        self.assertNotIn("alpha-word", shown)

    def test_in_a_lost_comment_of_the_tool(self):
        self.source(servers={"keep": KEEP})
        self.set_commands("codex", {"mine": "old"})
        path = self.paths("codex").mcp
        text = path.read_text("utf-8").replace('"old"', '"old" # NPM_AUTH=alpha-word\n', 1)
        path.write_text(text, "utf-8")
        shown = self.settle("codex", "mine", "delete-local")
        self.assertIn("  | # NPM_AUTH=***\n", shown)
        self.assertNotIn("alpha-word", shown)


class RenamedVariableTests(ActionCase):
    def test_the_advice_says_to_rename_it_and_can_be_followed(self):
        for tool, envs, ref in (("claude", "env", "${%s}"), ("opencode", "environment", "{env:%s}")):
            with self.subTest(tool=tool):
                self.setUp()
                self.source()
                entry = stdio(tool, "x")
                self.write_servers(tool, {"mine": {**entry, envs: {"DEMO_TOKEN": ref % "DEMO"}}})
                reason = self.reasons(tool, "mine", "import")
                self.assertIn("take a variable of another name: env 'DEMO_TOKEN'", reason)
                self.assertIn("passes a variable only under its own name", reason)
                self.assertIn("has to be renamed", reason)
                self.assertNotIn("refer to it by its name", reason)
                renamed = {envs: {"DEMO_TOKEN": ref % "DEMO_TOKEN"}}
                self.write_servers(tool, {"mine": {**entry, **renamed}})
                self.settle(tool, "mine", "import")
                self.assertEqual(self.shared()["mine"]["env_vars"], ["DEMO_TOKEN"])

    def test_a_literal_next_to_it_keeps_its_own_advice(self):
        self.source()
        env = {"DEMO_TOKEN": "${DEMO}", "OTHER_TOKEN": "alpha-word"}
        self.write_servers("claude", {"mine": {**stdio("claude", "x"), "env": env}})
        reason = self.reasons("claude", "mine", "import")
        self.assertIn("moved safely: env 'OTHER_TOKEN'; put each", reason)
        self.assertIn("another name: env 'DEMO_TOKEN'; ", reason)


class SecretTests(ActionCase):
    """A value that looks like a secret stays in the tool, and the advice leads somewhere."""

    def test_a_name_that_says_secret(self):
        def check(tool):
            envs = "environment" if tool == "opencode" else "env"
            for entry, place in (
                ({**stdio(tool, "x"), envs: {"DB_PASS": "hunter2"}}, "env 'DB_PASS'"),
                (stdio(tool, "x", "--pat", "hunter2"), "args '--pat'"),
                (http(tool, f"{URL}?key=hunter2"), "url 'key'"),
            ):
                shared = {"url": f"{URL}/old"} if place.startswith("url") else OLD
                for action, servers in (("import", {}), ("promote", {"mine": shared})):
                    with self.subTest(place=place, action=action):
                        self.source(servers=servers)
                        self.write_servers(tool, {"mine": entry})
                        self.assertNotIn(action, self.actions(tool, "mine"))
                        reason = self.reasons(tool, "mine", action)
                        self.assertIn(f"by its name this could be a secret, so its value is not "
                                      f"copied: {place}; ", reason)
                        self.assertIn("If it is no secret, change the shared config by hand",
                                      reason)
                        self.assertNotIn("hunter2", reason)

        self.in_each_tool(check)

    def test_a_random_value_in_a_url(self):
        def check(tool):
            self.source()
            url = f"{URL}?code=aB3dE5fG7hJ9kL1mN3pQ_5rS7tU9vW1xY3z"
            self.write_servers(tool, {"mine": http(tool, url)})
            self.assertNotIn("import", self.actions(tool, "mine"))
            self.assertIn("its url looks like it holds a secret",
                          self.reasons(tool, "mine", "import"))
            self.source(servers={"mine": {"url": url}})  # a person may write it there
            self.assertEqual(self.preview(tool)["choices"][-1]["kind"], "instructions")

        self.in_each_tool(check)

    def test_a_reference_is_not_answered_with_the_secret_itself(self):
        def check(tool):
            ref = "{env:DEMO_TOKEN}" if tool == "opencode" else "${DEMO_TOKEN}"
            for entry, advice in (
                (stdio(tool, "x", "--token", ref), "list that variable in `env_vars`"),
                (http(tool, f"{URL}?token={ref}"), "send it in a header"),
            ):
                self.source()
                self.write_servers(tool, {"mine": entry})
                reason = self.reasons(tool, "mine", "import")
                self.assertIn("If the value is no secret, write it there itself. If it is one, "
                              "take the value out, ", reason)
                self.assertIn(advice, reason)

        self.in_each_tool(check)

    def test_what_a_person_wrote_into_the_shared_config_stays(self):
        def check(tool):
            shared = {**OLD, "args": ["--key", "demo"], "env": {"SORT_KEY": "demo"}}
            self.source(servers={"mine": shared})
            self.sync()
            entry = stdio(tool, "new", "--key", "demo")
            entry["environment" if tool == "opencode" else "env"] = {"SORT_KEY": "demo"}
            self.write_servers(tool, {"mine": entry})
            self.act(tool, "mine", "promote")

        self.in_each_tool(check)

    def test_the_advice_can_be_followed(self):
        """What the reason asks for is possible: afterwards nothing stands in the way."""

        def check(tool):
            for flag, start in (("--token", "its args looks like"), ("--pat", "by its name")):
                entry = stdio(tool, "x", flag, "hunter2")
                self.setUp()
                self.source()
                self.write_servers(tool, {"mine": entry})
                reason = self.reasons(tool, "mine", "import")
                self.assertTrue(reason.startswith(start), reason)
                self.assertIn("list that variable in `env_vars` of the shared config", reason)
                self.write_servers(tool, {"mine": stdio(tool, "x")})
                self.settle(tool, "mine", "import")
                self.source(servers={"mine": {"command": "x", "env_vars": ["DEMO_TOKEN"]}})
                self.sync()
            self.setUp()
            self.source()
            self.write_servers(tool, {"mine": http(tool, f"{URL}?token=hunter2")})
            reason = self.reasons(tool, "mine", "import")
            self.assertIn("send it in a header that refers to an environment variable", reason)
            self.assertNotIn("env_vars", reason)
            self.write_servers(tool, {"mine": http(tool, URL)})
            self.settle(tool, "mine", "import")
            self.source(servers={"mine": {"url": URL, "headers": {"X-Demo": "${DEMO_TOKEN}"}}})
            self.sync()

        self.in_each_tool(check)


if __name__ == "__main__":
    unittest.main()
