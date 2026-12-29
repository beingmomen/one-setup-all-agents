"""The pure drift classifier and its rows (docs/decisions/0024): no home, no tool, no I/O."""

import hashlib
import io
import json
import unittest
from pathlib import Path
from unittest.mock import patch

import _bootstrap  # noqa: F401  (adds src/ to sys.path)
from one_setup_all_agents.context import CommandContext
from one_setup_all_agents.drift import report
from one_setup_all_agents.drift.classify import classify, classify_kind, state_of
from one_setup_all_agents.drift.model import Action, Item, ItemId, Recommendation, State, item_id
from one_setup_all_agents.engine.fsops import entry_key
from one_setup_all_agents.model import (
    UNKNOWN,
    Conflict,
    EditFile,
    Env,
    ItemRef,
    Kind,
    Link,
    McpServer,
    OwnedView,
    Plan,
    RunCli,
    Transfer,
    Unsupported,
)
from one_setup_all_agents.ui import say_json

MCP, SKILLS = Kind.MCP, Kind.SKILLS
SHARED = Path("shared") / "demo"


def item(name="demo", member=b"x", local=b"x", desired=b"x", *, tool="one", kind=MCP, **more):
    ref = ItemRef(tool, kind, name)
    if member is None:
        local = None
    return Item(ref, member, OwnedView("demo/1", local, desired), more.pop("owned", False), **more)


def edit(*, claims=(), releases=()):
    return EditFile(Path("f"), lambda old: b"", None, "any text", claims=claims, releases=releases)


def rows(items, *ops, unfinished=False):
    kinds = {(i.ref.tool, i.ref.kind) for i in items} | {("one", MCP)}
    return classify(items, Plan(list(ops)), kinds=kinds, unfinished=unfinished)


class StateTests(unittest.TestCase):
    def test_protected_local_member_does_not_offer_removal(self):
        held = item(desired=None, owned=True)
        conflict = Conflict("one", MCP, "demo", "blocked", subject=held.ref, disable_blocked=True)
        for unfinished, advice in ((False, Recommendation.INSPECT), (True, Recommendation.RECOVER)):
            (row,) = rows([held], conflict, unfinished=unfinished)
            self.assertEqual((row.state, row.action), (State.LOCAL_ONLY, Action.NONE))
            self.assertEqual(row.recommendation, advice)

    def test_every_pair_of_sides(self):
        for expected, member, local, desired in (
            (None, None, None, None),
            (None, b"r", b"a", b"a"),
            (State.LOCAL_ONLY, b"r", b"a", None),
            (State.LOCAL_ONLY, b"r", UNKNOWN, None),  # it is there, whatever it holds
            (State.SHARED_ONLY, None, None, b"a"),
            (State.SHARED_ONLY, None, None, UNKNOWN),
            (State.DIFFERENT, b"r", b"a", b"b"),
            (State.UNREADABLE, UNKNOWN, UNKNOWN, b"a"),
            (State.UNREADABLE, UNKNOWN, UNKNOWN, None),
            (State.UNREADABLE, b"r", UNKNOWN, b"a"),
            (State.UNREADABLE, b"r", b"a", UNKNOWN),
        ):
            with self.subTest(member=member, local=local, desired=desired):
                self.assertIs(state_of(item(member=member, local=local, desired=desired)), expected)

    def test_two_unknown_sides_are_not_equal(self):
        self.assertFalse(OwnedView("demo/1", UNKNOWN, UNKNOWN).agrees)
        self.assertTrue(OwnedView("demo/1", None, None).agrees)


