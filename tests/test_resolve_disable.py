"""MCP policy decisions against temporary native files and the test CLI."""

import json
from dataclasses import replace
from types import SimpleNamespace
from unittest import mock

import _bootstrap  # noqa: F401
from one_setup_all_agents.adapters import get_adapter
from one_setup_all_agents.adapters.base import ToolAdapter
from one_setup_all_agents.commands import _policy
from one_setup_all_agents.config_source import MCP_NAME, ServerEntry
from one_setup_all_agents.drift.resolve import Choice, Decision, Refused
from one_setup_all_agents.engine import fsops
from one_setup_all_agents.model import ItemRef, Kind, McpServer, Scope
from resolve_support import NEW, OLD, SECRET, ResolveCase, readable


class PolicyTests(ResolveCase):
    def inspect_policy(self, tool):
        doc = self.preview(tool, "--item", "demo", "--item", self.id(tool, "demo"))
        self.assertEqual(doc["changes"], [])
        self.assertEqual(doc["state"], "selection_required")
        (row,) = doc["choices"]
        return row

    def act(self, tool, action, *answers, spread=("",), expect=0):
        row = self.inspect_policy(tool)
        number = str(row["actions"].index(action) + 1)
        code, out, err = self.resolve(
            tool, "--item", "demo", answers=[number, *answers], spread=spread
        )
        self.assertEqual(code, expect, out + err)
        return out + err

    def member(self, tool):
        return get_adapter(tool).raw_member(self.env, Scope.GLOBAL, Kind.MCP, "demo")

    def test_native_switch_and_undo(self):
        self.source(text=None, servers={"demo": OLD})
        self.sync()
        before = self.everything()
        self.assertFalse(self.preview("codex")["choices"])
        for tool in ("codex", "agy", "opencode"):
            with self.subTest(tool=tool):
                self.assertEqual(self.inspect_policy(tool)["actions"], ["disable", "skip"])
                self.assertEqual(before, self.everything())
                files, ledger = self.files(), self.ledger()
                self.act(tool, "disable", "1", "y")
                self.assertEqual(self.shared()["demo"], dict(OLD, disabled_for=[tool]))
                self.assertFalse(get_adapter(tool).read_mcp(self.env, Scope.GLOBAL)["demo"].enabled)
                self.undo()
                self.assertEqual((self.files(), self.ledger()), (files, ledger))
                before = self.everything()

    def test_remove_and_restore(self):
        self.source(text=None, servers={"demo": dict(OLD, disabled_for=["agy"])})
        self.sync()
        before, ledger = readable(self.files()), self.ledger()
        self.act("claude", "disable", "1", "y", spread=("all",))
        self.assertIsNone(self.member("claude"))
        self.assertFalse(self.shared()["demo"]["enabled"])
        self.assertEqual(self.shared()["demo"]["disabled_for"], ["agy"])
        self.act("claude", "enable", "y")
        self.assertIsNotNone(self.member("claude"))
        self.undo()
        self.undo()
        self.assertEqual((readable(self.files()), self.ledger()), (before, ledger))

    def test_keep_inactive_and_clear_exclusion(self):
        self.source(
            text=None,
            servers={"demo": dict(OLD, disabled_for=["claude", "opencode"])},
            off=["claude", "agy"],
        )
        self.act("codex", "disable", "2", "2", "y")
        self.assertEqual(
            self.shared()["demo"], dict(OLD, disabled_for=["opencode", "agy", "codex"])
        )
        self.assertIsNone(self.member("claude"))
        self.assertFalse(json.loads(self.member("codex"))["enabled"])

    def test_repair_source_only(self):
        self.source(text=None, servers={"demo": dict(OLD, disabled_for=["claude"])})
        out = self.act("claude", "enable", "y")
        self.assertIn("install", out)
        self.assertIsNone(self.member("claude"))
        self.assertEqual(self.shared()["demo"], OLD)

    def test_foreign_and_deferred_drift(self):
        self.source(text=None, servers={"demo": OLD})
        self.user_server("codex", "demo", "old")
        before = self.member("codex")
        self.act("codex", "disable", "1", "y")
        self.assertEqual(before, self.member("codex"))
        self.assertEqual(self.ledger(), ({}, {}))
        self.undo()
        self.sync(expect=0)
        self.source(text=None, servers={"demo": NEW})
        before = self.member("agy"), self.ledger()
        out = self.act("agy", "disable", "1", "y")
        self.assertIn("other native fields", out)
        self.assertEqual((self.member("agy"), self.ledger()), before)

    def test_stale_deferred_duplicate(self):
        self.source(text=None, servers={"demo": OLD})
        self.sync()
        path = self.paths("claude").mcp

        def change():
            path.write_bytes(path.read_bytes().replace(b"{", b'{"mcpServers": {},', 1))
            self.before = self.files(), self.ledger(), self.operations()
            return "y"

        self.act("codex", "disable", "2", "1", change, expect=4)
        self.assertEqual(self.before, (self.files(), self.ledger(), self.operations()))
        row = self.inspect_policy("codex")
        self.assertIn("disable global (remove)", row["policy"]["blockers"])

    def test_cancel(self):
        self.source(text=None, servers={"demo": OLD})
        for answers in [
            ("",),
            ("2", ""),
            ("2", "1", "n"),
            ("2", EOFError),
            ("2", "1", KeyboardInterrupt),
        ]:
            before = self.everything()
            self.act("codex", "disable", *answers)
            self.assertEqual(self.everything(), before)

    def test_two_switchless_targets_require_exact_answers(self):
        adapter = SimpleNamespace(
            capabilities={Kind.MCP}, mcp_disable_supported=ToolAdapter.mcp_disable_supported
        )
        self.assertFalse(adapter.mcp_disable_supported)
        entry = ServerEntry(McpServer("demo", command="demo"), disabled_for=("other", "agy"))
        world = SimpleNamespace(
            tool="codex",
            source=SimpleNamespace(servers={"demo": entry}),
            adapters={
                "other": adapter,
                "claude": adapter,
                "codex": get_adapter("codex"),
                "agy": get_adapter("agy"),
            },
        )
        ref = ItemRef("codex", Kind.MCP, "demo")
        remove = ("claude", "remove")
        both = (remove, ("other", "remove"))

        def decide(answers):
            return _policy.candidate(
                world, ref, Decision(Choice.DISABLE, scope="global", answers=answers)
            )

        for invalid in (
            (),
            (remove,),
            (*both, remove),
            (*both, ("agy", "keep")),
            (remove, ("other", "keep")),
            (remove, ("other", "unknown")),
        ):
            with self.assertRaises(Refused):
                decide(invalid)
        self.assertEqual(decide(both), replace(entry, server=replace(entry.server, enabled=False)))
        keep = tuple((tool, "keep") for tool, _ in both)
        self.assertEqual(decide(keep).disabled_for, ("agy", "codex"))
        world.source.servers["demo"] = decide(keep)
        with self.assertRaisesRegex(Refused, "unchanged"):
            decide(keep)
        self.assertFalse(_policy.targets(world, replace(entry, tools=())))

    def test_legacy_switch_typed_values_and_ambiguous_fields(self):
        self.source(text=None, servers={"demo": OLD})
        self.paths("opencode").mcp.write_bytes(
            b'{"mcp":{"other":{"type":"local","command":["demo"]}}}'
        )
        self.sync()
        self.act("opencode", "disable", "1", "y")
        self.assertIs(json.loads(self.member("opencode"))["enabled"], False)
        for tool in ("codex", "opencode", "agy"):
            check = get_adapter(tool).switch_only
            flag = b'"disabled":true' if tool == "agy" else b'"enabled":false'
            before = b'{"extra":[{"key":true}]}'
            after = before[:-1] + b"," + flag + b"}"
            self.assertTrue(check(self.env, before, after, False))
            self.assertFalse(check(self.env, before, after.replace(b":true}", b":1}", 1), False))
            self.assertFalse(check(self.env, before, b'{"enabled":false,"disabled":true}', False))

    def test_source_bytes_and_single_undo(self):
        self.source(text=None, servers={"demo": OLD})
        path = self.env.config_dir / MCP_NAME
        raw = (
            b'\xef\xbb\xbf{\r\n  "version": 1, // keep\r\n  "servers": {\r\n'
            b'    "demo": {"command":"old", "enabled":true, "args":[], '
            b'"disabled_for":["codex", /* lost */ "agy"]},\r\n'
            b'    "other": {"command":"keep"}\r\n  }\r\n}\r\n'
        )
        path.write_bytes(raw)
        out = self.act("codex", "enable", "y")
        self.assertIn("lost", out)
        self.assertEqual(
            path.read_bytes(), raw.replace(b'["codex", /* lost */ "agy"]', b'[\r\n  "agy"\r\n]')
        )
        self.undo()
        self.assertEqual(path.read_bytes(), raw)
        for bad in (
            raw.replace(b"\r\n", b"\n", 1),
            raw.replace(b'"enabled":', b'"enabled":true,"enabled":'),
        ):
            path.write_bytes(bad)
            row = self.preview("codex", "--item", "demo")["choices"][0]
            self.assertFalse(row["policy"]["scopes"])
            self.assertEqual(path.read_bytes(), bad)

    def test_baseline_only_and_edited_without_authority(self):
        self.source(text=None, servers={"demo": OLD})
        self.sync()
        self.version_1()
        self.write_servers("codex", {"demo": dict(OLD, enabled=False)})
        before = self.member("codex")
        out = self.act("codex", "disable", "1", "y")
        self.assertIn("record baseline only", out)
        self.assertEqual(before, self.member("codex"))
        self.assertEqual(set(self.baselines()), {("codex", "mcp", "demo")})
        self.undo()
        self.write_servers("codex", {"demo": NEW})
        before = self.member("codex"), self.ledger()
        self.act("codex", "disable", "1", "y")
        self.assertEqual((self.member("codex"), self.ledger()), before)

    def test_dormant_conflict_and_absent_tracking(self):
        self.source(text=None, servers={"demo": dict(OLD, enabled=False, disabled_for=["claude"])})
        self.own("claude", Kind.MCP, "demo")
        before = self.ledger()
        out = self.act("claude", "enable", "y")
        self.assertIn("disabled_for", out)
        self.assertEqual(self.shared()["demo"], dict(OLD, disabled_for=["claude"]))
        self.assertIsNone(self.member("claude"))
        self.assertEqual(self.ledger(), before)
        self.act("claude", "disable", "1", "y")
        self.assertEqual(self.baselines()[("claude", "mcp", "demo")]["view"], "absent")

    def test_shared_source_and_inactive_native_storage(self):
        self.source(text=None, servers={"demo": dict(OLD, tools=["codex"])}, off=["agy"])
        adapter = type(get_adapter("agy"))
        original = adapter.paths
        for dest in (self.paths("codex").mcp, self.env.config_dir / MCP_NAME):

            def paths(adapter, env, scope, path=dest):
                return replace(original(adapter, env, scope), mcp=path)

            with mock.patch.object(adapter, "paths", paths):
                row = self.preview("codex", "--item", "demo")["choices"][0]
                self.assertFalse(row["policy"]["scopes"])
                self.assertIn("shared MCP storage", str(row["policy"]["blockers"]))

    def test_cli_hard_link_and_duplicate_siblings(self):
        self.source(text=None, servers={"demo": OLD}, off=["agy"])
        self.sync()
        path = self.paths("claude").mcp
        alias = self.paths("agy").mcp
        alias.hardlink_to(path)
        self.assertIn("shared MCP storage", str(self.inspect_policy("codex")["policy"]))
        alias.unlink()
        raw = path.read_bytes()
        for extra in (b'"other":{},"other":{},', b'"demo":{},', b'"Demo":{},'):
            path.write_bytes(raw.replace(b'"demo":', extra + b'"demo":', 1))
            row = self.inspect_policy("codex")
            self.assertIn("disable global (remove)", row["policy"]["blockers"])
            self.assertIn("here", row["policy"]["scopes"]["disable"])

    def test_parent_link_and_final_symlink(self):
        self.source(text=None, servers={"demo": dict(OLD, tools=["codex"])}, off=["agy"])
        dest = self.paths("codex").mcp
        self.write_servers("codex", {})
        alias = self.root / "alias"
        fsops.create_dir_link(alias, dest.parent)
        adapter = type(get_adapter("agy"))
        original = adapter.paths
        for path in (alias / dest.name, self.root / "other.json"):
            if path.parent == self.root:
                if not fsops.can_create_symlinks():
                    continue
                path.symlink_to(dest)

            def paths(adapter, env, scope, p=path):
                return replace(original(adapter, env, scope), mcp=p)

            with mock.patch.object(adapter, "paths", paths):
                row = self.preview("codex", "--item", "demo")["choices"][0]
                self.assertIn("shared MCP storage", str(row["policy"]))

    def test_mixed_native_source_and_default_none(self):
        self.source(text=None, servers={"demo": OLD, "other": OLD})
        self.sync()
        self.source(text=None, servers={"demo": OLD, "other": NEW})
        before = self.files(), self.ledger()
        code, out, err = self.resolve(
            "codex",
            "--item",
            "demo",
            "--item",
            "other",
            answers=["1", "1", "1", "y"],
            spread=("all",),
        )
        self.assertEqual(code, 0, out + err)
        self.assertEqual(json.loads(self.member("codex")), dict(OLD, args=[], enabled=False))
        self.assertTrue(get_adapter("agy").read_mcp(self.env, Scope.GLOBAL)["demo"].enabled)
        self.assertEqual(
            get_adapter("agy").read_mcp(self.env, Scope.GLOBAL)["other"].command, "new"
        )
        self.undo()
        self.assertEqual((self.files(), self.ledger()), before)

    def test_late_rollback_and_pending_recovery(self):
        self.source(text=None, servers={"demo": OLD})
        self.sync()
        before = readable(self.files()), self.ledger()
        for bad, code in ((False, 1), (True, 5)):
            calls = []

            def fail(argv, broken=bad):
                calls.append(argv)
                return broken and len(calls) > 1

            self.cli.fail_if = fail
            with mock.patch(
                "one_setup_all_agents.engine.apply.atomic_write", side_effect=OSError("disk full")
            ):
                out = self.act("claude", "disable", "1", "y", expect=code)
            if bad:
                self.assertIn("undo --recover", out)
            else:
                self.assertEqual((readable(self.files()), self.ledger()), before)

    def test_unsafe_inverse_literal_header_and_missing_cli(self):
        self.source(text=None, servers={"demo": OLD})
        self.sync()
        path = self.paths("claude").mcp
        clean = path.read_bytes()
        for field, value in (("cwd", "demo"), ("args", ["--token", SECRET])):
            old = json.loads(clean)["mcpServers"]["demo"]
            self.write_servers("claude", {"demo": {**old, field: value}})
            before = self.member("claude"), self.ledger()
            self.assertNotIn(SECRET, json.dumps(self.inspect_policy("claude")))
            out = self.act("claude", "disable", "1", "y")
            self.assertNotIn(SECRET, out)
            self.assertEqual((self.member("claude"), self.ledger()), before)
            self.undo()
        path.write_bytes(clean)
        self.env.environ["ALL_AGENTS_CLAUDE_BIN"] = str(self.root / "gone")
        self.env.environ["PATH"] = ""
        out = self.act("claude", "disable", "1", "y")
        self.assertIn("CLI was not found", out)
        self.assertEqual(path.read_bytes(), clean)
        self.undo()
        self.disown("claude", Kind.MCP)
        self.write_servers(
            "claude",
            {
                "demo": {
                    "type": "http",
                    "url": "https://example.test",
                    "headers": {"Authorization": SECRET},
                }
            },
        )
        before = self.member("claude"), self.ledger()
        out = self.act("claude", "disable", "1", "y")
        self.assertIn("literal headers", out)
        self.assertNotIn(SECRET, out)
        self.assertEqual((self.member("claude"), self.ledger()), before)

    def test_stale_after_confirmation(self):
        for case in (
            "ledger",
            "baseline",
            "active",
            "selected",
            "propagated",
            "retained",
            "source",
        ):
            with self.subTest(case=case):
                self.setUp()
                self.source(text=None, servers={"demo": OLD})
                self.sync()
                self.disown("agy", Kind.MCP)

                def change(case=case):
                    if case == "ledger":
                        self.own("agy", Kind.MCP, "demo")
                    elif case == "baseline":
                        self.version_1()
                    elif case == "active":
                        self.source(text=None, servers={"demo": OLD}, off=["agy"])
                    elif case == "source":
                        path = self.env.config_dir / MCP_NAME
                        path.write_bytes(path.read_bytes() + b" ")
                    else:
                        tool = {"selected": "codex", "propagated": "claude", "retained": "agy"}[
                            case
                        ]
                        self.edit_tool(tool, "demo")
                    self.before = self.files(), self.ledger(), self.operations()
                    return "y"

                self.act("codex", "disable", "2", "1", change, spread=("all",), expect=4)
                self.assertEqual(self.before, (self.files(), self.ledger(), self.operations()))

    def test_excluded_and_local_only_have_no_policy(self):
        self.source(text=None, servers={"demo": dict(OLD, tools=[])})
        self.user_server("codex", "demo")
        self.assertEqual(self.preview("codex", "--item", "demo")["state"], "noop")
        self.source(text=None)
        self.assertNotIn("policy", self.inspect_policy("codex"))

    def test_policy_with_import_promotion_and_shared_removal(self):
        self.source(text=None, servers={"demo": OLD, "other": OLD, "remove": OLD})
        self.sync()
        self.write_servers("codex", {"demo": dict(OLD, args=[]), "other": NEW, "mine": NEW})
        before = self.files(), self.ledger()
        flags = [
            value for name in ("demo", "mine", "other", "remove") for value in ("--item", name)
        ]
        rows = self.preview("codex", *flags)["choices"]
        answers = []
        for row, action in zip(
            rows, ("disable", "import", "promote", "remove-shared"), strict=True
        ):
            answers.append(str(row["actions"].index(action) + 1))
            if action == "disable":
                answers.append("1")
        code, out, err = self.resolve("codex", *flags, answers=[*answers, "y"])
        self.assertEqual(code, 0, out + err)
        self.assertEqual(
            self.shared(), {"demo": dict(OLD, disabled_for=["codex"]), "other": NEW, "mine": NEW}
        )
        self.assertEqual(
            sum(e.get("path") == str(self.env.config_dir / MCP_NAME) for e in self.last().entries),
            1,
        )
        self.undo()
        self.assertEqual((self.files(), self.ledger()), before)

    def test_switchless_no_op_keep_and_explicit_cancellation(self):
        self.source(text=None, servers={"demo": dict(OLD, tools=["claude"])})
        before = self.everything()
        out = self.act("claude", "disable", "2")
        self.assertIn("unchanged", out)
        self.assertEqual(self.everything(), before)
        self.act("claude", "disable", EOFError)
        self.assertEqual(self.everything(), before)

    def test_mixed_kinds_do_not_propagate_here(self):
        self.source(servers={"demo": OLD}, skills=("example",))
        before = self.files(), self.ledger()
        flags = []
        for kind, name in (
            (Kind.MCP, "demo"),
            (Kind.INSTRUCTIONS, "instructions"),
            (Kind.SKILLS, "example"),
        ):
            flags.extend(["--item", self.id("codex", name, kind)])
        answers = []
        for row in self.preview("codex", *flags)["choices"]:
            action = {"instructions": "apply-shared", "skills": "install", "mcp": "disable"}[
                row["kind"]
            ]
            answers.append(str(row["actions"].index(action) + 1))
            if action == "disable":
                answers.append("1")
        code, out, err = self.resolve("codex", *flags, answers=[*answers, "y"], spread=("all",))
        self.assertEqual(code, 0, out + err)
        self.assertIsNone(self.member("claude"))
        self.assertTrue(self.paths("claude").instructions.is_file())
        self.assertFalse(json.loads(self.member("codex"))["enabled"])
        self.undo()
        self.assertEqual((self.files(), self.ledger()), before)

    def test_recreated_member_and_native_restrictions(self):
        self.source(text=None, servers={"demo": dict(OLD, enabled=False)})
        self.own("claude", Kind.MCP, "demo")
        self.yes()
        self.write_servers("claude", {"demo": dict(OLD, args=[], type="stdio")})
        self.source(text=None, servers={"demo": OLD})
        before = self.member("claude"), self.ledger()
        self.act("claude", "disable", "1", "y")
        self.assertEqual((self.member("claude"), self.ledger()), before)
        self.undo()
        self.setUp()
        self.source(text=None, servers={"demo": OLD})
        self.sync()
        self.write_servers("codex", {"demo": dict(OLD, args=[], enabled_tools=["read"])})
        self.act("codex", "disable", "1", "y")
        self.assertEqual(
            json.loads(self.member("codex")),
            dict(OLD, args=[], enabled_tools=["read"], enabled=False),
        )

    def test_route_change_after_preview(self):
        self.source(text=None, servers={"demo": dict(OLD, tools=["codex"])}, off=["agy"])
        adapter = type(get_adapter("agy"))
        original = adapter.paths
        alias = self.root / "other.json"

        def paths(adapter, env, scope):
            return replace(original(adapter, env, scope), mcp=alias)

        def change():
            nonlocal alias
            alias = self.paths("codex").mcp
            return "y"

        before = self.files(), self.ledger(), self.operations()
        with mock.patch.object(adapter, "paths", paths):
            self.act("codex", "disable", "1", change, expect=4)
        self.assertEqual((self.files(), self.ledger(), self.operations()), before)

    def test_duplicate_native_switch_is_source_only(self):
        for tool, legacy in (("opencode", True), ("opencode", False), ("agy", False)):
            with self.subTest(tool=tool, legacy=legacy):
                self.setUp()
                self.source(text=None, servers={"demo": OLD})
                path = self.paths(tool).mcp
                if legacy:
                    path.write_bytes(b'{"mcp":{"other":{"type":"local","command":["demo"]}}}')
                self.sync()
                flag = b'"enabled":true,' if legacy else b'"disabled":false,'
                raw = path.read_bytes()
                start = raw.index(b"{", raw.index(b'"demo"')) + 1
                raw = raw[:start] + flag + b"/* keep */" + flag + raw[start:]
                raw = raw.rstrip()[:-1] + b",}"
                path.write_bytes(raw)
                before = self.files(), self.ledger()
                out = self.act(tool, "disable", "1", "y")
                self.assertIn("duplicate or ambiguous native switch", out)
                self.assertEqual(self.shared()["demo"]["disabled_for"], [tool])
                self.assertEqual(path.read_bytes(), raw)
                self.assertEqual(self.ledger(), before[1])
                self.undo()
                self.assertEqual((self.files(), self.ledger()), before)

    def test_cli_duplicates_anywhere_block_only_the_writer(self):
        self.source(text=None, servers={"demo": OLD})
        self.sync()
        path = self.paths("claude").mcp
        clean = path.read_bytes()
        for extra in (b'"note":1,"note":2,', b'"other":[{"note":1,"note":2}],'):
            path.write_bytes(b"{" + extra + clean[1:])
            before = self.everything(), list(self.cli.calls)
            row = self.inspect_policy("codex")
            blockers = row["policy"]["blockers"]
            self.assertIn("duplicate JSON keys", str(blockers["disable global (remove)"]))
            self.assertNotIn("disable global (keep)", blockers)
            self.assertNotIn("note", str(blockers))
            self.act("codex", "disable", "2", "1", "")
            self.assertEqual((self.everything(), self.cli.calls), before)
        path.write_bytes(clean)

        def inject():
            path.write_bytes(b'{"nested":{"a":1,"a":1},' + clean[1:])
            self.before = self.files(), self.ledger(), self.operations(), list(self.cli.calls)
            return "y"

        self.act("codex", "disable", "2", "1", inject, spread=("all",), expect=4)
        self.assertEqual(
            (self.files(), self.ledger(), self.operations(), self.cli.calls), self.before
        )

    def test_inactive_writer_with_untargeted_alias(self):
        servers = {"demo": dict(OLD, tools=["codex", "claude"])}
        self.source(text=None, servers=servers)
        self.sync()
        self.source(text=None, servers=servers, off=["claude"])
        dest = self.paths("claude").mcp
        alias = self.root / "peer.json"
        alias.hardlink_to(dest)
        folder = self.root / "linked"
        fsops.create_dir_link(folder, dest.parent)
        adapter = type(get_adapter("agy"))
        original = adapter.paths
        peer = None

        def paths(adapter, env, scope):
            return replace(original(adapter, env, scope), mcp=peer)

        with mock.patch.object(adapter, "paths", paths):
            for peer in (dest, alias, folder / dest.name):
                row = self.inspect_policy("codex")
                self.assertIn(
                    "shared MCP storage", str(row["policy"]["blockers"]["disable global (remove)"])
                )
                self.assertIn("here", row["policy"]["scopes"]["disable"])
                self.assertNotIn("disable global (keep)", row["policy"]["blockers"])
            peer = self.root / "separate.json"
            before = self.files(), self.ledger(), self.operations()

            def redirect():
                nonlocal peer
                peer = dest
                return "y"

            self.act("codex", "disable", "2", "1", redirect, expect=4)
            self.assertEqual((self.files(), self.ledger(), self.operations()), before)
            peer = self.root / "separate.json"
            raw = dest.read_bytes()
            self.act("codex", "disable", "2", "1", "y")
            self.assertEqual(dest.read_bytes(), raw)
            self.assertFalse(self.shared()["demo"]["enabled"])

    def test_inactive_atomic_writer_splits_hardlink(self):
        servers = {"demo": dict(OLD, tools=["codex", "agy"])}
        self.source(text=None, servers=servers)
        self.sync()
        self.source(text=None, servers=servers, off=["agy"])
        peer = self.paths("claude").mcp
        peer.unlink(missing_ok=True)
        peer.hardlink_to(self.paths("agy").mcp)
        before = peer.read_bytes()
        self.act("codex", "disable", "2", "y")
        self.assertFalse(self.shared()["demo"]["enabled"])
        self.assertEqual(peer.read_bytes(), before)

    def withdrawn(self):
        self.source(text=None, servers={"demo": OLD, "other": NEW})
        self.sync()
        before = readable(self.files()), self.ledger()
        self.act("claude", "disable", "1", "y")
        self.assertIsNone(self.member("claude"))
        return before

    def assert_unsafe_undo(self, *args):
        before = self.files(), self.ledger(), self.operations(), list(self.cli.calls)
        for flags in ((), ("--force",)):
            code, out, err = self.run_command("undo", *args, *flags)
            self.assertEqual(code, 1, out + err)
            self.assertEqual(
                (self.files(), self.ledger(), self.operations(), self.cli.calls), before
            )

    def test_policy_undo_duplicate_and_interrupted_forward(self):
        from one_setup_all_agents.engine import journal

        for interrupted in (False, True):
            with self.subTest(interrupted=interrupted):
                self.setUp()
                before = self.withdrawn()
                args = ()
                if interrupted:
                    op = self.last()
                    op.set_status(journal.OPEN)
                    args = ("--recover", op.id)
                path = self.paths("claude").mcp
                clean = path.read_bytes()
                start = clean.index(b"{", clean.index(b'"other"')) + 1
                path.write_bytes(clean[:start] + b'"note":1,"note":2,' + clean[start:])
                self.assert_unsafe_undo(*args)
                path.write_bytes(clean)
                code, out, err = self.run_command("undo", *args)
                self.assertEqual(code, 0, out + err)
                self.assertEqual((readable(self.files()), self.ledger()), before)

    def test_policy_undo_shared_cli_storage(self):
        before = self.withdrawn()
        path = self.paths("claude").mcp
        alias = self.root / "peer.json"
        alias.hardlink_to(path)
        folder = self.root / "linked"
        fsops.create_dir_link(folder, path.parent)
        adapter = type(get_adapter("agy"))
        original = adapter.paths

        def paths(adapter, env, scope):
            return replace(original(adapter, env, scope), mcp=peer)

        with mock.patch.object(adapter, "paths", paths):
            for peer in (alias, path, folder / path.name):
                self.assert_unsafe_undo()
        fsops.remove_link(folder)
        alias.unlink()
        self.undo()
        self.assertEqual((readable(self.files()), self.ledger()), before)

    def test_policy_undo_late_duplicate_and_retry_recovery(self):
        from one_setup_all_agents.engine import journal, revert

        before = self.withdrawn()
        path = self.paths("claude").mcp
        clean = path.read_bytes()
        calls = list(self.cli.calls)
        restore = revert._revert_path_entry

        def late(*args, **kwargs):
            restore(*args, **kwargs)
            path.write_bytes(b'{"note":1,"note":2,' + clean[1:])

        with mock.patch.object(revert, "_revert_path_entry", late):
            code, out, err = self.run_command("undo")
        self.assertEqual(code, 1, out + err)
        self.assertEqual(self.cli.calls, calls)
        pending = journal.find_unfinished(self.state)
        self.assertTrue(pending)
        self.assert_unsafe_undo("--recover", pending[-1])
        path.write_bytes(clean)
        code, out, err = self.run_command("undo", "--recover", pending[-1])
        self.assertEqual(code, 0, out + err)
        self.assertEqual((readable(self.files()), self.ledger()), before)

    def test_policy_undo_peer_appears_after_preflight(self):
        from one_setup_all_agents.engine import journal, revert

        before = self.withdrawn()
        path = self.paths("claude").mcp
        clean = path.read_bytes()
        peer = self.root / "late.json"
        calls = list(self.cli.calls)
        adapter = type(get_adapter("agy"))
        original = adapter.paths
        restore = revert._revert_path_entry

        def paths(adapter, env, scope):
            return replace(original(adapter, env, scope), mcp=peer)

        def late(*args, **kwargs):
            restore(*args, **kwargs)
            peer.hardlink_to(path)

        with mock.patch.object(adapter, "paths", paths):
            with mock.patch.object(revert, "_revert_path_entry", late):
                code, out, err = self.run_command("undo", "--force")
            self.assertEqual(code, 1, out + err)
            self.assertEqual(self.cli.calls, calls)
            self.assertEqual(peer.read_bytes(), clean)
            pending = journal.find_unfinished(self.state)
            self.assert_unsafe_undo("--recover", pending[-1])
            peer.unlink()
            code, out, err = self.run_command("undo", "--recover", pending[-1])
            self.assertEqual(code, 0, out + err)
        self.assertEqual((readable(self.files()), self.ledger()), before)

    def test_policy_undo_storage_changes_during_inverse_save(self):
        from one_setup_all_agents.engine import journal

        for shared in (False, True):
            with self.subTest(shared=shared):
                self.setUp()
                before = self.withdrawn()
                path = self.paths("claude").mcp
                clean = path.read_bytes()
                unsafe = clean if shared else b'{"note":1,"note":2,' + clean[1:]
                peer = self.root / "late.json"
                calls = list(self.cli.calls)
                adapter = type(get_adapter("agy"))
                original = adapter.paths
                save = journal.Operation.save
                injected = False

                def paths(adapter, env, scope):
                    return replace(original(adapter, env, scope), mcp=peer)

                def late(op):
                    nonlocal injected
                    save(op)
                    if not injected and any(e.get("inverse_started") for e in op.entries):
                        injected = True
                        if shared:
                            peer.hardlink_to(path)
                        else:
                            path.write_bytes(unsafe)

                with mock.patch.object(adapter, "paths", paths):
                    with mock.patch.object(journal.Operation, "save", late):
                        flags = ("--force",) if shared else ()
                        code, out, err = self.run_command("undo", *flags)
                    self.assertTrue(injected)
                    self.assertEqual(code, 1, out + err)
                    self.assertNotIn("Install the program", out + err)
                    self.assertEqual(self.cli.calls, calls)
                    self.assertEqual(path.read_bytes(), unsafe)
                    pending = journal.find_unfinished(self.state)
                    self.assertTrue(pending)
                    for entry in self.last().entries:
                        self.assertNotIn("inverse_started", entry)
                    if shared:
                        self.assertEqual(peer.read_bytes(), clean)
                        peer.unlink()
                    else:
                        path.write_bytes(clean)
                    code, out, err = self.run_command("undo", "--recover", pending[-1])
                    self.assertEqual(code, 0, out + err)
                self.assertEqual((readable(self.files()), self.ledger()), before)
