"""A temporary home with the four real tools, for the `status` tests of docs/decisions/0024.

Not collected as tests itself. Nothing touches the real home, and no program is started: the only
CLI a plan can call is `FakeClaudeCli`.
"""

from __future__ import annotations

import io
import json
import shutil
import tempfile
import unittest
from pathlib import Path

import _bootstrap  # noqa: F401  (adds src/ to sys.path)
from adapter_contract import snapshot
from claude_support import contract_namespace
from one_setup_all_agents import adapters
from one_setup_all_agents.cli import main
from one_setup_all_agents.config_source import (
    INSTRUCTIONS_NAME,
    MCP_NAME,
    SKILLS_DIRNAME,
    SOURCE_CONFIG_NAME,
    ToolSettings,
    render_source_config,
)
from one_setup_all_agents.context import CommandContext
from one_setup_all_agents.detect import ProbeResult
from one_setup_all_agents.engine import fsops, journal
from one_setup_all_agents.model import INSTRUCTIONS_KEY, Env, Kind, Scope

TOOLS = ("agy", "claude", "codex", "opencode")
TEXT = "# Demo instructions\n"


def toml(value: object) -> str:
    """A value of a TOML file; an object becomes an inline table."""
    if isinstance(value, dict):
        return f"{{ {', '.join(f'{json.dumps(k)} = {toml(v)}' for k, v in value.items())} }}"
    return json.dumps(value)


class StatusCase(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp(prefix="osaa-status-")).resolve()
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        hooks = contract_namespace()
        self.env: Env = hooks["make_env"](None, self.root)
        self.cli = hooks["make_cli"](None, self.env)
        self.env.config_dir.mkdir(parents=True)
        for folder in (".claude", ".codex", ".config/opencode", ".gemini/config"):
            (self.env.home / folder).mkdir(parents=True)

    # -- the shared config ---------------------------------------------------------------------

    def source(self, *, text=TEXT, servers=None, skills=(), exclude=None, off=()) -> None:
        """Write the whole shared config. `exclude`: tool id -> skill names; `off`: disabled."""
        config = self.env.config_dir
        settings = {
            tool: ToolSettings(tool not in off, tuple((exclude or {}).get(tool, ())))
            for tool in TOOLS
        }
        (config / SOURCE_CONFIG_NAME).write_text(render_source_config(settings), "utf-8")
        (config / INSTRUCTIONS_NAME).unlink(missing_ok=True)
        if text is not None:
            (config / INSTRUCTIONS_NAME).write_bytes(text.encode("utf-8"))
        document = {"version": 1, "servers": servers or {}}
        (config / MCP_NAME).write_text(json.dumps(document), "utf-8")
        shutil.rmtree(config / SKILLS_DIRNAME, ignore_errors=True)
        for name in skills:
            self.skill(config / SKILLS_DIRNAME / name)

    @staticmethod
    def skill(folder: Path) -> Path:
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "SKILL.md").write_text(f"---\nname: {folder.name}\n---\nDemo.\n", "utf-8")
        return folder

    def link_to_nowhere(self, link: Path) -> None:
        """A directory link (a junction on Windows) whose target folder is gone."""
        target = self.root / "gone-target"
        target.mkdir()
        link.parent.mkdir(parents=True, exist_ok=True)
        fsops.create_dir_link(link, target)
        target.rmdir()

    # -- the tools -----------------------------------------------------------------------------

    def paths(self, tool: str):
        return adapters.get_adapter(tool).paths(self.env, Scope.GLOBAL)

    def write_servers(self, tool: str, servers: dict[str, object]) -> Path:
        """The tool's own MCP file with exactly these stored entries."""
        path = self.paths(tool).mcp
        path.parent.mkdir(parents=True, exist_ok=True)
        if tool == "codex":
            lines = []
            for name, entry in servers.items():
                lines.append(f"[mcp_servers.{json.dumps(name)}]")
                lines += [f"{key} = {toml(value)}" for key, value in entry.items()]
            path.write_text("\n".join(lines) + "\n", "utf-8")
        else:
            document = {"mcp": {"servers": servers}} if tool == "opencode" else {
                "mcpServers": servers
            }
            path.write_text(json.dumps(document), "utf-8")
        return path

    def user_server(self, tool: str, name: str, command: str = "user-cmd") -> None:
        entry = {"command": command}
        if tool == "opencode":
            entry = {"type": "local", "command": [command]}
        self.write_servers(tool, {name: entry})

    def break_mcp(self, tool: str) -> None:
        self.paths(tool).mcp.write_bytes(b"[broken" if tool == "codex" else b"{broken")

    def disown(self, tool: str, kind: Kind) -> None:
        journal.set_owned(self.env.state_dir, tool, kind.value, set())

    def own(self, tool: str, kind: Kind, *keys: str) -> None:
        self.env.state_dir.mkdir(parents=True, exist_ok=True)
        journal.set_owned(self.env.state_dir, tool, kind.value, set(keys))

    # -- the commands --------------------------------------------------------------------------

    def run_command(self, *argv: str) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        context = CommandContext(
            env=self.env,
            read_line=lambda _prompt: "",
            run_cli=self.cli,
            probe=lambda _argv, _environ, _timeout: ProbeResult(0, "1.2.3\n", ""),
            is_interactive=False,
            out=out,
            err=err,
        )
        return main(list(argv), context=context), out.getvalue(), err.getvalue()

    def sync(self, expect: int = 0) -> None:
        code, out, err = self.run_command("sync", "--yes")
        self.assertEqual(code, expect, out + err)

    def status(self, *flags: str) -> tuple[int, dict]:
        code, out, err = self.run_command("status", "--json", *flags)
        self.assertEqual(err, "")
        data = json.loads(out)
        self.assert_exit_is_explained(code, data)
        return code, data

    def assert_exit_is_explained(self, code: int, data: dict) -> None:
        """The one exit rule of 0024, checked on every status these tests run."""
        if code == 1:
            return
        attention = [
            row
            for row in data["changes"]
            if row["sync_action"] != "none" or row["blockers"] or row["state"] == "unreadable"
        ]
        expected = 2 if attention or data["unfinished_operations"] else 0
        self.assertEqual(code, expected, data["changes"])

    def rows(self, *flags: str) -> dict[tuple, dict]:
        """`(tool, kind, name)` -> row."""
        _code, data = self.status(*flags)
        rows = {(r["tool"], r["kind"], r["name"]): r for r in data["changes"]}
        self.assertEqual(len(rows), len(data["changes"]), "two rows for one item")
        return rows

    def everything(self) -> dict[str, tuple]:
        """Every byte under the temporary root: the home, the shared config and the state."""
        return snapshot(self.root)


__all__ = ["INSTRUCTIONS_KEY", "TEXT", "TOOLS", "StatusCase"]
