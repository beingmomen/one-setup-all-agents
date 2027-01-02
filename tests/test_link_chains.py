"""A shared skill entry that leads through the entry of another tool (docs/decisions/0040).

`E` is the entry of Codex and OpenCode, `C` the entry of Claude Code, `S` the skill folder of the
shared config. The commands run against the four real adapters in a temporary home.
"""

import json
import os
import tempfile
import unittest
from contextlib import contextmanager
from dataclasses import replace
from itertools import combinations
from pathlib import Path
from unittest import mock

import _bootstrap  # noqa: F401  (adds src/ to sys.path)
from adapter_contract import snapshot
from engine_support import WINDOWS, can_make_dir_link
from one_setup_all_agents import adapters, config_source, detect
from one_setup_all_agents.commands.sync import active_tools
from one_setup_all_agents.engine import fsops, journal, links, preflight
from one_setup_all_agents.engine.apply import apply_plan
from one_setup_all_agents.engine.errors import LinkError
from one_setup_all_agents.engine.plan import (
    _settle_dependents,
    build_plan,
    merge_links,
    render_plan,
)
from one_setup_all_agents.model import ItemRef, Kind, Link, Plan, WantedLink
from resolve_support import ResolveCase
from test_shared_links import SharedCase

TOOLS_WITH_LINKS = ("claude", "codex", "opencode")
PLAN = "one_setup_all_agents.engine.plan"


def literal(root: Path) -> dict:
    """`snapshot`, with each link's target as stored: `snapshot` follows a chain to its end."""
    out = snapshot(root)
    for name, entry in out.items():
        if entry[0] == "link":
            out[name] = ("link", fsops.read_link(root / name))
    return out


def point(link: Path, target: Path) -> None:
    """Make `link` lead to `target` in place of what is there."""
    if fsops.link_kind(link) != "absent":
        fsops.remove_link(link)
    fsops.create_dir_link(link, target)


def relative_to(folder: Path, target: Path) -> str:
    """The target of a relative symlink in `folder`. Windows counts it from the folder as named,
    Linux and macOS from the real folder."""
    return os.path.relpath(target, folder if WINDOWS else os.path.realpath(folder))


def leads_to(link: Path, target: Path) -> bool:
    """True when the literal target of `link` is the entry `target`."""
    return fsops.same_link_target(fsops.read_link(link), str(target))


class ChainCase(SharedCase):
    def setUp(self) -> None:
        super().setUp()
        self.claude = self.env.home / ".claude" / "skills" / "one"

    def on_disk(self) -> tuple:
        info = os.lstat(self.entry)
        return literal(self.env.home), (info.st_ino, info.st_mtime_ns)

    def tables(self) -> dict:
        tables = journal.tables(self.env.state_dir)
        return {name: dict(tables[name]) for name in (journal.OWNED, journal.BASELINE)}

    def run_sync(self, *flags: str, expect: int = 0) -> str:
        code, out, err = self.run_command("sync", "--yes", *flags)
        self.assertEqual(code, expect, out + err)
        self.assertNotIn(str(self.env.home), out + err)
        self.assertNotIn("Traceback", out + err)
        return out + err

    def undo(self) -> None:
        code, out, err = self.run_command("undo")
        self.assertEqual(code, 0, out + err)

    def assert_reaches(self, *entries: Path) -> None:
        for entry in entries:
            self.assertIsNone(links.unmet(entry, self.shared), str(entry))

    def assert_refused(self, change, *flags: str, says: str, command=("sync",)) -> str:
        """A confirmed run during whose question `change` happens writes nothing."""
        operations = self.operations()
        after: list = []

        def change_and_look() -> None:
            change()
            after.append(literal(self.env.home))

        with self.changing_at_the_prompt(change_and_look) as sync:
            code, err = sync(*flags)
        self.assertEqual(code, 1, err)
        self.assertIn(says, err)
        self.assertIn("nothing was written", err)
        self.assertNotIn(str(self.env.home), err)
        self.assertEqual(literal(self.env.home), after[0])
        self.assertEqual(self.operations(), operations)
        return err