class ActionTests(unittest.TestCase):
    def only(self, items, *ops, **options):
        found = rows(items, *ops, **options)
        self.assertEqual(len(found), 1, found)
        return found[0]

    def test_the_direction_comes_from_claims_releases_and_presence(self):
        absent = item("a", member=None, desired=b"n")
        changed = item("b", local=b"o", desired=b"n", owned=True)
        gone = item("c", desired=None, owned=True)
        op = edit(claims=(absent.ref, changed.ref), releases=(gone.ref,))
        found = {r.ref.key: r for r in rows([absent, changed, gone], op)}
        self.assertEqual(
            {k: (r.state, r.action) for k, r in found.items()},
            {
                "a": (State.SHARED_ONLY, Action.ADD),
                "b": (State.DIFFERENT, Action.UPDATE),
                "c": (State.LOCAL_ONLY, Action.REMOVE),
            },
        )
        self.assertEqual({r.recommendation for r in found.values()}, {Recommendation.SYNC})

    def test_a_replacement_by_two_commands_is_one_update(self):
        it = item(local=b"o", desired=b"n", owned=True)
        remove = RunCli(["x", "remove"], ["x"], "remove", affected=(("one", MCP),))
        add = RunCli(["x", "add"], ["x"], "add", claims=(it.ref,))
        self.assertIs(self.only([it], remove, add).action, Action.UPDATE)

    def test_a_conflict_blocks_its_own_item_and_hides_no_other(self):
        blocked, free = item("a", local=b"o", desired=b"n"), item("b", member=None, desired=b"n")
        conflict = Conflict("one", MCP, "***", "demo reason", subject=blocked.ref)
        found = {r.ref.key: r for r in rows([blocked, free], conflict, edit(claims=(free.ref,)))}
        self.assertEqual(found["a"].blockers, ("demo reason",))
        self.assertIs(found["a"].action, Action.NONE)
        self.assertIs(found["a"].recommendation, Recommendation.RESOLVE)
        self.assertIs(found["b"].action, Action.ADD)
        self.assertEqual(found["b"].blockers, ())

    def test_a_blocker_on_an_equal_item_is_an_issue_only_row(self):
        it = item(owned=True)
        row = self.only([it], Conflict("one", MCP, "demo", "demo reason"))
        self.assertEqual((row.state, row.ref, row.owned), (None, it.ref, True))
        self.assertTrue(row.needs_attention)

    def test_an_equal_item_and_an_unsupported_kind_give_no_row(self):
        self.assertEqual(rows([item()], Unsupported("one", MCP, "no place for it")), [])

    def test_a_conflict_that_names_no_known_item_becomes_a_kind_wide_row(self):
        row = self.only([], Conflict("one", MCP, "some words", "demo reason"))
        self.assertEqual((row.ref, row.owned, row.state), (None, None, None))
        self.assertEqual(row.blockers, ("demo reason",))

    def test_a_local_item_is_reported_and_needs_no_attention(self):
        row = self.only([item(desired=None)])
        self.assertEqual((row.state, row.action), (State.LOCAL_ONLY, Action.NONE))
        self.assertIs(row.recommendation, Recommendation.NONE)
        self.assertFalse(row.needs_attention)

    def test_an_excluded_item_is_reported_only_when_owned(self):
        self.assertEqual(rows([item(desired=None, excluded=True)]), [])
        self.assertEqual(len(rows([item(desired=None, excluded=True, owned=True)])), 1)

    def test_an_item_with_an_unusable_name_becomes_a_kind_wide_row(self):
        for name in ("a\0b", "a\ud800"):
            with self.subTest(name=ascii(name)):
                row = self.only([item(name, desired=None)])
                self.assertIsNone(row.ref)
                self.assertIs(row.state, State.UNREADABLE)

    def test_nothing_is_recommended_before_the_recovery(self):
        it = item(member=None, desired=b"n")
        row = self.only([it], edit(claims=(it.ref,)), unfinished=True)
        self.assertEqual((row.action, row.recommendation), (Action.ADD, Recommendation.RECOVER))
        row = self.only([item(desired=None)], unfinished=True)
        self.assertIs(row.recommendation, Recommendation.NONE)


class SharedLinkTests(unittest.TestCase):
    """Two tools read one skills folder, so one tool's op reaches the other's item."""

    def pair(self, one: dict, two: dict):
        return [
            item(tool=tool, kind=SKILLS, place=entry_key(SHARED), **sides)
            for tool, sides in (("one", one), ("two", two))
        ]

    def test_a_kept_link_moves_only_the_ownership(self):
        leaving, staying = self.pair({"desired": None, "owned": True}, {"owned": True})
        keep = Transfer(
            SHARED, Path("s"), "keep", claims=(staying.ref,), releases=(leaving.ref,)
        )
        found = rows([leaving, staying], keep)
        self.assertEqual([r.ref for r in found], [leaving.ref])  # the other one is equal
        self.assertIs(found[0].action, Action.NONE)
        self.assertIs(found[0].recommendation, Recommendation.SYNC)
        self.assertTrue(found[0].is_ledger_only)
        self.assertFalse(found[0].needs_attention)

    def test_a_removal_by_one_tool_is_a_removal_for_the_other_reader(self):
        owner, reader = self.pair({"desired": None, "owned": True}, {"desired": None})
        found = rows([owner, reader], Link(SHARED, None, "withdraw", releases=(owner.ref,)))
        self.assertEqual([r.action for r in found], [Action.REMOVE, Action.REMOVE])

    def test_a_relink_that_takes_over_a_withdrawal_updates_both(self):
        leaving, staying = self.pair({"desired": None, "owned": True}, {"local": b"o"})
        relink = Link(SHARED, Path("s"), "r", claims=(staying.ref,), releases=(leaving.ref,))
        found = rows([leaving, staying], relink)
        self.assertEqual([r.action for r in found], [Action.UPDATE, Action.UPDATE])


