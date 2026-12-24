"""`all-agents resolve` for instructions (docs/decisions/0026): what each action writes, what it
refuses, and what a person sees before it. All four tools, in a temporary home."""

from __future__ import annotations

import codecs
import os
import random
import shutil
import string
import unittest
from dataclasses import replace
from pathlib import Path
from unittest import mock

import _bootstrap  # noqa: F401  (adds src/ to sys.path)
from one_setup_all_agents import adapters
from one_setup_all_agents.commands import _decide
from one_setup_all_agents.config_source import INSTRUCTIONS_NAME, MCP_NAME, SOURCE_CONFIG_NAME
from one_setup_all_agents.drift import preview, resolve, source_edit
from one_setup_all_agents.drift.model import State
from one_setup_all_agents.drift.resolve import Choice, Refused, SecretWarning
from one_setup_all_agents.engine import apply as engine_apply
from one_setup_all_agents.engine import backup, fsops
from one_setup_all_agents.model import Conflict, EditFile, ItemRef, Kind, Scope
from resolve_support import OLD, ActionCase, readable
from status_support import TEXT, TOOLS

MINE = b"# Mine\nBe brief.\n"
PART = "Only here.\n"
BOM = codecs.BOM_UTF8
#: A made-up token that looks generated, built here so that no file holds one.
SECRET = "ghp_" + "".join(random.Random(17).choices(string.ascii_letters + string.digits, k=36))
#: A value that only the name in front of it gives away; `mask` leaves it as it is.
NAMED = "".join(random.Random(18).choices(string.ascii_letters + string.digits, k=30))
#: Flagged by the mask, and not random enough to be refused.
HINT = "password=hunter2abc"
ITEM = ("instructions", "instructions")


def normalized(raw: bytes) -> str:
    return resolve.normalized(raw, "demo.md")[0]


def next_tool(tool: str) -> str:
    """Another tool than `tool`: each one is the other one once."""
    return TOOLS[(TOOLS.index(tool) + 1) % len(TOOLS)]


def _text_ref(tool: str) -> ItemRef:
    return ItemRef(tool, Kind.INSTRUCTIONS, "instructions")


def core(text: str, appendix: str | None) -> str:
    return resolve.shared_core(text, appendix, file="demo.md", tool="claude", label="Demo")


class TextTests(unittest.TestCase):
    """The pure parts: the form of the shared config, and the cut of the part for one tool."""

    def test_the_form_of_the_shared_config(self):
        for raw in (b"a\nb\n", BOM + b"a\r\nb\r\n", b"a\nb", b"a\nb\n\n\n", b"a\r\nb\r\n\r\n"):
            with self.subTest(raw=raw):
                self.assertEqual(normalized(raw), "a\nb\n")

    def test_what_changes_is_said_in_words(self):
        def words(raw: bytes) -> list[str]:
            return list(resolve.normalized(raw, "F")[1])

        crlf, bom = resolve.CRLF.format(file="F"), resolve.BOM.format(file="F")
        more, fewer = (t.format(file="F") for t in (resolve.ADD_NEWLINE, resolve.DROP_NEWLINES))
        for raw, expected in (
            (b"a\n", []),
            (b"a\r\n", [crlf]),
            (BOM + b"a\n", [bom]),
            (b"a", [more]),
            (b"a\n\n", [fewer]),
            (b"a\r\n\r\n", [crlf, fewer]),
        ):
            with self.subTest(raw=raw):
                self.assertEqual(words(raw), expected)

    def test_what_cannot_be_taken(self):
        for raw, expected in (
            (b"a\xff\n", resolve.NOT_UTF8),
            (b"a\rb\n", resolve.LONE_CR),
            (b"a\r", resolve.LONE_CR),
            (b"a\r\r\n", resolve.LONE_CR),
            (b"", resolve.EMPTY),
            (BOM + b" \r\n\t\n", resolve.EMPTY),
        ):
            with self.subTest(raw=raw), self.assertRaises(Refused) as raised:
                normalized(raw)
            self.assertEqual(str(raised.exception), expected.format(file="demo.md"))

    def test_the_part_of_one_tool_is_cut_off_when_it_is_exactly_there(self):
        self.assertEqual(core("a\n\nOnly here.\n", PART), "a\n")
        self.assertEqual(core("a\n\nOnly here.\n", "Only here.\n\n\n"), "a\n")
        self.assertEqual(core("Only here.\n", None), "Only here.\n")
        self.assertEqual(core("a\n", " \n"), "a\n")

    def test_the_part_of_one_tool_that_does_not_fit(self):
        mismatch, only = resolve.APPENDIX_MISMATCH, resolve.ONLY_APPENDIX
        for text, expected in (
            ("a\n\nOnly herE.\n", mismatch),
            ("a\nOnly here.\n", mismatch),  # the blank line is missing
            ("aOnly here.\n", mismatch),
            ("a\n\n\nOnly here.\n", mismatch),  # one line break too many
            ("a\n\nOnly here.\nmore\n", mismatch),
            ("Only here.\n", only),
            ("\nOnly here.\n", only),
            (" \n\nOnly here.\n", only),
        ):
            with self.subTest(text=text), self.assertRaises(Refused) as raised:
                core(text, PART)
            names = {"file": "demo.md", "label": "Demo", "appendix": "instructions.claude.md"}
            self.assertEqual(str(raised.exception), expected.format(**names))