class RepairTests(ChainCase):
    """`E` -> `C` -> `S`."""

    def setUp(self) -> None:
        super().setUp()
        point(self.entry, self.claude)

    def test_a_shared_entry_through_a_withdrawn_entry_is_repaired(self):
        self.withdraw("claude", "codex")
        home, tables = literal(self.env.home), self.tables()
        out = self.run_sync()
        self.assertIn("point it straight at the shared skill folder", out)
        self.assertIn("which this run removes (codex releases, opencode keeps)", out)
        self.assertTrue(leads_to(self.entry, self.shared))
        self.assertFalse(os.path.lexists(self.claude))
        self.assertEqual(self.owners(), {"agy", "opencode"})
        self.assertEqual(self.rows(), {})
        operations, on_disk = self.operations(), self.on_disk()
        self.run_sync()
        self.assertEqual((self.operations(), self.on_disk()), (operations, on_disk))
        self.undo()
        self.assertEqual(literal(self.env.home), home)
        self.assertTrue(leads_to(self.entry, self.claude))
        self.assertEqual(self.tables(), tables)

    def test_status_shows_the_repair_as_an_update_of_the_tools_at_the_entry(self):
        self.withdraw("claude", "codex")
        rows = self.rows()
        actions = {tool: rows[(tool, "skills", "one")]["sync_action"] for tool in TOOLS_WITH_LINKS}
        self.assertEqual(actions, {"claude": "remove", "codex": "update", "opencode": "update"})
        code, out, err = self.run_command("sync", "--dry-run")
        self.assertEqual((code, self.operations().__len__()), (0, 1), out + err)
        self.assertLess(out.index("point it straight"), out.index("remove link"))

    def test_a_tool_that_does_not_own_the_entry_takes_it_over(self):
        self.disown("opencode", Kind.SKILLS)
        self.withdraw("claude", "codex")
        out = self.run_sync()
        self.assertIn("codex releases, opencode takes over", out)
        self.assertEqual(self.owners(), {"agy", "opencode"})
        self.assertTrue(leads_to(self.entry, self.shared))

    def test_scoped_runs_in_sequence_leave_no_entry_that_leads_nowhere(self):
        self.already_disabled_in_codex()
        self.withdraw("claude", "codex")
        before = self.on_disk()
        self.run_sync("--tool", "codex")  # nothing is removed, so nothing has to be repaired
        self.assertEqual(self.on_disk(), before)
        self.assertEqual(self.owners(), {"agy", "claude", "opencode"})
        out = self.run_sync("--tool", "claude")
        self.assertIn("point it straight at the shared skill folder", out)
        self.assertNotIn("releases", out.split("point it straight", 1)[1].split("\n", 1)[0])
        self.assertTrue(leads_to(self.entry, self.shared))
        self.assertFalse(os.path.lexists(self.claude))
        self.assertEqual(self.owners(), {"agy", "opencode"})
        entry = [e for e in self.last_entries() if e["path"] == str(self.entry)][0]
        self.assertEqual([r["tool"] for r in entry["claims"]], ["opencode"])
        self.assertEqual(entry["releases"], [])

    def last_entries(self) -> list[dict]:
        return journal.load(self.env.state_dir, self.operations()[0]).entries

    def test_a_repair_without_a_transfer_claims_only_the_owners(self):
        """Nobody withdraws from the entry, so a tool that does not own it does not take it."""
        self.disown("opencode", Kind.SKILLS)
        self.withdraw("claude")
        out = self.run_sync()
        line = next(line for line in out.splitlines() if "point it straight" in line)
        self.assertNotIn("takes over", line)
        self.assertNotIn("keeps", line)
        entry = [e for e in self.last_entries() if e["path"] == str(self.entry)][0]
        self.assertEqual([r["tool"] for r in entry["claims"]], ["codex"])
        self.assertEqual(self.owners(), {"agy", "codex"})
        self.assert_reaches(self.entry)

    def test_an_entry_that_nobody_owns_blocks_the_removal(self):
        for tool in ("codex", "opencode"):
            self.disown(tool, Kind.SKILLS)
        self.withdraw("claude")
        before, operations = self.on_disk(), self.operations()
        rows = self.rows()
        self.assertEqual(rows[("claude", "skills", "one")]["sync_action"], "none")
        blockers = " ".join(rows[("claude", "skills", "one")]["blockers"])
        self.assertIn("all-agents did not make that entry", blockers)
        out = self.run_sync(expect=3)
        self.assertIn("codex, opencode reach this skill through this entry, from ~", out)
        self.assertEqual(self.on_disk(), before)
        self.assertTrue(os.path.lexists(self.claude))
        self.assertEqual(self.operations(), operations)

    def test_the_rest_of_the_plan_runs_when_a_removal_is_blocked(self):
        for tool in ("codex", "opencode"):
            self.disown(tool, Kind.SKILLS)
        self.withdraw("claude")
        (self.env.config_dir / "instructions.md").write_text("# New\n", "utf-8")
        claude_text = self.env.home / ".claude" / "CLAUDE.md"
        self.run_sync(expect=3)
        self.assertEqual(claude_text.read_text("utf-8"), "# New\n")
        self.assertTrue(os.path.lexists(self.claude))

    def test_a_way_that_leads_to_another_folder_is_not_repaired(self):
        other = self.skill(self.root / "elsewhere" / "one")
        point(self.claude, other)
        self.withdraw("claude")
        # Claude Code's own entry is changed now, so only the removal of the others' one counts
        ops = self.merged(Link(self.claude, None, "withdraw", releases=(self.ref("claude"),)))
        self.assertEqual({op.reason for op in ops}, {ops[0].reason})
        self.assertIn("but it leads to another folder", ops[0].reason)

    def ref(self, tool: str, name: str = "one") -> ItemRef:
        return ItemRef(tool, Kind.SKILLS, name)

    def wants(self, *tools: str) -> list[WantedLink]:
        entries = {"claude": self.claude, "codex": self.entry, "opencode": self.entry}
        return [WantedLink(entries[tool], self.shared, self.ref(tool)) for tool in tools]

    def merged(self, *ops, wants=("codex", "opencode"), owned=("codex", "opencode"), **options):
        rows = frozenset((tool, "skills", "one") for tool in owned)
        return merge_links(ops, self.wants(*wants), rows, **options)

    def test_entries_that_want_different_folders_block_the_removal(self):
        other = self.skill(self.root / "elsewhere" / "one")
        wants = [
            WantedLink(self.entry, self.shared, self.ref("codex")),
            WantedLink(self.entry, other, self.ref("opencode")),
        ]
        removal = Link(self.claude, None, "withdraw", releases=(self.ref("claude"),))
        ops = merge_links([removal], wants, {("codex", "skills", "one")})
        self.assertEqual(len(ops), 1)
        self.assertIn("want different folders there", ops[0].reason)

    def test_a_keeping_tool_that_may_not_change_blocks_but_a_releasing_one_does_not(self):
        removal = Link(self.claude, None, "withdraw", releases=(self.ref("claude"),))
        held = {self.ref("opencode"): "somebody changed it"}
        ops = self.merged(removal, held=held)
        self.assertEqual([op.reason for op in ops], ["somebody changed it"])
        # Codex releases the entry: what nobody can tell about it holds nothing back
        ops = self.merged(removal, wants=("opencode",), held={self.ref("codex"): "changed"})
        self.assertEqual([op.through for op in ops if isinstance(op, Link)], [self.claude, None])

    def test_only_a_tool_that_may_be_written_is_repaired(self):
        removal = Link(self.claude, None, "withdraw", releases=(self.ref("claude"),))
        for repairable, repaired in (
            (None, True),
            ({"claude", "codex", "opencode"}, True),
            ({"claude", "codex"}, False),
            ({"claude"}, False),
        ):
            with self.subTest(repairable=repairable):
                ops = self.merged(removal, repairable=repairable)
                if repaired:
                    self.assertEqual([op.link for op in ops], [self.entry, self.claude])
                else:
                    self.assertEqual(len(ops), 1)
                    self.assertIn("Run `all-agents sync`, which settles both", ops[0].reason)

    def test_sync_is_named_only_when_it_would_settle_the_entry(self):
        removal = Link(self.claude, None, "withdraw", releases=(self.ref("claude"),))
        ops = self.merged(removal, owned=(), repairable={"claude"})
        self.assertIn("all-agents did not make that entry", ops[0].reason)

    def test_an_entry_that_an_undo_could_not_put_back_blocks_the_removal(self):
        removal = Link(self.claude, None, "withdraw", releases=(self.ref("claude"),))
        real = fsops.recreate_problem

        def problem(path):
            return "no privilege" if Path(path) == self.entry else real(path)

        with mock.patch.object(fsops, "recreate_problem", problem):
            ops = self.merged(removal)
        self.assertEqual(len(ops), 1)
        self.assertIn("could not be put back by an undo: no privilege", ops[0].reason)

    def test_the_repair_keeps_a_copy_fallback_only_if_every_tool_allows_it(self):
        removal = Link(self.claude, None, "withdraw", releases=(self.ref("claude"),))
        for allowed in ((True, True), (True, False)):
            wants = [
                replace(want, allow_copy_fallback=allow)
                for want, allow in zip(self.wants("codex", "opencode"), allowed, strict=True)
            ]
            ops = merge_links([removal], wants, {("codex", "skills", "one")})
            self.assertEqual(ops[0].allow_copy_fallback, all(allowed))

    def test_a_relinked_entry_that_another_leads_through(self):
        with self.wanting_another_folder("claude") as other:
            out = self.run_sync()
            self.assertIn("which this run points at another folder", out)
            self.assertTrue(leads_to(self.entry, self.shared))
            self.assertTrue(leads_to(self.claude, other))
            self.assertLess(out.index("point it straight"), out.index("relink skill one"))
            self.assertEqual(self.rows(), {})

    def test_an_entry_relinked_to_the_folder_that_the_other_wants_changes_nothing_else(self):
        """`E` -> `C` -> `OTHER`: making `C` lead to `S` gives `E` what it wants."""
        other = self.skill(self.root / "elsewhere" / "one")
        point(self.claude, other)
        relink = Link(self.claude, self.shared, "relink", claims=(self.ref("claude"),))
        ops = self.merged(relink, wants=("claude", "codex", "opencode"))
        self.assertEqual([(op.link, op.through) for op in ops], [(self.claude, None)])

    def test_the_repair_runs_before_the_removal_and_undo_reverses_both(self):
        self.withdraw("claude", "codex")
        home = literal(self.env.home)
        self.run_sync()
        entries = [(e["type"], Path(e["path"])) for e in self.last_entries()]
        self.assertEqual(
            [path for kind, path in entries if kind == "link"], [self.entry, self.claude]
        )
        self.undo()
        self.assertEqual(literal(self.env.home), home)

    def test_a_failed_removal_puts_the_repaired_entry_back(self):
        self.withdraw("claude", "codex")
        home, tables = literal(self.env.home), self.tables()
        real = links.execute

        def execute(op, current, expect):
            if Path(op.link) == self.claude:
                raise OSError("boom")
            real(op, current, expect)

        with mock.patch.object(links, "execute", execute):
            self.run_sync(expect=1)
        self.assertEqual(literal(self.env.home), home)
        self.assertEqual(self.tables(), tables)
        self.assertEqual(journal.find_unfinished(self.env.state_dir), [])

    def test_a_repair_that_cannot_be_made_reverts_the_run(self):
        self.withdraw("claude", "codex")
        home = literal(self.env.home)
        real = links.execute

        def execute(op, current, expect):
            if Path(op.link) == self.entry:
                raise LinkError(f"cannot link {op.link}")
            real(op, current, expect)

        with mock.patch.object(links, "execute", execute):
            out = self.run_sync(expect=1)
        self.assertIn("everything this run changed was put back", out)
        self.assertEqual(literal(self.env.home), home)
        self.assertEqual(journal.find_unfinished(self.env.state_dir), [])

    def test_undo_after_a_repair_needs_no_force(self):
        self.withdraw("claude", "codex")
        self.run_sync()
        self.assertTrue(leads_to(self.entry, self.shared))
        self.undo()
        self.assertTrue(leads_to(self.entry, self.claude))

    def test_undo_counts_a_same_folder_re_point_as_drift(self):
        other = self.root / "other-way"
        fsops.create_dir_link(other, self.shared)
        self.withdraw("claude", "codex")
        self.run_sync()
        point(self.entry, other)
        self.assertTrue(fsops.same_target(self.entry, self.shared))
        code, out, err = self.run_command("undo")
        self.assertNotEqual(code, 0, out + err)
        self.assertIn("--force", out + err)
        self.assertEqual(self.run_command("undo", "--force")[0], 0)
        self.assertTrue(leads_to(self.entry, self.claude))


