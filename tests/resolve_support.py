"""Runs `all-agents resolve` in a temporary home with the four real tools, for its tests.

Not collected as tests itself. The answers of the person are given as a list.
"""

from __future__ import annotations

import io
import json
import re
from itertools import takewhile

import _bootstrap  # noqa: F401  (adds src/ to sys.path)
from one_setup_all_agents import adapters
from one_setup_all_agents._core import jsonc
from one_setup_all_agents.cli import main
from one_setup_all_agents.config_source import MCP_NAME, entry_fields, load_source
from one_setup_all_agents.context import CommandContext
from one_setup_all_agents.detect import ProbeResult
from one_setup_all_agents.drift.model import item_id
from one_setup_all_agents.drift.resolve import SPREAD_QUESTION
from one_setup_all_agents.engine import journal
from one_setup_all_agents.model import ItemRef, Kind, Scope
from status_support import TOOLS
from test_baselines import BaselineCase

KEEP, OLD, NEW = {"command": "keep"}, {"command": "old"}, {"command": "new"}
#: A made-up token, built here so that no file holds one.
SECRET = "ghp_" + "Ab1" * 12


class ResolveCase(BaselineCase):
    """`answers` are what the person types: a string, an exception to raise, or a function that does
    something first and returns the string. The question about other tools is answered from
    `spread`, one of the same for each time it is asked."""

    def resolve(
        self, tool: str, *flags: str, answers=(), spread=("",)
    ) -> tuple[int, str, str]:
        """A run in a terminal. The answers must be exactly as many as the command asks for; the
        question about other tools is not one of them, and `spread` of it need not be asked."""
        out, err = io.StringIO(), io.StringIO()
        left, scopes, seen, asked = list(answers), list(spread), [0], []

        def read_line(prompt: str) -> str:
            shown, seen[0] = out.getvalue()[seen[0] :], len(out.getvalue())
            out.write(prompt)
            if SPREAD_QUESTION in shown:
                asked.append(shown)
                if len(asked) > len(spread) + len(TOOLS):
                    raise AssertionError(f"the same question again and again: {shown}")
                answer = scopes.pop(0) if len(scopes) > 1 else scopes[0]
            elif not left:
                raise AssertionError(f"one question too many: {out.getvalue()}")
            else:
                answer = left.pop(0)
            if callable(answer) and not isinstance(answer, type):
                answer = answer()
            if isinstance(answer, type):
                raise answer
            out.write(answer + "\n")
            return answer

        context = CommandContext(
            env=self.env,
            read_line=read_line,
            run_cli=self.cli,
            probe=lambda _argv, _environ, _timeout: ProbeResult(0, "1.2.3\n", ""),
            is_interactive=True,
            out=out,
            err=err,
        )
        code = main(["resolve", "--tool", tool, *flags], context=context)
        self.assertEqual(left, [], out.getvalue() + err.getvalue())
        return code, out.getvalue(), err.getvalue()

    def settle(self, tool: str, name: str, action: str, *more, expect: int = 0) -> str:
        """Choose `action` for one server by its name in the list, and confirm."""
        number = self.actions(tool, name).index(action) + 1
        code, out, err = self.resolve(
            tool, "--item", self.id(tool, name), answers=[str(number), *more, "y"]
        )
        self.assertEqual(code, expect, out + err)
        return out + err

    def id(self, tool: str, name: str, kind: Kind = Kind.MCP) -> str:
        return item_id(ItemRef(tool, kind, name))

    def preview(self, tool: str, *flags: str, expect: int = 0) -> dict:
        code, out, err = self.run_command("resolve", "--tool", tool, "--preview", "--json", *flags)
        self.assertEqual((code, err), (expect, ""), out)
        data = json.loads(out)
        self.assertEqual(data["schema"], 1)
        return data

    def choice(self, tool: str, name: str) -> dict:
        rows = [r for r in self.preview(tool)["choices"] if (r["kind"], r["name"]) == ("mcp", name)]
        self.assertEqual(len(rows), 1, rows)
        return rows[0]

    def actions(self, tool: str, name: str) -> list[str]:
        return self.choice(tool, name)["actions"]

    def reasons(self, tool: str, name: str, action: str | None) -> str:
        return " ".join(
            b["reason"]
            for b in self.preview(tool)["blockers"]
            if (b["name"], b["action"]) == (name, action)
        )

    # -- state ---------------------------------------------------------------------------------

    def shared(self) -> dict:
        """The servers of the shared config as they are written."""
        return jsonc.loads((self.env.config_dir / MCP_NAME).read_text("utf-8"))["servers"]

    def files(self) -> dict[str, tuple]:
        """Every file outside the state directory."""
        state = self.state.relative_to(self.root).as_posix()
        return {
            name: entry
            for name, entry in self.everything().items()
            if name != state and not name.startswith(state + "/")
        }

    def ledger(self) -> tuple[dict, dict]:
        """Who wrote what, and the versions that were recorded."""
        return dict(journal.tables(self.state)[journal.OWNED]), self.baselines()

    def undo(self) -> None:
        code, out, err = self.run_command("undo")
        self.assertEqual(code, 0, out + err)


def readable(files: dict) -> dict:
    """The file that a tool's own CLI writes is compared by content: undo runs the CLI again, which
    does not promise the same bytes (docs/decisions/0011)."""
    return {
        name: ("json", json.loads(entry[1])) if name.endswith(".claude.json") else entry
        for name, entry in files.items()
    }