class ScreenTests(unittest.TestCase):
    def change(self, old: bytes | None, new: bytes) -> tuple:
        return preview.text_change(old, new, ("now", "after"), str, "F")

    def test_lines_that_look_the_same_when_masked_are_told_apart(self):
        diff, _words = self.change(b"password=one1x\n", b"password=two2x\n")
        removed, added = (line for line in diff[3:])
        self.assertEqual((removed[0], added[0]), ("-", "+"))
        self.assertNotEqual(removed[1:], added[1:])
        self.assertNotIn("one1x", "".join(diff))
        self.assertNotIn("two2x", "".join(diff))

    def test_a_change_that_no_line_shows_is_said(self):
        hidden = self.change(b"a\xff\n", "a\ufffd\n".encode())
        self.assertEqual(hidden, ((), (preview.HIDDEN_VALUE,)))
        self.assertEqual(self.change(b"a\n", b"a\n"), ((), ()))
        self.assertEqual(self.change(b"a\r\n", b"a\n"), ((), (resolve.CRLF.format(file="F"),)))

    def test_a_long_list_of_warnings_is_counted(self):
        warnings = [SecretWarning("F", number, "x") for number in range(1, 24)]
        lines = preview.warning_lines(warnings)
        self.assertEqual(lines[0], resolve.SECRET_WARNING)
        self.assertEqual(lines[20:], ["  F line 20: x", "  ... and 3 more line(s)"])
        self.assertEqual(preview.warning_lines([]), [])


class InstructionsCase(ActionCase):
    def file(self, tool: str):
        return self.paths(tool).instructions

    def write(self, tool: str, data: bytes) -> None:
        self.file(tool).parent.mkdir(parents=True, exist_ok=True)
        self.file(tool).write_bytes(data)

    def shared_bytes(self) -> bytes | None:
        path = self.env.config_dir / INSTRUCTIONS_NAME
        return path.read_bytes() if path.exists() else None

    def appendix(self, tool: str, text: str = PART) -> None:
        (self.env.config_dir / resolve.appendix_name(tool)).write_text(text, "utf-8")

    def label(self, tool: str) -> str:
        return adapters.get_adapter(tool).label

    def item(self, tool: str) -> str:
        return self.id(tool, "instructions", Kind.INSTRUCTIONS)

    def text_row(self, tool: str) -> dict:
        rows = [r for r in self.preview(tool)["choices"] if r["kind"] == "instructions"]
        self.assertEqual(len(rows), 1, rows)
        return rows[0]

    def offered(self, tool: str) -> list[str]:
        return self.text_row(tool)["actions"]

    def why(self, tool: str, action: str | None) -> str:
        return " ".join(
            b["reason"]
            for b in self.preview(tool)["blockers"]
            if (b["kind"], b["action"]) == ("instructions", action)
        )

    def choose(self, tool: str, action: str, *more, expect: int = 0) -> str:
        """Choose `action` for the instructions of `tool`, and confirm."""
        number = self.offered(tool).index(action) + 1
        code, out, err = self.resolve(
            tool, "--item", self.item(tool), answers=[str(number), *(more or ["y"])]
        )
        self.assertEqual(code, expect, out + err)
        return out + err

    def assert_settled(self, tool: str) -> None:
        """`status` is clean for it, and the next `sync` does nothing for it."""
        self.assertNotIn((tool, *ITEM), self.rows())
        before = self.file(tool).read_bytes(), self.ledger()
        count = len(self.operations())
        code, out, err = self.run_command(
            "sync", "--yes", "--tool", tool, "--only", "instructions"
        )
        self.assertEqual(code, 0, out + err)
        self.assertEqual((self.file(tool).read_bytes(), self.ledger()), before)
        self.assertEqual(len(self.operations()), count, out)
        for table in self.ledger():
            self.assertIn((tool, *ITEM), table)

    def assert_undone(self, before: tuple) -> None:
        self.undo()
        self.assertEqual((readable(self.files()), self.ledger()), (readable(before[0]), before[1]))

    def assert_refused(self, tool: str, action: str, reason: str) -> None:
        """Not offered, explained, exit 3 when named, and nothing written."""
        before = self.files(), self.ledger()
        self.assertNotIn(action, self.offered(tool))
        self.assertIn(reason, self.why(tool, action))
        if self.offered(tool) == ["skip"]:
            self.preview(tool, "--item", self.item(tool), expect=3)
            code, out, err = self.resolve(tool, "--item", self.item(tool))
            self.assertEqual(code, 3, out + err)
            self.assertIn(f"{action} is not possible: ", out)
        self.assertEqual((self.files(), self.ledger()), before)