class MirrorTests(ChainCase):
    """`C` -> `E` -> `S`."""

    def setUp(self) -> None:
        super().setUp()
        point(self.claude, self.entry)

    def test_an_owned_entry_through_a_removed_entry_is_repaired(self):
        self.withdraw("codex", "opencode")
        home, tables = literal(self.env.home), self.tables()
        self.run_sync()
        self.assertTrue(leads_to(self.claude, self.shared))
        self.assertFalse(os.path.lexists(self.entry))
        self.assertEqual(self.owners(), {"agy", "claude"})
        self.assertEqual(self.rows(), {})
        self.undo()
        self.assertEqual(literal(self.env.home), home)
        self.assertEqual(self.tables(), tables)

    def test_a_foreign_entry_through_a_removed_entry_blocks_the_removal(self):
        self.disown("claude", Kind.SKILLS)
        self.withdraw("codex", "opencode")
        before, operations = self.on_disk(), self.operations()
        rows = self.rows()
        for tool in ("codex", "opencode"):
            row = rows[(tool, "skills", "one")]
            self.assertEqual(row["sync_action"], "none")
            self.assertIn("all-agents did not make that entry", " ".join(row["blockers"]))
        out = self.run_sync(expect=3)
        self.assertIn("claude reaches this skill through this entry, from ~", out)
        self.assertEqual(self.on_disk(), before)
        self.assertEqual(self.operations(), operations)


