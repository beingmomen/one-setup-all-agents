"""Exercise the read-only child with fixture launcher envelopes, never real host settings."""

import json
import os
import subprocess
import sys
from dataclasses import replace
from unittest.mock import patch

import _bootstrap
from adapter_contract import snapshot
from one_setup_all_agents import reader
from one_setup_all_agents.config_source import (
    MCP_NAME,
    SOURCE_CONFIG_NAME,
    SourceError,
    load_source,
)
from one_setup_all_agents.drift.session import _notice
from one_setup_all_agents.engine import journal
from status_support import TOOLS, StatusCase

START = {"hook_event_name": "SessionStart", "source": "startup"}
EVENTS = {
    "claude": START,
    "codex": START,
    "opencode": {"event": "tui.start"},
    "agy": {"conversationId": "demo", "rootConversationId": "demo"},
}


class SessionTests(StatusCase):
    def setUp(self):
        super().setUp()
        self.env = replace(self.env, environ={"CLAUDE_CODE_ENTRYPOINT": "cli"})
        self.config = self.env.config_dir / SOURCE_CONFIG_NAME
        self.source()
        self.config.write_text(
            self.config.read_text().replace("enabled = true", "enabled = true\ndrift_warning = true")
        )

    def args(self, tool):
        return [
            "--host", tool, "--config-dir", str(self.env.config_dir),
            "--state-dir", str(self.env.state_dir),
        ]

    def envelope(self, tool):
        return dict(terminal=True, interactive=True, root=True, event=EVENTS[tool])

    def test_one_host_one_line_and_no_writes(self):
        before = snapshot(self.root)
        for tool in TOOLS:
            with self.subTest(tool=tool), patch.object(reader, "read_tool", wraps=reader.read_tool) as read:
                line = _notice(self.args(tool), self.envelope(tool), self.env)
                read.assert_called_once()
                self.assertEqual(read.call_args.args[0].id, tool)
                message = "all-agents: settings differ. Run 'all-agents status --details'."
                if tool == "opencode":
                    self.assertEqual(line, message)
                else:
                    field = "errorMessage" if tool == "agy" else "systemMessage"
                    self.assertEqual(json.loads(line), {field: message})
        self.assertEqual(snapshot(self.root), before)

    def test_silence_before_state_reads(self):
        with patch("one_setup_all_agents.drift.session._message", side_effect=AssertionError):
            for tool in TOOLS:
                for key in ("terminal", "interactive", "root"):
                    for value in (False, None, "yes", 1):
                        data = self.envelope(tool)
                        data[key] = value
                        self.assertFalse(_notice(self.args(tool), data, self.env))
                self.assertFalse(_notice(self.args(tool), EVENTS[tool], self.env))
            for tool, event in (
                ("codex", dict(START, source="fork")),
                ("claude", dict(START, agent_id="child")),
                ("opencode", {"event": "session.created"}),
                ("agy", dict(EVENTS["agy"], conversationId="child")),
                ("agy", {}),
            ):
                data = dict(self.envelope(tool), event=event)
                self.assertFalse(_notice(self.args(tool), data, self.env))
            for entry in ("claude-desktop", "sdk-cli", ""):
                env = replace(self.env, environ={"CLAUDE_CODE_ENTRYPOINT": entry})
                self.assertFalse(_notice(self.args("claude"), self.envelope("claude"), env))

    def test_native_context_before_state_reads(self):
        from one_setup_all_agents.drift import terminal

        for tool in ("codex", "claude", "agy"):
            args = [*self.args(tool), "--native"]
            with patch.object(terminal, "foreground", return_value=False), patch.object(
                reader, "read_tool", side_effect=AssertionError
            ):
                self.assertFalse(_notice(args, EVENTS[tool], self.env))
            with patch.object(terminal, "native_event", return_value=True):
                self.assertTrue(_notice(args, EVENTS[tool], self.env))
        for key in ("agent_id", "parent_id", "headless"):
            self.assertFalse(terminal.native_event({key: True}))
        self.assertFalse(terminal.native_event({"interactive": False}))

    def test_public_loader_still_rejects_unshipped_setting(self):
        with self.assertRaises(SourceError):
            load_source(self.env.config_dir, TOOLS)

    @patch("one_setup_all_agents.config_source.VERIFIED_TERMINALS", {("codex", "linux")})
    def test_public_loader_accepts_only_boolean_opt_in(self):
        self.assertTrue(load_source(self.env.config_dir, TOOLS).tools["codex"].drift_warning)
        self.config.write_text(self.config.read_text().replace("drift_warning = true", "drift_warning = 1"))
        with self.assertRaises(SourceError):
            load_source(self.env.config_dir, TOOLS)

    def test_invalid_source_requires_current_opt_in(self):
        (self.env.config_dir / MCP_NAME).write_text("invalid private-value")
        line = _notice(self.args("codex"), self.envelope("codex"), self.env)
        self.assertIn("source config invalid", line)
        self.assertNotIn("private-value", line)
        self.source()
        (self.env.config_dir / MCP_NAME).write_text("invalid private-value")
        self.assertFalse(_notice(self.args("codex"), self.envelope("codex"), self.env))

    def test_recovery_precedes_drift_only_for_affected_host(self):
        journal.begin(self.env.state_dir, "demo", affected=[("codex", "mcp")])
        before = snapshot(self.root)
        line = _notice(self.args("codex"), self.envelope("codex"), self.env)
        self.assertIn("unfinished operation", line)
        self.assertNotIn(str(self.root), line)
        other = _notice(self.args("opencode"), self.envelope("opencode"), self.env)
        self.assertIn("settings differ", other)
        self.assertEqual(snapshot(self.root), before)

    def test_unknown_scope_is_silent(self):
        journal.begin(self.env.state_dir, "demo")
        self.assertFalse(_notice(self.args("codex"), self.envelope("codex"), self.env))

    def test_no_drift_and_only_local_settings(self):
        self.source(text=None)
        self.config.write_text(self.config.read_text().replace(
            "[tools.codex]", "[tools.codex]\ndrift_warning = true"
        ))
        args, data = self.args("codex"), self.envelope("codex")
        self.assertFalse(_notice(args, data, self.env))
        self.paths("codex").instructions.write_text("private-value")
        line = _notice(args, data, self.env)
        self.assertIn("only in this tool", line)
        self.assertNotIn("private-value", line)

    def child(self, raw, *options, **extra):
        # Use the checkout even on machines without an editable install.
        env = {k: os.environ[k] for k in ("SystemRoot", "PATH") if k in os.environ}
        env.update(HOME=str(self.env.home), USERPROFILE=str(self.env.home), **extra)
        result = subprocess.run(
            [sys.executable, "-I", "-B", "-c",
             f"import sys; sys.path.insert(0, {str(_bootstrap.SRC)!r}); "
             "from one_setup_all_agents.cli import main; sys.exit(main())",
             "_session-start", *self.args("codex"), *options],
            input=raw, capture_output=True, env=env, cwd=self.root, timeout=10,
        )
        self.assertEqual((result.returncode, result.stderr), (0, b""))
        return result.stdout

    def test_child_isolated_repeatable_and_fail_open(self):
        (self.root / "json.py").write_text("raise RuntimeError('planted')")
        raw = json.dumps(self.envelope("codex")).encode()
        before = snapshot(self.root)
        out = self.child(raw)
        self.assertIn(b"systemMessage", out)
        self.assertEqual(out, self.child(raw))
        self.assertEqual(snapshot(self.root), before)
        self.assertFalse(self.child(raw, ALL_AGENTS_NO_DRIFT_WARNING="1"))
        self.assertFalse(self.child(raw, "--env", "UNKNOWN=/demo"))
        self.assertFalse(self.child(raw, "--env"))
        self.assertFalse(self.child(b"{"))
        self.assertFalse(self.child(b" " * 65537))
        self.assertFalse(self.child(raw, ALL_AGENTS_HOOK_TIMEOUT_MS="invalid"))