class ImportTests(InstructionsCase):
    def test_import_each_tool(self):
        def check(tool):
            self.source(text=None)
            self.write(tool, MINE)
            before = self.files(), self.ledger()
            self.assertEqual(self.offered(tool), ["import", "skip"])
            shown = self.choose(tool, "import")
            label = self.label(tool)
            self.assertIn("import: make it the shared instructions, for all tools", shown)
            self.assertIn(
                f"the instructions of {label} become the shared instructions. {label} itself is "
                "not changed.",
                shown,
            )
            self.assertIn("From now on all-agents looks after it", shown)
            self.assertIn("  | +Be brief.", shown)
            self.assertEqual((self.shared_bytes(), self.file(tool).read_bytes()), (MINE, MINE))
            changed = {k for k, v in self.files().items() if before[0].get(k) != v}
            self.assertEqual(changed, {f"config/{INSTRUCTIONS_NAME}"})
            self.assert_settled(tool)
            self.assert_undone(before)

        self.in_each_tool(check)

    def test_import_crlf_rewrites_selected_tool_and_undo_restores_crlf(self):
        def check(tool):
            self.source(text=None)
            self.write(tool, b"# Mine\r\nBe brief.\r\n")
            before = self.files(), self.ledger()
            shown = self.choose(tool, "import")
            self.assertIn("change the line endings", shown.replace("the line", "change the line"))
            self.assertIn("from Windows (CRLF) to LF", shown)
            self.assertNotIn("itself is not changed", shown)
            self.assertEqual((self.shared_bytes(), self.file(tool).read_bytes()), (MINE, MINE))
            self.assert_settled(tool)
            self.assert_undone(before)

        self.in_each_tool(check)

    def test_import_bom_and_final_newlines(self):
        def check(tool):
            for raw, words in (
                (BOM + MINE, "the byte order mark at the start of"),
                (MINE.rstrip(b"\n"), "one line break is added at the end of"),
                (MINE + b"\n\n", "the empty lines at the end of"),
            ):
                with self.subTest(raw=raw):
                    self.setUp()
                    self.source(text=None)
                    self.write(tool, raw)
                    before = self.files(), self.ledger()
                    self.assertIn(words, self.choose(tool, "import"))
                    both = self.shared_bytes(), self.file(tool).read_bytes()
                    self.assertEqual(both, (MINE, MINE))
                    self.assert_settled(tool)
                    self.assert_undone(before)

        self.in_each_tool(check)

    def test_import_refuses_invalid_utf8_and_lone_cr(self):
        def check(tool):
            for raw, words in ((b"a\xff\n", "not UTF-8"), (b"a\rb\n", "carriage return alone")):
                with self.subTest(raw=raw):
                    self.setUp()
                    self.source(text=None)
                    self.write(tool, raw)
                    self.assert_refused(tool, "import", words)

        self.in_each_tool(check)

    def test_import_empty_refused(self):
        def check(tool):
            self.source(text=None)
            self.write(tool, b" \n\n")
            self.assert_refused(tool, "import", "is empty")

        self.in_each_tool(check)

    def test_appendix_cut_only_on_exact_suffix(self):
        def check(tool):
            self.source(text=None)
            self.appendix(tool)
            own = MINE + b"\n" + PART.encode()
            self.write(tool, own)
            shown = self.choose(tool, "import")
            self.assertIn(
                f"are the part for {self.label(tool)} (instructions.{tool}.md) and are not copied",
                shown,
            )
            self.assertIn("the last 1 line(s) of", shown)
            both = self.shared_bytes(), self.file(tool).read_bytes()
            self.assertEqual(both, (MINE, own))
            self.assert_settled(tool)
            for raw in (own.replace(b"here", b"herE"), MINE + PART.encode()):
                with self.subTest(raw=raw):
                    self.setUp()
                    self.source(text=None)
                    self.appendix(tool)
                    self.write(tool, raw)
                    self.assert_refused(tool, "import", "is not exactly the text of")
            self.setUp()
            self.source(text=None)
            self.appendix(tool, " \n")
            self.write(tool, own)
            self.choose(tool, "import")
            self.assertEqual(self.shared_bytes(), own)

        self.in_each_tool(check)

    def test_only_appendix_refused(self):
        def check(tool):
            self.source(text=None)
            self.appendix(tool)
            self.write(tool, PART.encode())
            self.assert_refused(tool, "import", "holds only the part for")

        self.in_each_tool(check)

    def test_the_size_limit_of_antigravity_holds_for_the_version_of_each_tool(self):
        def check(tool):
            self.source(text=None)
            if tool != "agy":
                shutil.rmtree(self.env.home / ".gemini")  # also when it is not installed
            self.write(tool, b"x" * 24_000 + b"\n")  # one byte too many
            self.assert_refused(tool, "import", "Antigravity could not hold")
            self.write(tool, b"x" * 23_999 + b"\n")
            self.assertIn("import", self.offered(tool))
            if tool != "agy":
                self.source(text=None, off=("agy",))
                self.write(tool, b"x" * 24_000 + b"\n")
                self.assertIn("import", self.offered(tool))  # a tool that is off has no say

        self.in_each_tool(check)

    def test_antigravity_plan_uses_instructions_refusal(self):
        agy = adapters.get_adapter("agy")
        with mock.patch.object(type(agy), "instructions_refusal", lambda *_a: "demo reason"):
            found = agy.plan_instructions(self.env, Scope.GLOBAL, "a\n", frozenset())
        self.assertEqual([op.reason for op in found if isinstance(op, Conflict)], ["demo reason"])

    def test_a_warning_of_the_loader_is_shown(self):
        self.source(text=None)
        self.write("codex", "safe \u202e text\n".encode())
        self.assertIn("\nwarning: ", self.choose("codex", "import"))


class GuardTests(InstructionsCase):
    """What no file of today can reach. Each is made to happen."""

    def test_a_shared_config_that_would_not_give_the_version_back(self):
        self.source(text=None)
        self.write("codex", MINE)
        real = _decide.desired_for

        def other(source, tool):
            return replace(real(source, tool), instructions="# Other\n")

        with mock.patch.object(_decide, "desired_for", other):
            self.assert_refused("codex", "import", _decide.NOT_EXACT)

    def test_import_when_there_are_shared_instructions_is_stale(self):
        self.source()
        self.write("codex", MINE)
        offered = {State.DIFFERENT: (Choice.IMPORT,)}
        with mock.patch.dict(resolve._TEXT_CHOICES, offered):
            data = self.preview("codex", expect=4)
        self.assertIn("the shared config changed", data["blockers"][0]["reason"])

    def test_a_step_for_a_file_that_is_equal_already(self):
        self.source(text=None)
        self.write("codex", MINE)
        step = EditFile(
            self.file("codex"), lambda old: old, "0" * 64, "demo", claims=(_text_ref("codex"),)
        )
        codex = type(adapters.get_adapter("codex"))
        with mock.patch.object(codex, "plan_instructions", lambda *_a: [step]):
            self.assert_refused("codex", "import", _decide.NOT_EXACT)