class MatrixTests(ChainCase):
    def test_every_pair_and_every_keeper(self):
        """Both directions, every set of tools that withdraw, a keeper that owns or not, scopes."""
        home_claude, home_entry = self.claude, self.entry
        sets = [c for n in (1, 2, 3) for c in combinations(TOOLS_WITH_LINKS, n)]
        for layout in ("E->C", "C->E"):
            for withdrawn in sets:
                keepers = [t for t in TOOLS_WITH_LINKS if t not in withdrawn]
                owned = (True, False) if keepers else (True,)
                flag_sets = [()]
                flag_sets += [("--tool", t) for t in (*withdrawn, *keepers)]
                for keeper_owns in owned:
                    for flags in flag_sets:
                        case = (layout, withdrawn, keeper_owns, flags)
                        with self.subTest(case=case):
                            self.one_case(layout, withdrawn, keeper_owns, flags)
                        self.restore_start(home_claude, home_entry)

    def restore_start(self, claude: Path, entry: Path) -> None:
        for link in (claude, entry):
            if fsops.link_kind(link) != "absent":
                fsops.remove_link(link)
        self.source(skills=("one",))
        self.disown_all()
        self.sync()

    def disown_all(self) -> None:
        for tool in TOOLS_WITH_LINKS:
            self.disown(tool, Kind.SKILLS)
        for path in (self.claude, self.entry):
            if fsops.link_kind(path) != "absent":
                fsops.remove_link(path)

    def one_case(self, layout, withdrawn, keeper_owns, flags) -> None:
        link, target = (self.entry, self.claude)
        if layout == "C->E":
            link, target = target, link
        point(link, target)
        if not keeper_owns:
            for tool in TOOLS_WITH_LINKS:
                if tool not in withdrawn:
                    self.disown(tool, Kind.SKILLS)
        self.withdraw(*withdrawn)
        home, tables, operations = literal(self.env.home), self.tables(), self.operations()

        code, out, err = self.run_command("sync", "--yes", *flags)
        self.assertIn(code, (0, 3), out + err)
        self.assertNotIn("Traceback", out + err)
        self.assertNotIn(str(self.env.home), out + err)
        entries = {"claude": self.claude, "codex": self.entry, "opencode": self.entry}
        for tool in TOOLS_WITH_LINKS:
            if tool in withdrawn:
                continue
            if broken := links.unmet(entries[tool], self.shared):
                shown = f" at {str(entries[tool]).replace(str(self.env.home), '~')}:"
                named = [n for n in out.splitlines() if n.startswith("  - ") and shown in n]
                self.assertTrue(named, f"{broken}\n{out}")
        if code == 3:  # a block writes nothing at the blocked entry
            for conflict_line in (line for line in out.splitlines() if line.startswith("  - ")):
                for path in (self.claude, self.entry):
                    shown = f"at {str(path).replace(str(self.env.home), '~')}:"
                    if shown in conflict_line:
                        rel = path.relative_to(self.env.home).as_posix()
                        self.assertEqual(literal(self.env.home).get(rel), home.get(rel))
        again = literal(self.env.home)
        self.assertIn(self.run_command("sync", "--yes", *flags)[0], (0, 3))
        self.assertEqual(literal(self.env.home), again)
        if new := set(self.operations()) - set(operations):
            self.assertEqual(len(new), 1)
            self.undo()
            self.assertEqual(literal(self.env.home), home)
            self.assertEqual(self.tables(), tables)