def sides_on_screen(shown: str, name: str, heading: str) -> tuple | None:
    """The stored entry before and after the run, as the preview of `name` shows it. None: the
    preview says of no change there."""
    text = shown.split("This is what will happen:")[-1].split(f"\nMCP server {name}: ")[-1]
    text = text.split("\n\n")[0]
    if f"  change in {heading}:\n" not in text:
        return None
    text = text.split(f"  change in {heading}:\n")[1]
    lines = [x[4:] for x in takewhile(lambda x: x.startswith("  | "), text.split("\n"))][3:]
    sides = ("\n".join(x[1:] for x in lines if x[0] in f" {mark}") for mark in "-+")
    return tuple(json.loads(side) if side else None for side in sides)


def leaves(entry: object, path: tuple = ()) -> dict[tuple, object]:
    """Every value of a stored entry by its place, empty objects and lists included."""
    if isinstance(entry, (dict, list)) and entry:
        pairs = enumerate(entry) if isinstance(entry, list) else enumerate(entry.items())
        found = {}
        for number, item in pairs:
            key, value = item if isinstance(entry, dict) else ("", item)
            found.update(leaves(value, (*path, (number, key))))
        return found
    return {path: entry}


def _is_masked(text: object, value: object) -> bool:
    """Is `text` the `value` with a mask for some of it?"""
    parts = re.split(r"\*\*\*(?: \(\d+\))?", text) if isinstance(text, str) else []
    around = ".+".join(map(re.escape, parts))
    return len(parts) > 1 and re.fullmatch(around, str(value), re.DOTALL) is not None


def untold(shown: object, real: object) -> list[tuple]:
    """The places of `real` that `shown` does not have, or has with something else than the value or
    a mask."""
    if real is None or shown is None:
        return [] if real is shown else [("entry",)]
    there, wanted = leaves(shown), leaves(real)
    if [[n for n, _key in path] for path in there] != [[n for n, _k in path] for path in wanted]:
        return [("shape",)]
    problems = []
    for (path, text), (place, value) in zip(there.items(), wanted.items(), strict=True):
        same = all(a == b or a.startswith("***") for (_, a), (_, b) in zip(path, place, strict=True))
        if not same or not (text == value or _is_masked(text, value)):
            problems.append(place)
    return problems


class ActionCase(ResolveCase):
    def raw(self, tool: str, name: str):
        return adapters.get_adapter(tool).raw_member(self.env, Scope.GLOBAL, Kind.MCP, name)

    def record(self, tool: str, name: str) -> tuple:
        return tuple(table.get((tool, "mcp", name)) for table in self.ledger())

    def shared_entry(self, name: str) -> dict | None:
        """The shared server with what it says; a default that is written out says nothing."""
        servers = load_source(self.env.config_dir, list(TOOLS)).servers
        return dict(sorted(entry_fields(servers[name]).items())) if name in servers else None

    def commands(self, tool: str) -> dict[str, str]:
        found = adapters.get_adapter(tool).read_mcp(self.env, Scope.GLOBAL)
        return {name: server.command for name, server in found.items()}

    def in_each_tool(self, check) -> None:
        for tool in TOOLS:
            with self.subTest(tool=tool):
                self.setUp()  # a new home
                check(tool)

    def assert_told(self, shown: str, name: str, heading: str, before, after) -> None:
        """The preview has the whole entry before and after, and every change in it is visible."""
        sides = sides_on_screen(shown, name, heading)
        if before == after:
            self.assertIn(sides, (None,), "the preview says of a change that did not happen")
            return
        self.assertIsNotNone(sides, "the preview hides the change")
        self.assertEqual((untold(sides[0], before), untold(sides[1], after)), ([], []), shown)
        (old, new), (was, now) = map(leaves, sides), map(leaves, (before, after))
        kept = {p for p in was.keys() & now.keys() if was[p] != now[p]}
        for path, place in zip(old, was, strict=True):
            if place in kept and path in new:
                self.assertNotEqual(old[path], new[path], f"the change of {place} is not visible")

    def act(self, tool: str, name: str, action: str, *more: str) -> str:
        """Settle one server, and check everything that is the same for every action."""
        files, ledger = self.files(), self.ledger()
        member, entry = self.raw(tool, name), self.shared_entry(name)
        shown = self.settle(tool, name, action, *more)
        label = adapters.get_adapter(tool).label
        stored = [raw and json.loads(raw) for raw in (member, self.raw(tool, name))]
        self.assert_told(shown, name, label, *stored)
        self.assert_told(shown, name, "shared config", entry, self.shared_entry(name))
        self.assertNotIn((tool, "mcp", name), self.rows(), "the two sides are still different")
        own = {str(self.paths(tool).mcp.relative_to(self.root)).replace("\\", "/")}
        changed = {k for k in files | self.files() if files.get(k) != self.files().get(k)}
        self.assertLessEqual(changed, own | {f"config/{MCP_NAME}"}, "another file was written")
        others = [
            {k: v for k, v in table.items() if k != (tool, "mcp", name)}
            for table in (*ledger, *self.ledger())
        ]
        self.assertEqual(others[:2], others[2:], "the record of another item changed")
        after = self.raw(tool, name), self.shared().get(name), self.record(tool, name)
        count = len(self.operations())
        code, out, err = self.run_command("sync", "--yes", "--tool", tool, "--only", "mcp")
        self.assertEqual(code, 0, out + err)
        self.assertEqual(self.raw(tool, name), after[0], "the next `sync` changed it again")
        self.assertEqual(self.shared().get(name), after[1])
        self.assertEqual(self.record(tool, name), after[2])
        for _ in range(len(self.operations()) - count):  # it may do something for another server
            self.undo()
        self.undo()
        self.assertEqual(readable(self.files()), readable(files))
        self.assertEqual(self.ledger(), ledger)
        return shown