class SecretTests(InstructionsCase):
    def test_certain_secret_blocks_import_and_promote(self):
        def check(tool):
            raw = f"# Mine\ntoken: {SECRET}\n".encode()
            for text, action in ((None, "import"), (TEXT, "promote")):
                with self.subTest(action=action):
                    self.setUp()
                    self.source(text=text)
                    self.write(tool, raw)
                    self.assert_refused(tool, action, "looks like it holds a real secret")
                    self.assertIn("line 2 of", self.why(tool, action))
                    self.assertIn("(a key or token)", self.why(tool, action))
                    code, out, err = self.run_command("resolve", "--tool", tool, "--preview")
                    self.assertEqual(code, 0, err)
                    self.assertNotIn(SECRET, out + str(self.preview(tool)))

        self.in_each_tool(check)

    def test_warning_lines_shown_before_confirm(self):
        def check(tool):
            self.source(text=None)
            self.write(tool, f"# Mine\n{HINT}\n".encode())
            row = self.text_row(tool)
            self.assertEqual([w["line"] for w in row["secret_warnings"]], [2])
            self.assertEqual(sorted(row["secret_warnings"][0]), ["file", "line"])
            self.assertIn(self.file(tool).name, row["secret_warnings"][0]["file"])
            self.assertNotIn("hunter2abc", str(self.preview(tool)))
            shown = self.choose(tool, "import")
            self.assertNotIn("hunter2abc", shown)
            warning = shown.index(resolve.SECRET_WARNING)
            self.assertLess(warning, shown.index("Do this?"))
            self.assertIn(" line 2: password=***", shown[warning:])
            self.assertIn(HINT.encode(), self.shared_bytes())

        self.in_each_tool(check)


    def test_a_value_behind_another_line_separator_is_shown_nowhere(self):
        for mark in ("\u2028", "\x0c", "\x1e", "\x85"):
            with self.subTest(mark=ascii(mark)):
                self.setUp()
                self.source()
                self.write("claude", f"intro\ntoken:{mark}{NAMED}\n".encode())
                for command in (("status", "--details"), ("resolve", "--tool", "claude", "--preview")):
                    for form in ((), ("--json",)):
                        _code, out, err = self.run_command(*command, *form)
                        self.assertIn("token:", out, err)
                        self.assertNotIn(NAMED, out + err)

    def test_a_text_that_is_too_long_is_not_scanned(self):
        def check(tool):
            self.source()
            self.write(tool, b"x" * 24_000 + b"\n")
            with mock.patch.object(_decide, "scan_text", wraps=_decide.scan_text) as scan:
                self.assertIn("Antigravity could not hold", self.why(tool, "promote"))
            scan.assert_not_called()

        self.in_each_tool(check)