class MoreEntriesTests(ChainCase):
    """Entries of more tools, made by wishes of their own."""

    def setUp(self) -> None:
        super().setUp()
        self.first = self.root / "extra" / "a"
        self.first.parent.mkdir()
        self.second = self.root / "extra" / "b"

    def ref(self, tool: str, name: str = "one") -> ItemRef:
        return ItemRef(tool, Kind.SKILLS, name)

    def merged(self, ops, wants, owned=("x", "y", "z", "claude")):
        rows = frozenset((tool, "skills", "one") for tool in owned)
        return merge_links(ops, wants, rows)

    def test_a_chain_of_three_gets_one_repair_per_entry_outer_first(self):
        point(self.second, self.claude)
        point(self.first, self.second)
        wants = [
            WantedLink(self.second, self.shared, self.ref("y")),
            WantedLink(self.first, self.shared, self.ref("x")),
        ]
        removal = Link(self.claude, None, "withdraw", releases=(self.ref("claude"),))
        for order in (wants, wants[::-1]):
            with self.subTest(order=[w.link.name for w in order]):
                ops = self.merged([removal], order)
                self.assertEqual([op.link for op in ops], [self.first, self.second, self.claude])
                self.assertEqual([op.through for op in ops], [self.claude, self.claude, None])

    def test_an_entry_is_repaired_when_one_of_two_ways_is_blocked(self):
        """`P` passes `X` (removed) and `Y` (blocked by another entry that is not ours)."""
        x, y, p, q = (self.root / "extra" / name for name in "xypq")
        point(y, self.shared)
        point(x, y)
        point(p, x)
        point(q, y)  # not owned, so `y` stays
        wants = [
            WantedLink(p, self.shared, self.ref("x")),
            WantedLink(q, self.shared, self.ref("z")),
        ]
        removals = [
            Link(x, None, "withdraw x", releases=(self.ref("claude"),)),
            Link(y, None, "withdraw y", releases=(self.ref("y"),)),
        ]
        ops = self.merged(removals, wants, owned=("x", "claude", "y"))
        repaired = [op for op in ops if isinstance(op, Link)]
        self.assertEqual([(op.link, op.through) for op in repaired], [(p, x), (x, None)])
        blocked = [op for op in ops if not isinstance(op, Link)]
        self.assertEqual([op.path for op in blocked], [y])

    def test_an_entry_that_only_passes_a_blocked_op_is_not_repaired(self):
        point(self.second, self.claude)
        point(self.first, self.second)
        wants = [
            WantedLink(self.second, self.shared, self.ref("z")),  # not owned: blocks `claude`
            WantedLink(self.first, self.shared, self.ref("x")),
        ]
        removal = Link(self.claude, None, "withdraw", releases=(self.ref("claude"),))
        ops = self.merged([removal], wants, owned=("x", "claude"))
        self.assertEqual([op.path for op in ops], [self.claude])

    def test_an_entry_whose_own_relink_is_blocked_is_looked_at_too(self):
        """`R` -> `X` -> `A`: both are to be relinked, and `Q`, which leads through `R`, holds `R`
        back. Then `R` leads through `X`, so `X` has to stay as well."""
        a, b, t = (self.skill(self.root / "folders" / name / "one") for name in "abt")
        r, x, q = (self.root / "extra" / name for name in "rxq")
        point(x, a)
        point(r, x)
        point(q, r)
        wants = [
            WantedLink(x, b, self.ref("claude")),
            WantedLink(r, t, self.ref("x")),
            WantedLink(q, b, self.ref("z")),
        ]
        relinks = [
            Link(r, t, "relink r", claims=(self.ref("x"),)),
            Link(x, b, "relink x", claims=(self.ref("claude"),)),
        ]
        ops = self.merged(relinks, wants, owned=("x", "claude"))
        self.assertEqual([getattr(op, "path", None) for op in ops], [r, x])
        live = [op for op in ops if isinstance(op, Link)]
        self.assertIsNone(links.new_dependent(live, links.by_place(wants), set()))

    def test_a_want_of_another_name_is_found_at_plan_time(self):
        point(self.first, self.claude)
        wants = [WantedLink(self.first, self.shared, self.ref("x", "two"))]
        removal = Link(self.claude, None, "withdraw", releases=(self.ref("claude"),))
        ops = self.merged([removal], wants, owned=("claude",))
        self.assertEqual([op.reason.split(":")[0] for op in ops], ["not changed"])


@unittest.skipUnless(not WINDOWS or fsops.can_create_symlinks(), "no symlinks here")
class RelativeSymlinkTests(ChainCase):
    def test_a_relative_symlink_chain(self):
        for folder in ("direct", "linked"):
            with self.subTest(folder=folder):
                point(self.claude, self.shared)
                base = self.entry.parent
                if folder == "linked":  # `E` is in a folder that is itself a link
                    real = self.root / "real-skills"
                    base.replace(real) if not base.is_symlink() else None
                    fsops.create_dir_link(base, real)
                if fsops.link_kind(self.entry) != "absent":
                    fsops.remove_link(self.entry)
                os.symlink(relative_to(base, self.claude), self.entry, target_is_directory=True)
                self.assertTrue((self.entry / "SKILL.md").is_file())  # the system follows it
                self.assertIn(fsops.entry_key(self.claude), links.passes(self.entry))
                self.withdraw("claude", "codex")
                home = literal(self.env.home)
                self.run_sync()
                self.assert_reaches(self.entry)
                self.assertFalse(os.path.lexists(self.claude))
                self.undo()
                self.assertEqual(literal(self.env.home), home)
                self.source(skills=("one",))


