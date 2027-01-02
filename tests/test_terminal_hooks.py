"""Integration tests over disposable homes. No host program or real settings are needed."""

import json
import sys
from unittest.mock import patch

import _bootstrap  # noqa: F401
from one_setup_all_agents import config_source
from one_setup_all_agents.adapters import _hooks
from one_setup_all_agents.commands import _launcher
from one_setup_all_agents.config_source import SOURCE_CONFIG_NAME
from one_setup_all_agents.drift.session import _notice
from one_setup_all_agents.engine import journal
from resolve_support import ResolveCase
from status_support import TOOLS
from test_session_start import START


class TerminalTests(ResolveCase):
    def enable(self, *tools):
        file = self.env.config_dir / SOURCE_CONFIG_NAME
        text = file.read_text()
        for tool in tools:
            text = text.replace(f"[tools.{tool}]", f"[tools.{tool}]\ndrift_warning = true")
        file.write_text(text)

    def notice(self):
        args = [
            "--host",
            "codex",
            "--config-dir",
            str(self.env.config_dir),
            "--state-dir",
            str(self.env.state_dir),
        ]
        data = dict(event=START, terminal=True, interactive=True, root=True)
        return _notice(args, data, self.env)

    def test_defer_rechecks_both_sides_and_undo(self):
        self.verified_fixture()
        self.source(text=None, servers={"demo": {"command": "version-one"}})
        self.enable("codex")
        self.assertTrue(self.notice())
        flags = ("--item", "demo", "--defer")
        code, out, err = self.resolve("codex", *flags, "--preview")
        self.assertEqual(code, 0, out + err)
        self.assertTrue(self.notice())
        before = self.status()
        code, out, err = self.resolve("codex", *flags, answers=["y"])
        self.assertEqual(code, 0, out + err)
        self.assertFalse(self.notice())
        after = self.status()
        self.assertEqual(after[1].pop("undoable_operations"), before[1].pop("undoable_operations") + 1)
        self.assertEqual(after, before)
        self.assertNotIn("version-one", str(journal.tables(self.state)))
        local = self.write_servers("codex", {"demo": {"command": "different"}})
        self.assertTrue(self.notice())
        local.unlink()
        self.assertFalse(self.notice())
        self.source(text=None, servers={"demo": {"command": "version-two"}})
        self.enable("codex")
        self.assertTrue(self.notice())
        self.source(text=None, servers={"demo": {"command": "version-one"}})
        self.enable("codex")
        self.assertFalse(self.notice())
        self.undo()
        self.assertTrue(self.notice())

    def test_unverified_channel_installs_nothing(self):
        self.enterContext(patch.object(config_source, "VERIFIED_TERMINALS", {("demo", "linux")}))
        self.source(text=None)
        self.enable(*TOOLS)
        before = self.everything()
        code, out, err = self.run_command("sync", "--only", "hooks", "--yes")
        self.assertEqual(code, 3, out + err)
        self.assertIn("verification", out)
        self.assertEqual(before, self.everything())

    def verified_fixture(self):
        self.enterContext(
            patch.object(config_source, "VERIFIED_TERMINALS", {(t, self.env.platform) for t in TOOLS})
        )
        self.enterContext(
            patch.object(_launcher, "_probe", return_value=(sys.executable, "-I", "-B"))
        )

    def test_all_hosts_sync_remove_and_undo(self):
        self.verified_fixture()
        self.source(text=None)
        self.enable(*TOOLS)
        home = self.env.home
        files = [
            home / ".claude/settings.json",
            home / ".codex/hooks.json",
            home / ".gemini/config/hooks.json",
        ]
        plugin = home / ".config/opencode/plugins" / _hooks.KEY / "tui.ts"
        foreign = {"example": {"enabled": True}}
        for file in files:
            file.write_text(json.dumps(foreign))
        before = self.everything()
        self.run_command("sync", "--dry-run", "--only", "hooks")
        self.assertEqual(self.everything(), before)
        self.yes("--only", "hooks")
        installed = {p: p.read_bytes() for p in [*files, plugin]}
        for tool in TOOLS:
            self.assertIn((tool, "hooks", _hooks.KEY), journal.tables(self.state)["owned"])
        for data in installed.values():
            self.assertEqual(data.count(b"_session-start"), 1)
        ops = self.operations()
        self.yes("--only", "hooks")
        self.assertEqual(self.operations(), ops)
        self.source(text=None)
        self.yes("--only", "hooks")
        self.assertFalse(plugin.exists())
        for file in files:
            self.assertEqual(json.loads(file.read_bytes()), foreign)
        self.undo()
        self.assertEqual({p: p.read_bytes() for p in installed}, installed)
        self.undo()
        self.assertFalse(plugin.exists())
        for file in files:
            self.assertEqual(file.read_text(), json.dumps(foreign))

    def test_ordinary_sync_and_kind_filter(self):
        self.verified_fixture()
        self.source(text=None)
        self.enable("codex")
        path = self.env.home / ".codex/hooks.json"
        self.yes("--only", "mcp")
        self.assertFalse(path.exists())
        self.sync()
        self.assertTrue(path.is_file())
        self.assertEqual(self.status()[0], 0)
        self.source(text=None)
        self.sync()
        self.assertEqual(json.loads(path.read_bytes()), {})

    def test_never_claim_a_foreign_definition_or_remove_an_edit(self):
        self.verified_fixture()
        self.source(text=None)
        self.enable("codex")
        self.yes("--only", "hooks")
        file = self.env.home / ".codex/hooks.json"
        installed = file.read_bytes()
        self.undo()
        file.write_bytes(installed)
        self.yes("--only", "hooks", expect=3)
        self.assertEqual(file.read_bytes(), installed)
        file.unlink()
        self.yes("--only", "hooks")
        changed = installed.replace(b"_session-start", b"other-command")
        file.write_bytes(changed)
        self.source(text=None)
        self.yes("--only", "hooks", expect=3)
        self.assertEqual(file.read_bytes(), changed)

    def test_defer_batch_confirmation_and_stale_selection(self):
        self.source(text=None, servers={"one": {"command": "first"}, "two": {"command": "second"}})
        flags = ("--item", "one", "--item", "two", "--defer")
        code, out, err = self.resolve("codex", *flags, "--preview", "--json")
        self.assertEqual(code, 0, err)
        self.assertEqual(len(json.loads(out)["changes"]), 2)
        self.resolve("codex", *flags, answers=["n"])
        self.assertNotIn("deferred", journal.read_ledger(self.state))

        def change():
            self.user_server("codex", "one")
            return "y"

        code, out, err = self.resolve("codex", *flags, answers=[change])
        self.assertNotEqual(code, 0, out + err)
        self.assertNotIn("deferred", journal.read_ledger(self.state))
        code, out, err = self.resolve("codex", *flags, answers=["y"])
        self.assertEqual(code, 0, out + err)
        self.assertEqual(len(journal.tables(self.state)["deferred"]), 2)
        self.resolve("codex", *flags, answers=["y"])
        self.undo()
        self.assertNotIn("deferred", journal.read_ledger(self.state))

    def test_foreign_hooks_and_trust_are_preserved(self):
        self.verified_fixture()
        self.source(text=None)
        self.enable("codex")
        path = self.env.home / ".codex/hooks.json"
        trust = self.env.home / ".codex/config.toml"
        trust.write_bytes(b"# untouched trust settings")
        other = {"hooks": [{"type": "command", "command": "example"}]}
        foreign = {"hooks": {"SessionStart": [other], "Stop": [other]}}
        path.write_text(json.dumps(foreign))
        self.yes("--only", "hooks")
        self.assertEqual(json.loads(path.read_bytes())["hooks"]["SessionStart"][0], other)
        self.source(text=None)
        self.yes("--only", "hooks")
        self.assertEqual(json.loads(path.read_bytes()), foreign)
        self.assertEqual(trust.read_bytes(), b"# untouched trust settings")

    def test_reject_ephemeral_probe_and_ambiguous_settings(self):
        with self.assertRaises(ValueError):
            _launcher._probe(str(self.root / "archive-v0/demo/bin/python"), str(self.root))
        self.verified_fixture()
        self.source(text=None)
        self.enable("claude")
        path = self.env.home / ".claude/settings.json"
        for raw in (b"invalid", b'{"hooks": {}, "hooks": {}}', b'{"hooks":null}'):
            path.write_bytes(raw)
            self.yes("--only", "hooks", expect=3)
            self.assertEqual(path.read_bytes(), raw)

    def test_edited_plugin_is_not_retired(self):
        self.verified_fixture()
        self.source(text=None)
        self.enable("opencode")
        self.yes("--only", "hooks")
        plugin = self.env.home / ".config/opencode/plugins" / _hooks.KEY / "tui.ts"
        plugin.write_bytes(b"// user edit")
        self.source(text=None)
        self.yes("--only", "hooks", expect=3)
        self.assertEqual(plugin.read_bytes(), b"// user edit")