class SharedTests(InstructionsCase):
    def test_apply_shared_unowned_shows_every_removed_line_masked(self):
        def check(tool):
            self.source()
            raw = f"# Mine\nfirst\ntoken: {SECRET}\nclient_secret: {NAMED}\n{HINT}\nlast\n"
            raw = raw.encode()
            self.write(tool, raw)
            before = self.files(), self.ledger()
            self.assertEqual(self.offered(tool), ["apply-shared", "skip"])  # it holds a secret
            shown = self.choose(tool, "apply-shared")
            label = self.label(tool)
            self.assertIn(f"replace the instructions of {label} with the shared ones", shown)
            self.assertIn(f"the instructions of {label} are replaced by the shared ones.", shown)
            change = shown.split(f"  change in {label}:\n")[1]
            hidden = ("-token: ***", "-client_secret: ***", "-password=***")
            for line in ("-# Mine", "-first", *hidden, "-last"):
                self.assertIn(f"  | {line}", change)
            self.assertNotIn(SECRET, shown)
            self.assertNotIn(NAMED, shown)
            self.assertNotIn("hunter2abc", shown)
            self.assertNotIn("change in shared config", shown)
            self.assertEqual(self.file(tool).read_bytes(), TEXT.encode())
            self.assert_settled(tool)
            self.assert_undone(before)

        self.in_each_tool(check)

    def test_apply_shared_shared_only(self):
        def check(tool):
            self.source()
            before = self.files(), self.ledger()
            self.assertEqual(self.offered(tool), ["apply-shared", "skip"])
            label = self.label(tool)
            shown = self.choose(tool, "apply-shared")
            self.assertIn(f"apply-shared: write the shared instructions into {label}", shown)
            self.assertIn(f"{label} gets the shared instructions.", shown)
            self.assertIn("  | +# Demo instructions", shown)
            self.assertEqual(self.file(tool).read_bytes(), TEXT.encode())
            self.assert_settled(tool)
            self.assert_undone(before)

        self.in_each_tool(check)

    def test_promote_keeps_bom_and_crlf_of_shared_file(self):
        def check(tool):
            self.source(text=None)
            (self.env.config_dir / INSTRUCTIONS_NAME).write_bytes(BOM + b"# Old\r\n")
            self.write(tool, MINE)
            before = self.files(), self.ledger()
            self.assertEqual(self.offered(tool), ["apply-shared", "promote", "skip"])
            shown = self.choose(tool, "promote")
            label = self.label(tool)
            self.assertIn(f"make the version of {label} the shared instructions", shown)
            self.assertIn(f"the instructions of {label} replace the shared ones.", shown)
            self.assertIn("  | -# Old", shown)
            self.assertEqual(self.shared_bytes(), BOM + b"# Mine\r\nBe brief.\r\n")
            self.assertEqual(self.file(tool).read_bytes(), MINE)
            self.assert_settled(tool)
            self.assert_undone(before)

        self.in_each_tool(check)

    def test_promote_mixed_endings_of_shared_file_refused(self):
        def check(tool):
            self.source(text="a\r\nb\n")
            self.write(tool, MINE)
            self.assert_refused(tool, "promote", "two kinds of line endings")
            self.assertIn("apply-shared", self.offered(tool))

        self.in_each_tool(check)

    def test_import_of_a_file_with_mixed_endings_writes_one_kind(self):
        def check(tool):
            self.source(text=None)
            self.write(tool, b"# Mine\r\nBe brief.\n")
            before = self.files(), self.ledger()
            self.assertIn("from Windows (CRLF) to LF", self.choose(tool, "import"))
            self.assertEqual((self.shared_bytes(), self.file(tool).read_bytes()), (MINE, MINE))
            self.assert_settled(tool)
            self.assert_undone(before)

        self.in_each_tool(check)

    def test_instructions_link_out_of_source_root_refused(self):
        self.source()
        self.write("codex", MINE)
        real, outside = source_edit.resolve_target, self.root / "outside.md"
        outside.write_text(TEXT, "utf-8")

        def leads_out(path):
            return outside if path.name == INSTRUCTIONS_NAME else real(path)

        with mock.patch.object(source_edit, "resolve_target", leads_out):
            self.assert_refused("codex", "promote", "leads out of the shared config")
            self.assertIn("apply-shared", self.offered("codex"))

    def test_codex_override_blocks(self):
        for text, mine, action in (
            (None, MINE, "import"),
            (None, b"# Mine\r\n", "import"),
            (TEXT, MINE, "promote"),
            (TEXT, MINE, "apply-shared"),
        ):
            with self.subTest(action=action, mine=mine):
                self.setUp()
                self.source(text=text)
                self.write("codex", mine)
                (self.file("codex").parent / "AGENTS.override.md").write_text("x\n", "utf-8")
                self.assert_refused("codex", action, "AGENTS.override.md")

    def test_codex_override_blocks_a_version_taken_from_codex_too(self):
        self.source()
        self.write("claude", b"# Claude\n")
        self.write("codex", b"# Codex\n")
        (self.file("codex").parent / "AGENTS.override.md").write_text("x\n", "utf-8")
        code, out, err = self.resolve("claude", "--item", self.item("claude"), answers=["2", ""])
        self.assertEqual(code, 0, out + err)
        self.assertIn("These cannot be used:\n  Codex: ", out)
        self.assertIn("AGENTS.override.md", out)

    def test_no_delete_or_remove_shared_offered(self):
        def check(tool):
            for name in ("local_only", "owned", "shared_only", "different"):
                with self.subTest(state=name):
                    self.setUp()
                    self.source(text=None if name == "local_only" else TEXT)
                    if name == "owned":
                        self.sync()
                        (self.env.config_dir / INSTRUCTIONS_NAME).unlink()
                    elif name != "shared_only":
                        self.write(tool, MINE)
                    expected = {
                        "local_only": ["import", "skip"],
                        "owned": ["import", "skip"],
                        "shared_only": ["apply-shared", "skip"],
                        "different": ["apply-shared", "promote", "skip"],
                    }
                    self.assertEqual(self.offered(tool), expected[name])
                    code, out, err = self.run_command(
                        "resolve", "--tool", tool, "--item", self.item(tool)
                    )
                    self.assertEqual(code, 0, err)
                    self.assertIn(f"\n  {resolve.NO_DELETE}\n", out)
                    self.assertNotIn(resolve.NO_DELETE, str(self.preview(tool)))
                    recommended = {"shared_only": "sync", "different": "resolve"}.get(name, "none")
                    self.assertEqual(self.text_row(tool)["recommendation"], recommended)

        self.in_each_tool(check)


class VersionTests(InstructionsCase):
    def two(self, tool: str, theirs: bytes) -> str:
        """`tool` and the next one have their own version, and a third one has the shared one.
        Returns the next one."""
        other = next_tool(tool)
        self.source()
        self.appendix(other)
        self.write(tool, b"# Own\n")
        self.write(other, theirs)
        self.write(next_tool(other), TEXT.encode())
        return other

    def asked(self, out: str) -> str:
        """The versions as they are listed before the question."""
        asked = out.split("Other tools have their own version of instructions:\n")[1]
        return asked.split("Which version")[0]

    def test_variant_from_other_tool_with_its_appendix(self):
        theirs = b"# Theirs\n\n" + PART.encode()

        def check(tool):
            other = self.two(tool, theirs)
            before = self.files(), self.ledger()
            code, out, err = self.resolve(
                tool, "--item", self.item(tool), answers=["2", "2", "y"]
            )
            self.assertEqual(code, 0, out + err)
            asked = self.asked(out)
            self.assertIn(f"  {self.label(tool)}:\n", asked)
            self.assertIn(f"  {self.label(other)}:\n", asked)
            self.assertNotIn(self.label(next_tool(other)), asked)
            self.assertIn("  | +# Theirs", asked)
            self.assertNotIn(PART.strip(), asked)
            label = self.label(other)
            self.assertIn(f"the instructions of {label} replace the shared ones.", out)
            self.assertIn(f"are the part for {label} (instructions.{other}.md)", out)
            self.assertEqual(self.shared_bytes(), b"# Theirs\n")
            self.assertEqual(self.file(tool).read_bytes(), b"# Theirs\n")
            self.assertEqual(self.file(other).read_bytes(), theirs)
            self.assertNotIn((other, *ITEM), self.rows())
            self.assert_settled(tool)
            self.assert_undone(before)

        self.in_each_tool(check)

    def test_variant_needing_normalization_refused(self):
        def check(tool):
            other = self.two(tool, b"# Theirs\r\n\r\nOnly here.\r\n")
            code, out, err = self.resolve(tool, "--item", self.item(tool), answers=["2", ""])
            self.assertEqual(code, 0, out + err)
            reason = resolve.VARIANT_NOT_EXACT.format(tool=other)
            self.assertIn(f"These cannot be used:\n  {self.label(other)}: {reason}", out)

        self.in_each_tool(check)

    def test_two_hidden_values_stay_two_across_the_versions(self):
        def check(tool):
            self.source()
            self.write(tool, b"password: hunter2abc\n")
            self.write(next_tool(tool), b"password: swordfish12\n")
            code, out, err = self.resolve(tool, "--item", self.item(tool), answers=["2", ""])
            self.assertEqual(code, 0, out + err)
            asked = self.asked(out)
            self.assertIn("  | +password: ***\n", asked)
            self.assertIn("  | +password: *** (2)\n", asked)

        self.in_each_tool(check)