class UnreadableTests(ChainCase):
    def setUp(self) -> None:
        super().setUp()
        point(self.entry, self.claude)

    @contextmanager
    def unreadable_entry(self):
        real = os.lstat
        entry = os.path.normcase(str(self.entry))

        def lstat(path, *args, **kwargs):
            if os.path.normcase(os.fspath(path)) == entry:
                raise PermissionError(13, "denied")
            return real(path, *args, **kwargs)

        kind = fsops.link_kind

        def link_kind(path):
            # what the real one says of such an entry, on every Python
            return "absent" if os.path.normcase(str(path)) == entry else kind(path)

        with mock.patch.object(os, "lstat", lstat):
            with mock.patch.object(fsops, "link_kind", link_kind):
                yield

    def merged(self, name: str, key: str | None = None) -> list:
        want = WantedLink(self.entry, self.shared, ItemRef("codex", Kind.SKILLS, "one"))
        removal = Link(
            self.claude, None, "withdraw", releases=(ItemRef("claude", Kind.SKILLS, key or name),)
        )
        if name != "one":
            removal = replace(removal, link=self.claude.parent / name)
        return merge_links([removal], [want], frozenset())

    def test_a_way_that_cannot_be_read_blocks_the_removal(self):
        self.withdraw("claude")
        before, operations = self.on_disk(), self.operations()
        with self.unreadable_entry():
            code, out, err = self.run_command("sync", "--yes")
            self.assertEqual(code, 3, out + err)
            self.assertIn("it cannot be told whether another tool reaches this skill", out)
            self.assertNotIn("Traceback", out + err)
            self.assertNotIn(str(self.env.home), out + err)
            code, out, err = self.run_command("status", "--json")
            json.loads(out)
            self.assertEqual(err, "")
            self.assertNotIn(str(self.env.home).replace("\\", "\\\\"), out)
        self.assertEqual(self.on_disk()[0], before[0])
        self.assertEqual(self.operations(), operations)

    def test_only_a_change_of_the_same_skill_name_is_blocked(self):
        fsops.create_dir_link(self.claude.parent / "other", self.shared)
        with self.unreadable_entry():
            self.assertEqual([type(op).__name__ for op in self.merged("other")], ["Link"])
            self.assertEqual([type(op).__name__ for op in self.merged("one")], ["Conflict"])
            # the item's name counts too, in any case of its letters
            items = self.merged("other", key="One")
            self.assertEqual([type(op).__name__ for op in items], ["Conflict"])

    def test_a_loop_blocks_the_removal(self):
        loop = self.root / "loop"
        loop.mkdir()
        point(self.entry, loop)
        loop.rmdir()
        fsops.create_dir_link(loop, self.shared)
        fsops.remove_link(loop)
        # `E` -> `loop` -> `E`
        if fsops.IS_WINDOWS:
            fsops.create_junction(loop, self.entry)
        else:
            os.symlink(self.entry, loop)
        with self.assertRaises(LinkError) as raised:
            links.passes(self.entry)
        self.assertIn("goes round in a circle", str(raised.exception))
        self.assertEqual([type(op).__name__ for op in self.merged("one")], ["Conflict"])


class NothingBreaksTests(ChainCase):
    def plan(self) -> str:
        source = config_source.load_source(self.env.config_dir, ["agy", *TOOLS_WITH_LINKS])
        chosen = [
            adapters.get_adapter(tool)
            for tool in active_tools(source, detect.detect_all(self.env))
        ]
        desired = config_source.desired_all(source, [a.id for a in chosen])
        return render_plan(build_plan(self.env, chosen, desired))

    def test_no_breaking_op_gives_the_same_plan_and_reads_no_link(self):
        names = tuple(f"skill{n:02}" for n in range(50))
        self.source(skills=names)
        self.sync()
        self.source(skills=(*names, "extra"))  # there are link ops, and none of them breaks
        real = fsops.read_link
        counts = []
        for step in (lambda ops, *_: ops, _settle_dependents):
            with mock.patch(f"{PLAN}._settle_dependents", step):
                with mock.patch.object(fsops, "read_link", wraps=real) as read:
                    with mock.patch.object(links, "passes", wraps=links.passes) as walked:
                        self.assertEqual(self.run_command("status")[0], 2)
            counts.append((read.call_count, walked.call_count))
        self.assertEqual(counts[1], counts[0])  # the adapters read links; the new step reads none
        self.assertEqual(counts[1][1], 0)

    def test_the_plan_is_the_one_without_the_new_step(self):
        for withdrawn in ((), ("codex",), ("claude",), ("codex", "opencode"), TOOLS_WITH_LINKS):
            with self.subTest(withdrawn=withdrawn):
                self.withdraw(*withdrawn)
                with mock.patch(f"{PLAN}._settle_dependents", lambda ops, *_: ops):
                    plain = self.plan()
                self.assertEqual(self.plan(), plain)

    def test_a_creation_or_an_unchanged_target_is_not_a_change(self):
        created = Link(self.env.home / "new" / "one", self.shared, "link")
        with mock.patch.object(fsops, "same_target") as same:
            self.assertFalse(links.breaks(created))
        same.assert_not_called()
        self.assertFalse(links.breaks(Link(self.entry, self.shared, "same")))
        self.assertTrue(links.breaks(Link(self.entry, None, "remove")))
        self.assertTrue(links.breaks(Link(self.entry, self.root, "retarget")))