class KindRowTests(unittest.TestCase):
    """The compatibility row of an adapter that cannot tell its items apart."""

    def row(self, *ops, present=()):
        return classify_kind("one", MCP, Plan(list(ops)), present, unfinished=False)

    def test_the_combined_direction(self):
        a, b = ItemRef("one", MCP, "a"), ItemRef("one", MCP, "b")
        for expected, op, present in (
            (Action.ADD, edit(claims=(a, b)), ()),
            (Action.UPDATE, edit(claims=(a,)), ("a",)),
            (Action.REMOVE, edit(releases=(a,)), ("a",)),
            (Action.UPDATE, edit(claims=(a,), releases=(b,)), ("b",)),
            (Action.UPDATE, Link(SHARED, Path("s"), "keep", releases=(a,)), ("a",)),
        ):
            with self.subTest(expected=expected):
                row = self.row(op, present=present)
                self.assertEqual((row.ref, row.owned, row.state), (None, None, None))
                self.assertIs(row.action, expected)

    def test_a_conflict_and_a_change_share_the_row(self):
        op = edit(claims=(ItemRef("one", MCP, "a"),))
        row = self.row(op, Conflict("one", MCP, "b", "demo reason"))
        self.assertEqual((row.action, row.blockers), (Action.ADD, ("demo reason",)))

    def test_nothing_to_do_gives_no_row(self):
        other = edit(claims=(ItemRef("two", MCP, "a"),))
        self.assertIsNone(self.row(other, Unsupported("one", MCP, "gap")))


class ItemIdTests(unittest.TestCase):
    REF = ItemRef("one", MCP, "demo")

    def test_the_recipe(self):
        text = "global\0one\0mcp\0demo"
        self.assertEqual(item_id(self.REF), hashlib.sha256(text.encode("utf-8")).hexdigest()[:16])
        self.assertRegex(item_id(self.REF), r"\A[0-9a-f]{16}\Z")

    def test_nul_is_refused(self):
        for ref in (ItemRef("one", MCP, "a\0b"), ItemRef("one\0mcp", MCP, "a")):
            with self.assertRaises(ValueError):
                item_id(ref)

    def test_it_survives_the_output_mask_and_other_text_does_not(self):
        out = io.StringIO()
        env = Env(Path("h"), "linux", {}, Path("c"), Path("s"))
        value = item_id(self.REF)
        with patch("one_setup_all_agents.ui.mask_text", return_value="***"):
            say_json(CommandContext(env=env, out=out, err=out), [value, "" + value])
        self.assertEqual(json.loads(out.getvalue()), [value, "***"])

    def test_only_item_id_makes_the_type(self):
        self.assertIs(type(item_id(self.REF)), ItemId)


class ReportTests(unittest.TestCase):
    def test_values_are_masked_before_the_diff_is_formatted(self):
        secret = "ghp_" + "a1" * 12
        server = McpServer("demo", command="demo-cmd", args=("--token", "hunter2", secret))
        lines = "\n".join(report.server_lines(server, str))
        self.assertNotIn("hunter2", lines)
        self.assertNotIn(secret, lines)
        self.assertIn("demo-cmd", lines)

    def test_a_long_token_inside_a_line_of_text_is_masked(self):
        token = "a1b2c3d4e5f6g7h8i9j0k1l2m3n4o5p6"
        self.assertEqual(report.text_lines(f'use "{token}" here'), ['use "***" here'])

    def test_the_home_folder_is_shortened_before_json_escapes_it(self):
        server = McpServer("demo", command="C:\\home\\demo\\x.exe")
        lines = report.server_lines(server, lambda text: text.replace("C:\\home\\demo", "~"))
        self.assertIn('"command": "~\\\\x.exe"', "\n".join(lines))

    def test_a_difference_that_masking_hides_is_still_said(self):
        self.assertEqual(report.diff_lines(["***"], ["***"]), [report.HIDDEN_DIFFERENCE])

    def test_a_name_cannot_start_a_new_line(self):
        found = rows([item("a\nblocked: b", desired=None)])
        self.assertEqual(report.summary_lines(found), ["only in this tool: a\\nblocked: b"])


if __name__ == "__main__":
    unittest.main()