class LinkTests(InstructionsCase):
    """A file that is a link, or in a linked folder, changes another file than its name says."""

    def link(self, link: Path, target: Path) -> None:
        link.parent.mkdir(parents=True, exist_ok=True)
        link.unlink(missing_ok=True)
        try:
            os.symlink(target, link)
        except OSError:
            self.skipTest("this machine cannot create a file symlink")

    def linked_to_the_next(self, tool: str, text: str | None) -> str:
        """The file of `tool` is a link to the file of the next tool. Returns that one."""
        other = next_tool(tool)
        self.source(text=text)
        self.write(other, MINE)
        self.link(self.file(tool), self.file(other))
        return other

    def place(self, shown: str) -> Path:
        self.assertTrue(shown.startswith("~"), shown)
        return Path(str(self.env.home) + shown[1:])

    def test_the_file_that_really_changes_and_who_else_reads_it_are_named(self):
        def check(tool):
            other = self.linked_to_the_next(tool, TEXT)
            before = self.files(), self.ledger()
            row = self.text_row(tool)["linked_file"]
            self.assertEqual(row["also_read_by"], [other])
            self.assertEqual(self.place(row["changes"]), self.file(other))
            linked = f"is reached through a link: what is written there changes {row['changes']}."
            same = resolve.SAME_FILE.format(tools=self.label(other))
            _code, listed, _err = self.run_command("resolve", "--tool", tool, "--preview")
            shown = self.choose(tool, "apply-shared").split("This is what will happen:")[1]
            for text in (listed, shown):
                self.assertIn(linked, text)
                self.assertIn(f"  {same}\n", text)
            self.assertEqual(self.file(other).read_bytes(), TEXT.encode())
            self.assertTrue(self.file(tool).is_symlink())
            self.assert_undone(before)

        self.in_each_tool(check)

    def test_a_file_that_another_tool_links_to_names_that_tool(self):
        def check(tool):
            other = next_tool(tool)
            self.source()
            self.write(tool, MINE)
            self.link(self.file(other), self.file(tool))
            self.assertEqual(self.text_row(tool)["linked_file"]["also_read_by"], [other])
            shown = self.choose(tool, "apply-shared")
            self.assertIn(resolve.SAME_FILE.format(tools=self.label(other)), shown)
            self.assertNotIn("is reached through a link", shown)

        self.in_each_tool(check)

    def test_a_file_in_a_linked_folder_is_named(self):
        def check(tool):
            self.source()
            folder, real = self.file(tool).parent, self.env.home / "dotfiles"
            folder.rename(real)
            try:
                fsops.create_dir_link(folder, real)
            except OSError:
                self.skipTest("this machine cannot create a directory link")
            self.write(tool, MINE)
            row = self.text_row(tool)["linked_file"]
            self.assertEqual(row["also_read_by"], [])
            self.assertEqual(self.place(row["changes"]), real / self.file(tool).name)
            shown = self.choose(tool, "apply-shared")
            self.assertIn("is reached through a link", shown)
            self.assertNotIn("The same file holds", shown)

        self.in_each_tool(check)

    def test_no_note_where_the_file_is_not_written_or_is_no_link(self):
        def check(tool):
            self.linked_to_the_next(tool, None)
            shown = self.choose(tool, "import").split("This is what will happen:")[1]
            self.assertNotIn("is reached through a link", shown)
            self.setUp()
            self.source()
            self.write(tool, MINE)
            self.assertNotIn("linked_file", self.text_row(tool))
            shown = self.choose(tool, "apply-shared")
            self.assertNotIn("is reached through a link", shown)
            self.assertNotIn("The same file holds", shown)

        self.in_each_tool(check)


class SharedFileTests(InstructionsCase):
    """Files that no write could ever settle."""

    link = LinkTests.link
    advice = "inspect"

    def assert_nothing_works(self, tool: str, action: str, reason: str) -> None:
        self.assertEqual(self.offered(tool), ["skip"])
        self.assert_refused(tool, action, reason)
        self.assertEqual(self.rows()[tool, *ITEM]["recommendation"], self.advice)

    def test_one_file_for_two_tools_that_need_other_instructions(self):
        def check(tool):
            other = next_tool(tool)
            for part_of in (tool, other):
                with self.subTest(part_of=part_of):
                    self.setUp()
                    self.source()
                    self.appendix(part_of)
                    self.write(tool, MINE)
                    self.link(self.file(other), self.file(tool))
                    reason = resolve.SHARED_FILE.format(
                        label=self.label(other), appendices=resolve.appendix_name(part_of)
                    )
                    self.assert_nothing_works(tool, "apply-shared", reason)
                    if part_of == other:  # else the end of the file is not the part of `tool`
                        self.assert_refused(tool, "promote", reason)

        self.in_each_tool(check)

    def test_one_file_for_two_tools_with_the_same_part(self):
        def check(tool):
            other = next_tool(tool)
            self.source()
            self.appendix(tool)
            self.appendix(other)
            self.write(tool, MINE)
            self.link(self.file(other), self.file(tool))
            self.choose(tool, "apply-shared")
            self.assertNotIn((other, *ITEM), self.rows())
            self.assert_settled(tool)

        self.in_each_tool(check)

    def test_a_file_that_leads_into_the_shared_config(self):
        def check(tool):
            self.source()
            self.appendix(tool)
            self.link(self.file(tool), self.env.config_dir / INSTRUCTIONS_NAME)
            self.assert_nothing_works(tool, "apply-shared", "leads into the shared config folder")
            self.assertEqual(self.shared_bytes(), TEXT.encode())

        self.in_each_tool(check)