class LockTests(ChainCase):
    """What was confirmed is checked again under the lock and right before each step."""

    def layout(self) -> Path:
        """`E` -> `X` -> `C` -> `S`, with `X` a link of the person's own."""
        between = self.root / "between"
        fsops.create_dir_link(between, self.claude)
        point(self.entry, between)
        return between

    def test_the_way_of_a_repair_that_changed_at_the_prompt(self):
        between = self.layout()
        self.withdraw("claude", "codex")
        self.assert_refused(
            lambda: point(between, self.shared), says="no longer leads through"
        )

    def test_a_repair_entry_that_changed_at_the_prompt(self):
        point(self.entry, self.claude)
        self.withdraw("claude", "codex")
        other = self.skill(self.root / "elsewhere" / "one")
        for change in (lambda: point(self.entry, self.shared), lambda: point(self.entry, other)):
            with self.subTest(change=change):
                point(self.entry, self.claude)
                self.assert_refused(change, says="changed since it was planned")

    def test_a_new_entry_through_a_removed_one_at_the_prompt(self):
        self.withdraw("codex", "opencode")
        self.assert_refused(
            lambda: point(self.claude, self.entry), says="a tool now reaches a skill through"
        )

    def test_an_entry_that_cannot_be_read_any_more_at_the_prompt(self):
        self.withdraw("codex", "opencode")
        real = links.passes

        def passes(path, **options):
            if Path(path) == self.claude:
                raise LinkError(f"{path} cannot be followed (PermissionError)")
            return real(path, **options)

        patched = mock.patch.object(links, "passes", passes)
        self.addCleanup(mock.patch.stopall)
        self.assert_refused(patched.start, says="cannot be told any more whether")

    def test_a_new_entry_made_after_the_check_of_the_batch(self):
        self.withdraw("codex", "opencode")
        real = preflight.check_batch

        def check_batch(*args, **kwargs):
            real(*args, **kwargs)
            point(self.claude, self.entry)

        home = literal(self.env.home)
        with mock.patch.object(preflight, "check_batch", check_batch):
            out = self.run_sync(expect=1)
        self.assertIn("a tool now reaches a skill through", out)
        self.assertIn("everything this run changed was put back", out)
        self.assertTrue(os.path.lexists(self.entry))
        rel = self.entry.relative_to(self.env.home).as_posix()
        self.assertEqual(literal(self.env.home)[rel], home[rel])

    def test_a_place_that_the_run_writes_itself_is_no_new_dependent(self):
        other = self.skill(self.root / "elsewhere" / "one")
        wants = [
            WantedLink(self.claude, other, ItemRef("claude", Kind.SKILLS, "one")),
            WantedLink(self.entry, self.shared, ItemRef("codex", Kind.SKILLS, "one")),
        ]
        # `C` first, while `E` still leads through it and wants another folder
        ops = [Link(w.link, w.target, "relink", claims=(w.ref,), consumers=(w,)) for w in wants]
        point(self.entry, self.claude)
        apply_plan(self.env, Plan(ops), label="test", wanted_links=lambda: wants)
        self.assertTrue(leads_to(self.claude, other))
        self.assertTrue(leads_to(self.entry, self.shared))

    def test_a_repair_whose_way_changes_after_the_check_of_the_batch(self):
        between = self.layout()
        self.withdraw("claude", "codex")
        real = preflight.check_batch

        def check_batch(*args, **kwargs):
            real(*args, **kwargs)
            point(between, self.shared)

        with mock.patch.object(preflight, "check_batch", check_batch):
            out = self.run_sync(expect=1)
        self.assertIn("StaleError", out)
        self.assertIn("no longer leads through", out)
        self.assertTrue(os.path.lexists(self.claude))

    def test_a_repair_whose_folder_changes_after_the_check_of_the_batch(self):
        point(self.entry, self.claude)
        self.withdraw("claude", "codex")
        other = self.skill(self.root / "elsewhere" / "one")
        real = preflight.check_batch

        def check_batch(*args, **kwargs):
            real(*args, **kwargs)
            point(self.claude, other)  # the way still passes `C`, to another folder

        with mock.patch.object(preflight, "check_batch", check_batch):
            out = self.run_sync(expect=1)
        self.assertIn("StaleError", out)
        self.assertTrue(leads_to(self.entry, self.claude))


class ResolveChainTests(ResolveCase):
    def setUp(self) -> None:
        super().setUp()
        self.source(skills=("one", "two"))
        self.sync()
        skills = self.env.home / ".claude" / "skills"
        self.entry = self.env.home / ".agents" / "skills" / "one"
        self.claude, self.other = skills / "one", skills / "two"
        self.shared = self.env.config_dir / "skills" / "two"

    def test_resolve_blocks_a_removal_that_another_tool_leads_through(self):
        point(self.entry, self.claude)
        self.source(skills=("one", "two"), exclude={"claude": ["one"]})
        before = self.files()
        ref = self.id("claude", "one", Kind.SKILLS)
        data = self.preview("claude", "--item", ref, expect=3)
        self.assertNotIn("import", data["choices"][0]["actions"])
        reasons = " ".join(b["reason"] for b in data["blockers"])
        self.assertIn("Run `all-agents sync`, which settles both", reasons)
        self.assertNotIn(str(self.env.home).replace("\\", "\\\\"), json.dumps(data))
        code, out, err = self.run_command("resolve", "--tool", "claude", "--item", ref)
        self.assertEqual(code, 3, out + err)
        self.assertEqual(self.files(), before)

    def through_the_wrong_entry(self) -> Path:
        """Claude Code's `two` leads through its own `one`, which leads to the folder of `two`."""
        between = self.root / "between"
        point(self.claude, self.shared)
        fsops.create_dir_link(between, self.claude)
        point(self.other, between)
        return between

    def apply_shared(self, answer="y") -> tuple[int, str, str]:
        ref = self.id("claude", "one", Kind.SKILLS)
        actions = self.preview("claude", "--item", ref)["choices"][0]["actions"]
        number = str(actions.index("apply-shared") + 1)
        return self.resolve("claude", "--item", ref, answers=[number, answer])

    def test_resolve_repairs_an_entry_of_the_tool_with_another_name(self):
        self.through_the_wrong_entry()
        code, out, err = self.apply_shared()
        self.assertEqual(code, 0, out + err)
        self.assertIn("point it straight at the shared skill folder", out)
        self.assertNotIn(str(self.env.home), out + err)
        self.assertTrue(leads_to(self.other, self.shared))
        self.assertTrue(leads_to(self.claude, self.env.config_dir / "skills" / "one"))

    def test_a_way_that_changes_at_the_prompt_ends_resolve_as_stale(self):
        between = self.through_the_wrong_entry()
        operations = self.operations()

        def change() -> str:
            point(between, self.shared)
            return "y"

        code, out, err = self.apply_shared(change)
        self.assertEqual(code, 4, out + err)
        self.assertIn("nothing was written", err)
        self.assertTrue(leads_to(self.claude, self.shared))
        self.assertEqual(self.operations(), operations)

    def test_a_way_that_changes_after_the_check_of_the_batch_ends_resolve_as_stale(self):
        between = self.through_the_wrong_entry()
        real = preflight.check_batch

        def check_batch(*args, **kwargs):
            real(*args, **kwargs)
            point(between, self.shared)

        with mock.patch.object(preflight, "check_batch", check_batch):
            code, out, err = self.apply_shared()
        self.assertEqual(code, 4, out + err)
        self.assertIn("no longer leads through", err)
        self.assertTrue(leads_to(self.claude, self.shared))
        self.assertEqual(journal.find_unfinished(self.env.state_dir), [])


