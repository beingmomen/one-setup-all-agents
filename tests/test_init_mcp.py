"""Tests for MCP servers import in `all-agents init` (Phase 4 M04-T2.2)."""

from __future__ import annotations

import io
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import _bootstrap  # noqa: F401  (adds src/ to sys.path)
from engine_support import FakeRunner, make_env
from one_setup_all_agents.adapters import all_adapters
from one_setup_all_agents.adapters.base import ToolAdapter
from one_setup_all_agents.cli import build_parser
from one_setup_all_agents.commands import init
from one_setup_all_agents.config_source import desired_all, load_source
from one_setup_all_agents.context import CommandContext
from one_setup_all_agents.engine import journal
from one_setup_all_agents.engine.plan import build_plan
from one_setup_all_agents.engine.revert import revert_operation
from one_setup_all_agents.importer import (
    McpProposal,
    propose_mcp,
)
from one_setup_all_agents.model import (
    Detection,
    EditFile,
    Kind,
    McpServer,
    Paths,
    Scope,
)
from one_setup_all_agents.reader import ToolReading

PLANTED_TOKEN = "sk-placeholder-test-secret-token-xyz"


class InitMcpTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.home = self.root / "home"
        self.home.mkdir()
        self.env = make_env(self.root)
        self.out = io.StringIO()
        self.err = io.StringIO()

    def tearDown(self):
        self.tmp.cleanup()

    def _ctx(self, is_interactive: bool = False, read_line=lambda prompt: "") -> CommandContext:
        return CommandContext(
            env=self.env,
            read_line=read_line,
            is_interactive=is_interactive,
            out=self.out,
            err=self.err,
        )

    def _dummy_adapter(self, tool_id: str, tool_label: str) -> ToolAdapter:
        return type(
            "DummyAdapter",
            (ToolAdapter,),
            {
                "id": tool_id,
                "label": tool_label,
                "capabilities": frozenset({Kind.MCP}),
                "detect": lambda self, env: Detection(
                    installed=True, tool=tool_id, label=tool_label
                ),
                "paths": lambda self, env, scope: Paths(),
                "read_instructions": lambda self, env, scope: None,
                "read_mcp": lambda self, env, scope: {},
                "read_skills": lambda self, env, scope: [],
                "plan_instructions": lambda self, env, scope, desired, owned: [],
                "plan_mcp": lambda self, env, scope, desired, owned: [],
                "plan_skills": lambda self, env, scope, desired, owned: [],
                "import_notes": lambda self, env, scope=Scope.GLOBAL: [],
            },
        )()

    def test_single_form_imported_and_adopted(self):
        a1 = self._dummy_adapter("tool-a", "Tool A")
        a2 = self._dummy_adapter("tool-b", "Tool B")
        s = McpServer("demo", command="cmd", args=("--test",))
        r1 = ToolReading("tool-a", "Tool A", None, {"demo": s}, (), ())
        r2 = ToolReading("tool-b", "Tool B", None, {"demo": s}, (), ())

        prop = propose_mcp([r1, r2], [a1, a2], self.env)
        self.assertIsInstance(prop, McpProposal)
        self.assertIn("demo", prop.servers)
        self.assertEqual(prop.servers["demo"].server, s)
        self.assertIsNone(prop.servers["demo"].tools)
        adopted_tools = [
            ref.tool for ref in prop.adopt if ref.kind is Kind.MCP and ref.key == "demo"
        ]
        self.assertEqual(sorted(adopted_tools), ["tool-a", "tool-b"])
        self.assertEqual(prop.messages, [])

    def test_majority_resolution(self):
        a1 = self._dummy_adapter("tool-a", "Tool A")
        a2 = self._dummy_adapter("tool-b", "Tool B")
        a3 = self._dummy_adapter("tool-c", "Tool C")
        s_major = McpServer("demo", command="cmd1")
        s_minor = McpServer("demo", command="cmd2")
        r1 = ToolReading("tool-a", "Tool A", None, {"demo": s_major}, (), ())
        r2 = ToolReading("tool-b", "Tool B", None, {"demo": s_major}, (), ())
        r3 = ToolReading("tool-c", "Tool C", None, {"demo": s_minor}, (), ())

        prop = propose_mcp([r1, r2, r3], [a1, a2, a3], self.env)
        self.assertEqual(prop.servers["demo"].server.command, "cmd1")
        self.assertTrue(any("differs between tools: demo" in m for m in prop.messages))
        adopted_tools = [
            ref.tool for ref in prop.adopt if ref.kind is Kind.MCP and ref.key == "demo"
        ]
        self.assertEqual(sorted(adopted_tools), ["tool-a", "tool-b"])

    def test_tie_with_and_without_from_tool(self):
        adapters = all_adapters()
        adapter_first = adapters[0]
        adapter_second = adapters[1]
        s1 = McpServer("demo", command="first_cmd")
        s2 = McpServer("demo", command="second_cmd")
        r1 = ToolReading(adapter_first.id, adapter_first.label, None, {"demo": s1}, (), ())
        r2 = ToolReading(adapter_second.id, adapter_second.label, None, {"demo": s2}, (), ())

        # Tie without from_tool -> registry order selects first
        prop_no_from = propose_mcp([r1, r2], [adapter_first, adapter_second], self.env)
        self.assertEqual(prop_no_from.servers["demo"].server.command, "first_cmd")

        # Tie with from_tool -> selects second
        prop_with_from = propose_mcp(
            [r1, r2],
            [adapter_first, adapter_second],
            self.env,
            from_tool=adapter_second.id,
        )
        self.assertEqual(prop_with_from.servers["demo"].server.command, "second_cmd")

    def test_tools_selector_when_present_in_subset_of_tools(self):
        a1 = self._dummy_adapter("tool-a", "Tool A")
        a2 = self._dummy_adapter("tool-b", "Tool B")
        a3 = self._dummy_adapter("tool-c", "Tool C")
        s = McpServer("demo", command="cmd")
        r1 = ToolReading("tool-a", "Tool A", None, {"demo": s}, (), ())
        r2 = ToolReading("tool-b", "Tool B", None, {"demo": s}, (), ())
        r3 = ToolReading("tool-c", "Tool C", None, {}, (), ())

        prop = propose_mcp([r1, r2, r3], [a1, a2, a3], self.env)
        self.assertEqual(prop.servers["demo"].tools, ("tool-a", "tool-b"))

    def test_timeout_filled_from_another_tool(self):
        a1 = self._dummy_adapter("tool-a", "Tool A")
        a2 = self._dummy_adapter("tool-b", "Tool B")
        s1 = McpServer("demo", command="cmd", startup_timeout_sec=None)
        s2 = McpServer("demo", command="cmd", startup_timeout_sec=45)
        r1 = ToolReading("tool-a", "Tool A", None, {"demo": s1}, (), ())
        r2 = ToolReading("tool-b", "Tool B", None, {"demo": s2}, (), ())

        prop = propose_mcp([r1, r2], [a1, a2], self.env)
        self.assertEqual(prop.servers["demo"].server.startup_timeout_sec, 45)

    def test_opencode_v1_entry_is_adopted_when_only_the_timeout_differs(self):
        adapters = {a.id: a for a in all_adapters()}
        opencode = adapters["opencode"]
        path = opencode.paths(self.env, Scope.GLOBAL).mcp
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            '{"mcp": {"demo": {"type": "local", "command": ["cmd"]}}}\n', encoding="utf-8"
        )
        current = opencode.read_mcp(self.env, Scope.GLOBAL)
        self.assertIsNone(current["demo"].startup_timeout_sec)
        timed = McpServer("demo", command="cmd", startup_timeout_sec=45)
        readings = [
            ToolReading("codex", "Codex", None, {"demo": timed}, (), ()),
            ToolReading("opencode", "OpenCode", None, current, (), ()),
        ]

        prop = propose_mcp(readings, [adapters["codex"], opencode], self.env)
        self.assertEqual(prop.servers["demo"].server.startup_timeout_sec, 45)
        adopted = sorted(ref.tool for ref in prop.adopt if ref.key == "demo")
        self.assertEqual(adopted, ["codex", "opencode"])

    def test_disabled_import(self):
        a1 = self._dummy_adapter("tool-a", "Tool A")
        s = McpServer("demo", command="cmd", enabled=False)
        r1 = ToolReading("tool-a", "Tool A", None, {"demo": s}, (), ())

        prop = propose_mcp([r1], [a1], self.env)
        self.assertFalse(prop.servers["demo"].server.enabled)
        self.assertEqual(prop.servers["demo"].disabled_for, ())

    def test_secret_literal_env_value_note_present_and_value_absent(self):
        adapter = all_adapters()[0]
        paths = adapter.paths(self.env, Scope.GLOBAL)
        self.assertIsNotNone(paths.mcp)
        paths.mcp.parent.mkdir(parents=True, exist_ok=True)
        # Format for open_code adapter (first in registry)
        paths.mcp.write_text(
            f'{{"mcp": {{"test-srv": {{"type": "local", "command": ["echo"], "environment": {{"MY_SECRET": "{PLANTED_TOKEN}"}}}}}}}}',
            encoding="utf-8",
        )

        detections = [
            Detection(
                installed=True, tool=adapter.id, label=adapter.label, binary=Path("/bin/adapter")
            )
        ]
        ctx = self._ctx()
        with patch("one_setup_all_agents.commands.init.detect_all", return_value=detections):
            parser = build_parser()
            args = parser.parse_args(["init", "--yes"])
            code = init.run(args, ctx)
        self.assertEqual(code, 0)

        # 1. Output checks
        out = ctx.out.getvalue()
        err = ctx.err.getvalue()
        self.assertNotIn(PLANTED_TOKEN, out)
        self.assertNotIn(PLANTED_TOKEN, err)
        self.assertIn("MY_SECRET", err)

        # 2. Source file check
        mcp_source = self.env.config_dir / "mcp.jsonc"
        if mcp_source.exists():
            content = mcp_source.read_text(encoding="utf-8")
            self.assertNotIn(PLANTED_TOKEN, content)
            self.assertIn("MY_SECRET", content)

        # 3. Journal checks
        ops = journal.list_operations(self.env.state_dir)
        self.assertEqual(len(ops), 1)
        journal_text = (journal.journal_path(self.env.state_dir, ops[0]["id"])).read_text(
            encoding="utf-8"
        )
        self.assertNotIn(PLANTED_TOKEN, journal_text)

    def test_unreadable_mcp_file_in_one_tool_does_not_block_others(self):
        a_good = all_adapters()[0]
        a_bad = all_adapters()[1]
        p_good = a_good.paths(self.env, Scope.GLOBAL)
        p_bad = a_bad.paths(self.env, Scope.GLOBAL)
        p_good.mcp.parent.mkdir(parents=True, exist_ok=True)
        p_bad.mcp.parent.mkdir(parents=True, exist_ok=True)

        p_good.mcp.write_text(
            '{"mcp": {"good-srv": {"type": "local", "command": ["echo"]}}}', encoding="utf-8"
        )
        p_bad.mcp.write_text("NOT VALID JSON {{{", encoding="utf-8")

        detections = [
            Detection(installed=True, tool=a_good.id, label=a_good.label, binary=Path("/bin/good")),
            Detection(installed=True, tool=a_bad.id, label=a_bad.label, binary=Path("/bin/bad")),
        ]

        ctx = self._ctx()
        with patch("one_setup_all_agents.commands.init.detect_all", return_value=detections):
            parser = build_parser()
            args = parser.parse_args(["init", "--yes"])
            code = init.run(args, ctx)
        self.assertEqual(code, 0)
        self.assertIn("problem reading", ctx.err.getvalue())
        mcp_file = self.env.config_dir / "mcp.jsonc"
        self.assertTrue(mcp_file.exists())
        self.assertIn("good-srv", mcp_file.read_text(encoding="utf-8"))

    def test_adoption_only_for_equal_entries(self):
        a1 = self._dummy_adapter("tool-a", "Tool A")
        a2 = self._dummy_adapter("tool-b", "Tool B")
        s1 = McpServer("srv", command="cmd1")
        s2 = McpServer("srv", command="cmd2")
        r1 = ToolReading("tool-a", "Tool A", None, {"srv": s1}, (), ())
        r2 = ToolReading("tool-b", "Tool B", None, {"srv": s2}, (), ())

        prop = propose_mcp([r1, r2], [a1, a2], self.env, from_tool="tool-a")
        self.assertEqual(prop.servers["srv"].server.command, "cmd1")
        adopted = [ref.tool for ref in prop.adopt if ref.kind is Kind.MCP and ref.key == "srv"]
        self.assertEqual(adopted, ["tool-a"])

    def test_idempotence_build_plan_empty_for_adopted_pairs(self):
        adapter = all_adapters()[0]
        paths = adapter.paths(self.env, Scope.GLOBAL)
        paths.mcp.parent.mkdir(parents=True, exist_ok=True)
        paths.mcp.write_text(
            '{"mcp": {"demo": {"type": "local", "command": ["run"]}}}', encoding="utf-8"
        )

        detections = [
            Detection(
                installed=True, tool=adapter.id, label=adapter.label, binary=Path("/bin/adapter")
            )
        ]
        ctx = self._ctx()
        with patch("one_setup_all_agents.commands.init.detect_all", return_value=detections):
            parser = build_parser()
            args = parser.parse_args(["init", "--yes"])
            code = init.run(args, ctx)
        self.assertEqual(code, 0)

        source = load_source(self.env.config_dir, [adapter.id])
        desired = desired_all(source, [adapter.id])
        plan = build_plan(self.env, [adapter], desired)
        mcp_ops = [
            op
            for op in plan.executable
            if getattr(op, "claims", None) and any(c.kind is Kind.MCP for c in op.claims)
        ]
        self.assertEqual(
            mcp_ops, [], "no MCP op should be planned for already equal adopted server"
        )

    def test_undo_init_operation_removes_source_and_ownership(self):
        adapter = all_adapters()[0]
        paths = adapter.paths(self.env, Scope.GLOBAL)
        paths.mcp.parent.mkdir(parents=True, exist_ok=True)
        paths.mcp.write_text(
            '{"mcp": {"demo": {"type": "local", "command": ["run"]}}}', encoding="utf-8"
        )

        detections = [
            Detection(
                installed=True, tool=adapter.id, label=adapter.label, binary=Path("/bin/adapter")
            )
        ]
        ctx = self._ctx()
        with patch("one_setup_all_agents.commands.init.detect_all", return_value=detections):
            parser = build_parser()
            args = parser.parse_args(["init", "--yes"])
            code = init.run(args, ctx)
        self.assertEqual(code, 0)

        ops = journal.list_operations(self.env.state_dir)
        self.assertEqual(len(ops), 1)
        op_id = ops[0]["id"]

        # Ledger has demo owned
        owned = journal.owned_items(self.env.state_dir)
        self.assertTrue(any(item[1] == "mcp" and item[2] == "demo" for item in owned))

        # Revert init
        report = revert_operation(self.env, op_id, run_cli=FakeRunner())
        self.assertEqual(report.op_id, op_id)

        # Source files created by init are removed/restored
        self.assertFalse((self.env.config_dir / "mcp.jsonc").exists())
        self.assertFalse((self.env.config_dir / "config.toml").exists())

        # Ownership is cleared
        owned_after = journal.owned_items(self.env.state_dir)
        self.assertFalse(any(item[1] == "mcp" and item[2] == "demo" for item in owned_after))

    def test_adoption_with_dropped_secret_opencode_literal_env_not_edited_on_sync(self):
        opencode_adapter = [a for a in all_adapters() if a.id == "opencode"][0]
        paths = opencode_adapter.paths(self.env, Scope.GLOBAL)
        paths.mcp.parent.mkdir(parents=True, exist_ok=True)
        paths.mcp.write_text(
            '{"mcp": {"servers": {"secret_srv": {"type": "local", "command": ["run"], "environment": {"SECRET_TOKEN": "sk-12345678901234567890123456"}}}}}',
            encoding="utf-8",
        )
        paths.instructions.parent.mkdir(parents=True, exist_ok=True)
        paths.instructions.write_text("# Instructions\n", encoding="utf-8")

        detections = [
            Detection(
                installed=True,
                tool="opencode",
                label="OpenCode",
                binary=Path("/bin/opencode"),
            )
        ]
        ctx = self._ctx()
        with patch("one_setup_all_agents.commands.init.detect_all", return_value=detections):
            parser = build_parser()
            args = parser.parse_args(["init", "--yes"])
            code = init.run(args, ctx)
        self.assertEqual(code, 0)

        # After init --yes, sync --dry-run must propose NO edit of that server
        source = load_source(self.env.config_dir, ["opencode"])
        desired = desired_all(source, ["opencode"])
        plan = build_plan(self.env, [opencode_adapter], desired)
        edit_ops = [
            op for op in plan.executable if isinstance(op, EditFile) and op.path == paths.mcp
        ]
        self.assertEqual(edit_ops, [])

    def test_antigravity_import_notes_notes_only_literal_header_values_not_env_references(self):
        import json

        agy = [a for a in all_adapters() if a.id == "agy"][0]
        paths = agy.paths(self.env, Scope.GLOBAL)
        paths.mcp.parent.mkdir(parents=True, exist_ok=True)
        content = {
            "mcpServers": {
                "srv1": {
                    "serverUrl": "https://example.com",
                    "headers": {
                        "X-Token": "${MY_TOKEN}",
                        "Authorization": "Bearer literal-secret",
                    },
                }
            }
        }
        paths.mcp.write_text(json.dumps(content), encoding="utf-8")
        notes = agy.import_notes(self.env, Scope.GLOBAL)
        note_headers = [n.name for n in notes if n.field == "header"]
        self.assertIn("Authorization", note_headers)
        self.assertNotIn("X-Token", note_headers)

    def test_header_advice_names_header_and_advises_env_var_reference(self):
        adapter = all_adapters()[0]
        from one_setup_all_agents.importer import propose_mcp
        from one_setup_all_agents.model import ImportNote

        reading = ToolReading(adapter.id, adapter.label, None, {}, (), ())
        with patch.object(
            adapter,
            "import_notes",
            return_value=[
                ImportNote(tool=adapter.id, server="srv1", field="header", name="Authorization")
            ],
        ):
            proposal = propose_mcp([reading], {adapter.id: adapter}, self.env)
            header_msgs = [m for m in proposal.messages if "Authorization" in m]
            self.assertTrue(len(header_msgs) > 0)
            for msg in header_msgs:
                self.assertNotIn("variable named Authorization", msg)
                self.assertIn("environment variable", msg)

    def test_a_server_whose_name_is_a_credential_is_not_imported_or_shown(self):
        adapter = all_adapters()[0]
        from one_setup_all_agents.model import ImportNote

        name = "a1b2c3d4e5f6g7h8i9j0k1l2m3n4o5p6"
        server = McpServer(name, command="c")
        reading = ToolReading(adapter.id, adapter.label, None, {name: server}, (), ())
        note = ImportNote(tool=adapter.id, server=name, field="env", name="X")
        self.assertEqual(note.server, "***")  # a note never carries the name raw
        with patch.object(adapter, "import_notes", return_value=[note]):
            proposal = propose_mcp([reading], {adapter.id: adapter}, self.env)
        self.assertEqual(proposal.servers, {})
        texts = proposal.messages + [c for cs in proposal.notes.values() for c in cs]
        self.assertTrue(texts)
        self.assertTrue(all(name not in t for t in texts + list(proposal.notes)))

    def test_a_server_really_named_like_the_mask_keeps_its_notes(self):
        adapter = all_adapters()[0]
        from one_setup_all_agents.model import ImportNote

        server = McpServer("***", command="c")
        reading = ToolReading(adapter.id, adapter.label, None, {"***": server}, (), ())
        note = ImportNote(tool=adapter.id, server="***", field="header", name="X-Demo")
        self.assertFalse(note.server_hidden)
        with patch.object(adapter, "import_notes", return_value=[note]):
            proposal = propose_mcp([reading], {adapter.id: adapter}, self.env)
        self.assertTrue(any("X-Demo" in m for m in proposal.messages))

    def test_an_entry_named_by_position_is_not_offered_as_a_variable_name(self):
        adapter = all_adapters()[0]
        from one_setup_all_agents.model import ImportNote

        reading = ToolReading(adapter.id, adapter.label, None, {}, (), ())
        note = ImportNote(tool=adapter.id, server="srv1", field="env", name="env_vars[2]")
        with patch.object(adapter, "import_notes", return_value=[note]):
            proposal = propose_mcp([reading], {adapter.id: adapter}, self.env)
        texts = proposal.messages + [c for cs in proposal.notes.values() for c in cs]
        self.assertTrue(texts)
        self.assertTrue(all("variable named env_vars" not in t for t in texts))
        self.assertTrue(all("check that entry" in t for t in texts))

    def test_a_header_name_that_looks_like_a_secret_is_masked_in_messages_and_notes(self):
        adapter = all_adapters()[0]
        from one_setup_all_agents.model import ImportNote

        key = "ghp_" + "c3" * 12
        reading = ToolReading(adapter.id, adapter.label, None, {}, (), ())
        note = ImportNote(tool=adapter.id, server="srv1", field="header", name=key)
        with patch.object(adapter, "import_notes", return_value=[note]):
            proposal = propose_mcp([reading], {adapter.id: adapter}, self.env)
        texts = proposal.messages + [c for cs in proposal.notes.values() for c in cs]
        texts += [n.name for n in proposal.import_notes]
        self.assertTrue(texts)
        self.assertTrue(all(key not in t for t in texts))


if __name__ == "__main__":
    unittest.main()