class AdviceTests(InstructionsCase):
    """`status` names `resolve` for instructions only when an action of it works there."""

    def advice(self, tool: str) -> str:
        return self.rows()[tool, *ITEM]["recommendation"]

    def test_inspect_when_every_action_is_refused(self):
        for mine in (MINE, None):
            with self.subTest(mine=mine):
                self.setUp()
                self.source()
                if mine:
                    self.write("codex", mine)
                (self.file("codex").parent / "AGENTS.override.md").write_text("x\n", "utf-8")
                self.assertEqual(self.offered("codex"), ["skip"])
                self.assertEqual(self.advice("codex"), "inspect")
                self.assertEqual(self.text_row("codex")["recommendation"], "inspect")

    def test_resolve_stays_while_one_action_works(self):
        self.source(text="x" * 24_000 + "\n")  # too long for Antigravity
        self.assertEqual(self.advice("agy"), "inspect")
        self.write("agy", MINE)  # its own version is short enough to replace the shared one
        self.assertEqual(self.offered("agy"), ["promote", "skip"])
        self.assertEqual(self.advice("agy"), "resolve")

    def test_inspect_when_the_trial_itself_stops(self):
        self.source()
        self.write("codex", MINE)
        self.assertEqual(self.advice("codex"), "resolve")
        with mock.patch.object(_decide.World, "finding", side_effect=OSError("demo")):
            self.assertEqual(self.advice("codex"), "inspect")


class UnderTheLockTests(InstructionsCase):
    """Everything a decision was made from is looked at again before the first write."""

    def stale(self, tool: str, action: str, meddle) -> None:
        def late() -> str:
            meddle()
            self.before = self.files(), self.ledger(), self.operations()
            return "y"

        said = self.choose(tool, action, late, expect=4)
        self.assertIn("Run the command again", said)
        self.assertEqual((self.files(), self.ledger(), self.operations()), self.before)

    def test_origin_edited_during_confirm_is_stale_exit_4(self):
        def check(tool):
            for raw in (b"# Later\n", BOM + MINE):  # also a change that the reader does not see
                with self.subTest(raw=raw):
                    self.setUp()
                    self.source(text=None)
                    self.write(tool, MINE)
                    self.stale(tool, "import", lambda raw=raw: self.write(tool, raw))

        self.in_each_tool(check)

    def test_the_tool_of_a_chosen_version_is_edited_during_confirm(self):
        def check(tool):
            other = next_tool(tool)
            self.source()
            self.write(tool, b"# Own\n")
            self.write(other, b"# Theirs\n")

            def late() -> str:
                self.write(other, BOM + b"# Theirs\n")
                return "y"

            before = self.operations()
            code, out, err = self.resolve(
                tool, "--item", self.item(tool), answers=["2", "2", late]
            )
            self.assertEqual(code, 4, out + err)
            self.assertEqual((self.shared_bytes(), self.operations()), (TEXT.encode(), before))

        self.in_each_tool(check)

    def test_instructions_md_appears_during_import_is_stale(self):
        def check(tool):
            self.source(text=None)
            self.write(tool, b"# Mine\r\n")
            path = self.env.config_dir / INSTRUCTIONS_NAME
            self.stale(tool, "import", lambda: path.write_bytes(b"# Other\n"))

        self.in_each_tool(check)

    def test_the_shared_text_or_a_part_changes_during_confirm(self):
        def check(tool):
            def shared():
                (self.env.config_dir / INSTRUCTIONS_NAME).write_bytes(b"# Other\n")

            def part():
                self.appendix(next_tool(tool), "Changed.\n")

            for meddle in (shared, part):
                for action in ("apply-shared", "promote"):
                    with self.subTest(meddle=meddle.__name__, action=action):
                        self.setUp()
                        self.source()
                        self.appendix(next_tool(tool))
                        self.write(tool, MINE)
                        self.stale(tool, action, meddle)

        self.in_each_tool(check)

    def test_the_part_of_a_tool_that_is_not_there_changes_during_confirm(self):
        """No plan of `sync` sees it, and the size of the result was judged with it."""
        for tool in ("claude", "codex", "opencode"):
            with self.subTest(tool=tool):
                self.setUp()
                self.source()
                shutil.rmtree(self.env.home / ".gemini")
                self.appendix("agy")
                self.write(tool, MINE)
                self.stale(tool, "promote", lambda: self.appendix("agy", "x" * 24_000 + "\n"))

    def test_a_tool_that_is_not_there_is_turned_on_during_confirm(self):
        for tool in ("claude", "codex", "opencode"):
            with self.subTest(tool=tool):
                self.setUp()
                self.source(off=("agy",))
                shutil.rmtree(self.env.home / ".gemini")
                self.write(tool, b"x" * 24_000 + b"\n")  # too long for it
                settings = self.env.config_dir / SOURCE_CONFIG_NAME
                on = settings.read_text("utf-8").replace("enabled = false", "enabled = true")
                self.stale(tool, "promote", lambda p=settings, on=on: p.write_text(on, "utf-8"))

    def test_the_shared_text_changes_while_the_person_chooses(self):
        def check(tool):
            self.source()
            self.write(tool, MINE)

            def late() -> str:
                (self.env.config_dir / INSTRUCTIONS_NAME).write_bytes(b"# Other\n")
                self.before = self.files(), self.ledger()
                return "2"

            code, out, err = self.resolve(tool, "--item", self.item(tool), answers=[late])
            self.assertEqual(code, 4, out + err)
            self.assertNotIn("This is what will happen", out)  # noticed before the preview
            self.assertEqual((self.files(), self.ledger()), self.before)

        self.in_each_tool(check)

    def test_the_result_is_not_what_was_shown(self):
        """The check after the last step puts everything back."""

        def check(tool):
            for field, other_value in (
                ("instructions_core", "# Other\n"),
                ("appendices", {"claude": "Other.\n"}),  # no item that was written shows this one
            ):
                with self.subTest(field=field):
                    self.setUp()
                    self.source()
                    self.write(tool, MINE)
                    before = self.files(), self.ledger()
                    load, looks = _decide.load_source, []

                    def other(*args, load=load, looks=looks, field=field, value=other_value):
                        looks.append(1)
                        now = load(*args)
                        if len(looks) == 2:  # the first look is before anything is written
                            object.__setattr__(now, field, value)
                        return now

                    with mock.patch.object(_decide, "load_source", other):
                        said = self.choose(tool, "promote", expect=4)
                    self.assertIn("not as it was shown", said)
                    self.assertEqual((self.files(), self.ledger()), before)

        self.in_each_tool(check)

    def test_unfinished_exit_5_for_instructions(self):
        def check(tool):
            self.source()
            self.write(tool, b"# Mine\r\n")
            calls, real = [], engine_apply.atomic_write

            def once(*args, **kwargs):
                calls.append(1)
                if len(calls) > 1:  # the second step fails
                    raise OSError("disk full")
                return real(*args, **kwargs)

            full = mock.patch.object(backup, "restore", side_effect=OSError("disk full"))
            with mock.patch.object(engine_apply, "atomic_write", once), full:  # and the undo
                said = self.choose(tool, "promote", expect=5)
            self.assertIn("undo --recover", said)
            data = self.preview(tool, expect=5)
            self.assertEqual(data["state"], "needs_inspection")

        self.in_each_tool(check)