# -- `links.passes` in a temporary folder ---------------------------------------------------------


class PassesTests(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory(prefix="osaa-passes-")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        if not can_make_dir_link(self.root):
            self.skipTest("this machine cannot create a directory link")
        self.end = self.folder("end")

    def folder(self, name: str) -> Path:
        path = self.root / name
        path.mkdir(parents=True)
        return path

    def link(self, name: str, target: Path) -> Path:
        path = self.root / name
        fsops.create_dir_link(path, target)
        return path

    def keys(self, *paths: Path) -> set[str]:
        return {fsops.entry_key(path) for path in paths}

    def test_absolute_hops(self):
        first = self.link("first", self.end)
        second = self.link("second", first)
        way = links.passes(second)
        self.assertTrue(self.keys(first, self.end) <= set(way))
        self.assertNotIn(fsops.entry_key(second), way)

    def test_a_link_in_the_middle_of_a_target_is_followed(self):
        inner = self.folder("real/one")
        middle = self.link("middle", inner.parent)
        entry = self.link("entry", middle / "one")
        self.assertTrue(self.keys(middle, inner) <= set(links.passes(entry)))

    def test_a_missing_end_stops_the_way(self):
        target = self.folder("gone")
        entry = self.link("entry", target)
        target.rmdir()
        way = links.passes(entry)  # no error: what is gone ends it
        self.assertEqual(way[-1], fsops.entry_key(self.root))
        self.assertEqual(links.passes(self.root / "nothing"), ())

    def test_more_than_forty_links_are_refused(self):
        # macOS follows at most 32 links, so `create_dir_link`, which checks that its target is a
        # folder, cannot make the later hops there: on POSIX they are made as plain symlinks.
        previous = self.end
        for number in range(41):
            path = self.root / f"hop{number}"
            if fsops.IS_WINDOWS:
                fsops.create_dir_link(path, previous)
            else:
                os.symlink(previous, path, target_is_directory=True)
            previous = path
        with self.assertRaises(LinkError) as raised:
            links.passes(previous)
        self.assertIn("more than 40 links", str(raised.exception))
        self.assertEqual(links.passes(self.root / "hop39")[-1], fsops.entry_key(self.end))

    def test_a_step_is_turned_down_only_when_it_can_be_none_of_the_entries(self):
        one, other = self.root / "one", self.root / "other"
        for folder in (one, other):
            folder.mkdir()
        same, another = os.lstat(one), os.lstat(other)
        can_be = links._can_be_one_of([one])
        self.assertTrue(can_be("ONE", another))  # the same name but for its case
        self.assertTrue(can_be("alias", same))  # the same file under another name
        self.assertFalse(can_be("other", another))

    def test_a_loop_is_refused(self):
        a = self.link("a", self.end)
        b = self.link("b", a)
        fsops.remove_link(a)
        if fsops.IS_WINDOWS:
            fsops.create_junction(a, b)
        else:
            os.symlink(b, a)
        with self.assertRaises(LinkError) as raised:
            links.passes(b)
        self.assertIn("goes round in a circle", str(raised.exception))

    def test_an_entry_that_cannot_be_read_is_refused(self):
        entry = self.link("entry", self.end)
        with mock.patch.object(os, "lstat", side_effect=PermissionError(13, "denied")):
            with self.assertRaises(LinkError) as raised:
                links.passes(entry)
        self.assertIn("PermissionError", str(raised.exception))

    @unittest.skipUnless(WINDOWS, "Windows only")
    def test_junctions_with_a_long_path_prefix(self):
        first = self.link("first", self.end)
        entry = self.root / "entry"
        fsops.create_junction(entry, "\\\\?\\" + str(first))
        self.assertTrue(self.keys(first, self.end) <= set(links.passes(entry)))

    @unittest.skipUnless(not WINDOWS or fsops.can_create_symlinks(), "no symlinks here")
    def test_a_relative_link_inside_a_linked_folder(self):
        real = self.folder("deep/real")
        alias = self.link("alias", real)
        os.symlink(relative_to(alias, self.end), real / "entry", target_is_directory=True)
        self.assertTrue(os.path.samefile(alias / "entry", self.end))
        self.assertIn(fsops.entry_key(self.end), links.passes(alias / "entry"))


if __name__ == "__main__":
    unittest.main()