class BatchTests(InstructionsCase):
    def both(self, tool: str = "claude") -> None:
        """`tool` differs in its instructions and in one server."""
        self.source(servers={"change": OLD})
        self.sync()
        self.set_commands(tool, {"change": "new"})
        self.write(tool, MINE)

    def test_mixed_mcp_and_instructions_batch_order_and_undo(self):
        def check(tool):
            paths = self.paths(tool)
            # commands run first, then the shared config is edited, then the files of the tool
            shared = f"config/{INSTRUCTIONS_NAME}"
            to_tool = ["run", shared] if tool == "claude" else [shared, paths.mcp.name]
            # the instructions come first in the list; 1 is apply-shared and 2 is promote for both
            for answers, order in (
                (["1,2", "2", "1"], to_tool),
                (["1,2", "1", "2"], [f"config/{MCP_NAME}", paths.instructions.name]),
            ):
                with self.subTest(order=order):
                    self.setUp()
                    self.both(tool)
                    before = self.files(), self.ledger()
                    count = len(self.operations())
                    code, out, err = self.resolve(tool, answers=[*answers, "y"])
                    self.assertEqual(code, 0, out + err)
                    self.assertEqual(len(self.operations()), count + 1)
                    steps = out.split("Files and commands, in this order:\n")[1]
                    steps = steps.split("Do this?")[0].replace("\\", "/")
                    places = [steps.index(word) for word in order]
                    self.assertEqual(places, sorted(places), steps)
                    self.assertNotIn((tool, *ITEM), self.rows())
                    self.assertNotIn((tool, "mcp", "change"), self.rows())
                    self.assert_undone(before)

        self.in_each_tool(check)

    def test_one_blocker_stops_the_whole_batch(self):
        self.both()
        before = self.files(), self.ledger(), self.operations()

        def refuse(_world, _decision, _source, wishes):
            return ["demo reason"] if wishes.entries else []

        with mock.patch.object(_decide.World, "_text_problems", refuse):
            code, out, err = self.resolve("claude", answers=["1,2", "2", "2", "1,2", "3", "4"])
        self.assertEqual(code, 0, out + err)
        self.assertIn("These choices do not work together.", out)
        self.assertIn("  instructions: demo reason", out)
        self.assertEqual((self.files(), self.ledger(), self.operations()), before)

    def test_other_tools_named_with_next_sync_effect(self):
        self.source()
        self.sync()
        self.write("claude", MINE)
        self.write("opencode", b"# Own\n")
        self.disown("opencode", Kind.INSTRUCTIONS)
        shown = self.choose("claude", "promote", "1", "y")  # the version of Claude Code
        others = shown.split("  other tools:\n")[1].split("\n\n")[0]
        for label, effect in (("Codex", "changes it there."), ("Antigravity", "changes it there.")):
            self.assertIn(
                f"{label} is not changed now. The next `all-agents sync` {effect}", others
            )
        self.assertIn(
            "OpenCode is not changed now. The next `all-agents sync` leaves it as it is there, "
            "because ",
            others,
        )

    def test_every_tool_is_settled_by_its_own_run(self):
        self.source()
        for number, tool in enumerate(TOOLS):
            self.write(tool, f"# {number}\n".encode())
        for tool in TOOLS:
            with self.subTest(tool=tool):
                others = {t: self.file(t).read_bytes() for t in TOOLS if t != tool}
                number = self.offered(tool).index("apply-shared") + 1
                code, out, err = self.resolve(
                    tool, "--item", self.item(tool), answers=[str(number), "y"]
                )
                self.assertEqual(code, 0, out + err)
                self.assertEqual({t: self.file(t).read_bytes() for t in others}, others)
                self.assertNotIn((tool, *ITEM), self.rows())


if __name__ == "__main__":
    unittest.main()
