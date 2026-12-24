"""`delete_authority` and `disown` of the engine (docs/decisions/0027). No command uses them yet."""

import hashlib
import json
import unicodedata
import unittest
from dataclasses import replace
from unittest import mock

import _bootstrap  # noqa: F401  (adds src/ to sys.path)
from engine_support import EngineCase, FakeTool, can_make_dir_link
from one_setup_all_agents.commands._cli import cli_observer
from one_setup_all_agents.engine import fsops, journal, preflight
from one_setup_all_agents.engine.apply import apply_plan
from one_setup_all_agents.engine.clistep import CliObserver, fingerprint
from one_setup_all_agents.engine.errors import ApplyError, PlanError
from one_setup_all_agents.engine.undo import undo
from one_setup_all_agents.model import (
    UNKNOWN,
    DeleteAuthority,
    EditFile,
    ItemRef,
    Kind,
    Link,
    OwnedView,
    Plan,
    WantedLink,
)

ITEM, OTHER = (ItemRef("example", Kind.MCP, name) for name in ("item", "other"))
SKILL = ItemRef("codex", Kind.SKILLS, "demo")
SAME_SKILL = ItemRef("opencode", Kind.SKILLS, "demo")


class GrantCase(EngineCase):
    def setUp(self) -> None:
        super().setUp()
        self.fake = self.tool()
        self.observer = self.fake.observer

    def grant(self, op, ref: ItemRef) -> DeleteAuthority:
        """What a command records when it shows the item to a person who then agrees."""
        member = fingerprint(self.observer.member(ref))
        return DeleteAuthority(ref, member, preflight.place(op))

    def apply(self, *ops, **kw) -> str | None:
        kw = {"label": "resolve", "run_cli": self.fake, "observer": self.observer, **kw}
        return apply_plan(self.env, Plan(list(ops)), **kw)

    def undo(self) -> None:
        undo(self.env, run_cli=self.fake, observer=self.observer)

    def owned(self) -> set:
        return journal.owned_items(self.state)

    def refused(self, says: str, *ops, **kw) -> None:
        """Nothing runs and no operation is opened."""
        items, listing, calls = dict(self.fake.items), self.listing(), list(self.fake.calls)
        with self.assertRaisesRegex(PlanError, says):
            self.apply(*ops, **kw)
        self.assertEqual((self.fake.items, self.listing()), (items, listing))
        self.assertEqual(self.fake.calls, calls)
        self.assertEqual(journal.list_operations(self.state), [])


class CommandTests(GrantCase):
    def setUp(self) -> None:
        super().setUp()
        self.op = self.fake.step(
            ["tool", "remove", "item"],
            ["tool", "add", "item"],
            "remove item",
            item=ITEM,
            old="mine",
            new=None,
            releases=(ITEM,),
        )
        self.permit = self.grant(self.op, ITEM)

    def test_the_item_is_deleted_and_an_undo_brings_it_back_unowned(self):
        self.apply(self.op, delete_authority=[self.permit])
        self.assertEqual((self.fake.items, self.owned()), ({}, set()))
        op = journal.load(self.state, journal.list_operations(self.state)[0]["id"])
        self.assertEqual(op.data["tables"], {}, "it never was ours")
        self.undo()
        self.assertEqual((self.fake.items, self.owned()), ({ITEM: b"mine"}, set()))

    def test_without_the_permission_it_is_refused(self):
        self.refused("that all-agents does not own", self.op)

    def test_an_item_that_is_not_as_it_was_shown(self):
        for member in (b"changed", None):
            with self.subTest(member=member):
                self.fake.put(ITEM, member)
                op = replace(self.op, before=fingerprint(member))  # only the permission is older
                self.refused("it is not as it was shown", op, delete_authority=[self.permit])

    def test_an_item_that_cannot_be_read(self):
        unknown = replace(self.observer, member=lambda _ref: UNKNOWN)
        for observer in (None, unknown):
            kw = {"delete_authority": [self.permit], "observer": observer}
            self.refused("or it cannot be read", self.op, **kw)
        for member in (UNKNOWN, None):  # a permission for nothing that was seen
            observer = replace(self.observer, member=lambda _ref, member=member: member)
            permit = replace(self.permit, member=fingerprint(member))
            self.refused(
                "or it cannot be read", self.op, delete_authority=[permit], observer=observer
            )

    def test_an_item_that_all_agents_owns_by_now(self):
        journal.set_owned(self.state, "example", "mcp", ["item"])
        self.refused("all-agents owns it now", self.op, delete_authority=[self.permit])

    def test_another_place(self):
        moved = replace(self.permit, destination=("cli", "elsewhere", "elsewhere"))
        self.refused("it is in another place now", self.op, delete_authority=[moved])

    def test_exactly_one_removal_and_nothing_else_for_the_item(self):
        says = "needs exactly one step"
        permits = {"delete_authority": [self.permit]}
        self.refused(says, **permits, adopt=(OTHER,))  # no step at all
        add = self.fake.step(
            ["tool", "add", "again"], ["tool", "remove", "again"], "a", item=ITEM, claims=(ITEM,)
        )
        self.refused(says, self.op, add, **permits)  # a replacement
        change = self.fake.step(
            ["tool", "set", "item"], ["tool", "reset"], "c", item=ITEM, old="mine", claims=(ITEM,)
        )
        self.refused(says, change, **permits)  # an edit
        self.refused(says, replace(self.op, subject=OTHER), **permits)  # it removes another one
        change = replace(change, claims=(), releases=(ITEM,))
        self.refused("wants something else for its item", change, **permits)
        self.refused("two permissions", self.op, delete_authority=[self.permit, self.permit])
        self.refused(says, self.op, delete_authority=[replace(self.permit, ref=OTHER)])

    def test_a_command_that_claims_another_item(self):
        """The command removes one item, so nobody made the other one ours."""
        for refs in ((OTHER,), (ITEM, OTHER)):
            op = replace(self.op, claims=refs)
            self.refused("", op, delete_authority=[self.permit])
        op = replace(self.op, claims=(OTHER,))
        self.refused("claims another item too", op, delete_authority=[self.permit])

    def test_a_command_that_releases_another_item(self):
        """Only the granted item, or one that all-agents owns."""
        op = replace(self.op, releases=(ITEM, OTHER))
        self.refused("that all-agents does not own", op, delete_authority=[self.permit])

    def test_it_covers_no_other_item(self):
        more = self.fake.step(
            ["tool", "remove", "other"],
            ["tool", "add", "other"],
            "remove other",
            item=OTHER,
            old="theirs",
            new=None,
            releases=(OTHER,),
        )
        kw = {"delete_authority": [self.permit]}
        self.refused("removes an item of example that all-agents does not own", self.op, more, **kw)

    def test_a_change_after_the_operation_was_opened(self):
        """The item is looked at again right before its removal."""
        first = self.fake.step(["tool", "first"], ["tool", "unfirst"], "first", item=OTHER,
                               claims=(OTHER,))
        real = FakeTool.__call__

        def also_changes_the_item(fake, argv):
            if list(argv) == ["tool", "first"]:
                fake.put(ITEM, b"changed")
            return real(fake, argv)

        with mock.patch.object(FakeTool, "__call__", also_changes_the_item):
            with self.assertRaises(ApplyError) as caught:
                self.apply(first, self.op, delete_authority=[self.permit])
        self.assertIn("it is not as it was shown", str(caught.exception))
        self.assertTrue(caught.exception.reverted)
        self.assertEqual(self.fake.items, {ITEM: b"changed"})
        self.assertNotIn(["tool", "remove", "item"], self.fake.calls)


class FileTests(GrantCase):
    """One entry of a file that all-agents edits itself."""

    def setUp(self) -> None:
        super().setUp()
        self.file = self.write(self.home / "mcp.json", b'{"item": 1, "other": 2}')
        self.observer = CliObserver(
            storage=lambda _ref: self.file,
            member=self.member,
            view=lambda _ref, member, _wanted: OwnedView("file/1", member, None),
        )

    def member(self, ref: ItemRef) -> bytes | None:
        value = json.loads(self.file.read_bytes()).get(ref.key)
        return None if value is None else json.dumps(value).encode()

    def edit(self, *drop: str) -> EditFile:
        old = self.file.read_bytes()
        document = {k: v for k, v in json.loads(old).items() if k not in drop}
        new = json.dumps(document).encode()
        sha = hashlib.sha256(old).hexdigest()
        return EditFile(self.file, lambda _old: new, sha, "remove", releases=(ITEM,))

    def test_delete_and_undo(self):
        before, op = self.file.read_bytes(), self.edit("item")
        self.apply(op, delete_authority=[self.grant(op, ITEM)])
        self.assertEqual(json.loads(self.file.read_bytes()), {"other": 2})
        self.undo()
        self.assertEqual((self.file.read_bytes(), self.owned()), (before, set()))

    def test_a_step_that_does_not_remove_it_fails_and_is_reverted(self):
        before, op = self.file.read_bytes(), self.edit("other")
        with self.assertRaises(ApplyError) as caught:
            self.apply(op, delete_authority=[self.grant(op, ITEM)])
        self.assertIn("the item to delete is still there", str(caught.exception))
        self.assertEqual(self.file.read_bytes(), before)

    def test_without_the_permission(self):
        self.refused("that all-agents does not own", self.edit("item"))

    def test_a_write_that_installs_another_item_as_well(self):
        """What it changes besides the declared items is a duty of its adapter (ADR 0008)."""
        op = replace(self.edit("item"), claims=(OTHER,))
        self.apply(op, delete_authority=[self.grant(op, ITEM)])
        self.assertEqual(self.owned(), {("example", "mcp", "other")})

    def test_a_step_that_claims_the_item_as_well(self):
        op = replace(self.edit("item"), claims=(ITEM,))
        permit = self.grant(op, ITEM)
        self.refused("needs exactly one step", op, delete_authority=[permit])


class LinkTests(GrantCase):
    """A skill link that a person made, in the folder that Codex and OpenCode share."""

    def setUp(self) -> None:
        super().setUp()
        if not can_make_dir_link(self.root):
            self.skipTest("this machine cannot create a directory link")
        self.target, self.elsewhere = self.home / "mine" / "demo", self.home / "other" / "demo"
        for folder in (self.target, self.elsewhere):
            self.write(folder / "SKILL.md", b"demo\n")
        self.entry = self.home / ".agents" / "skills" / "demo"
        self.entry.parent.mkdir(parents=True)
        fsops.create_dir_link(self.entry, self.target)
        self.observer = cli_observer(self.env)
        self.op = Link(self.entry, None, "remove", releases=(SKILL,))
        self.permit = {
            "delete_authority": [self.grant(self.op, SKILL)],
            "wanted_links": lambda: [],
        }

    def test_delete_and_undo(self):
        before = self.listing()
        self.apply(self.op, **self.permit)
        self.assertFalse(self.entry.exists())
        self.undo()
        self.assertEqual((self.listing(), self.owned()), (before, set()))

    def test_without_the_permission(self):
        self.refused("does not record it as owned", self.op, wanted_links=lambda: [])

    def test_a_link_that_leads_elsewhere_now(self):
        fsops.remove_link(self.entry)
        fsops.create_dir_link(self.entry, self.elsewhere)
        self.refused("it is not as it was shown", self.op, **self.permit)

    def test_a_folder_that_became_another_place(self):
        folder = self.entry.parent
        folder.rename(self.home / "moved")
        fsops.create_dir_link(folder, self.home / "moved")
        self.refused("it is in another place now", self.op, **self.permit)

    def test_a_link_that_another_tool_uses(self):
        says = "another tool uses "
        want = WantedLink(self.entry, self.target, SAME_SKILL)
        op = replace(self.op, consumers=(want,))
        self.refused(says, op, **{**self.permit, "wanted_links": lambda: [want]})
        journal.set_owned(self.state, "opencode", "skills", ["demo"])  # also a tool that is off
        self.refused(says, self.op, **self.permit)

    def test_a_link_that_claims_another_item(self):
        other = ItemRef("codex", Kind.SKILLS, "other")
        op = replace(self.op, claims=(other,))
        self.refused("claims another item too", op, **self.permit)
        op = replace(self.op, releases=(SKILL, other))
        self.refused("does not record it as owned", op, **self.permit)

    def test_an_owner_that_writes_the_name_in_another_way(self):
        """The place on disk decides, not the spelling: another tool owns this very entry."""
        spellings = ["DEMO"] if self.entry.with_name("DEMO").exists() else []
        for name in spellings:
            with self.subTest(name=name):
                journal.set_owned(self.state, "opencode", "skills", [name])
                self.refused("another tool uses ", self.op, **self.permit)
        journal.set_owned(self.state, "opencode", "skills", ["demo-2"])  # another place
        self.apply(self.op, **self.permit)
        self.assertFalse(self.entry.exists())

    def test_an_owner_that_writes_an_accent_in_another_way(self):
        """macOS finds one entry by both ways to write the letter."""
        one, two = "caf\u00e9", "cafe\u0301"
        real = fsops.entry_key

        def entry_key(path):
            return real(path.with_name(unicodedata.normalize("NFD", path.name)))

        op = replace(self.op, link=self.entry.with_name(one))
        with mock.patch.object(preflight.fsops, "entry_key", entry_key):
            found = preflight.owners(op, {("opencode", "skills", two)}, self.observer)
        self.assertEqual(found, [replace(SAME_SKILL, key=two)])

    def test_an_owner_whose_name_differs_only_in_case_on_a_disk_that_tells_them_apart(self):
        real = fsops.entry_key

        def entry_key(path):  # as on a disk where `demo` and `DEMO` are two entries
            return f"{real(path)}|{path.name}"

        journal.set_owned(self.state, "opencode", "skills", ["DEMO"])
        with mock.patch.object(preflight.fsops, "entry_key", entry_key):
            owned = self.owned()
            self.assertEqual(preflight.owners(self.op, owned, self.observer), [])

    def test_a_tool_that_wants_the_link_after_the_operation_was_opened(self):
        want = WantedLink(self.entry, self.target, SAME_SKILL)
        answers = iter([[], [want]])
        with self.assertRaisesRegex(ApplyError, "are not the same any more"):
            self.apply(self.op, **{**self.permit, "wanted_links": lambda: next(answers)})
        self.assertTrue(self.entry.exists())
        self.assertEqual(self.owned(), set())

    def test_an_owner_whose_folder_is_not_known(self):
        journal.set_owned(self.state, "opencode", "skills", ["demo"])
        real = self.observer.storage
        observer = replace(
            self.observer, storage=lambda ref: None if ref == SAME_SKILL else real(ref)
        )
        self.refused("another tool uses ", self.op, **{**self.permit, "observer": observer})

    def test_nobody_asked_who_uses_it(self):
        self.refused("another tool uses ", self.op, **{**self.permit, "wanted_links": None})

    def test_a_real_folder_is_never_deleted_as_a_link(self):
        fsops.remove_link(self.entry)
        self.write(self.entry / "SKILL.md", b"mine\n")
        permit = {**self.permit, "delete_authority": [self.grant(self.op, SKILL)]}
        self.refused("", self.op, **permit)

    def test_it_is_no_right_to_replace(self):
        for refs in ({"claims": (SKILL,)}, {"releases": (SKILL,)}):
            op = Link(self.entry, self.elsewhere, "replace", **refs)
            self.refused("needs exactly one step", op, **self.permit)


class DisownTests(GrantCase):
    def setUp(self) -> None:
        super().setUp()
        journal.set_owned(self.state, "example", "mcp", ["item", "other"])
        self.fake.put(OTHER, b"there")

    def test_an_absent_item_is_given_up_and_an_undo_takes_it_back(self):
        before = journal.tables(self.state)
        self.assertIsNotNone(self.apply(disown=[ITEM]))
        self.assertEqual(self.owned(), {("example", "mcp", "other")})
        op = journal.load(self.state, journal.list_operations(self.state)[0]["id"])
        self.assertEqual((op.entries, op.data["affected"]), ([], [{"tool": "example", "kind": "mcp"}]))
        self.undo()
        self.assertEqual(journal.tables(self.state), before)

    def test_it_must_be_proven_absent(self):
        says = "it is not proven that the tool has it no more"
        self.refused(says, disown=[OTHER])
        self.refused(says, disown=[ITEM], observer=None)
        unknown = replace(self.observer, member=lambda _ref: UNKNOWN)
        self.refused(says, disown=[ITEM], observer=unknown)

    def test_only_an_owned_item(self):
        self.refused("does not own it", disown=[replace(ITEM, key="never")])

    def test_not_together_with_a_change_of_it(self):
        add = self.fake.step(["tool", "add"], ["tool", "remove"], "add", item=ITEM, claims=(ITEM,))
        self.refused("given up and changed in one run", add, disown=[ITEM])
        self.refused("given up and changed in one run", disown=[ITEM], adopt=[ITEM])

    def test_an_item_that_appears_during_the_run(self):
        third = replace(ITEM, key="third")
        add = self.fake.step(["tool", "add"], ["tool", "remove"], "add", item=third, claims=(third,))
        real = FakeTool.__call__

        def also_makes_the_item(fake, argv):
            fake.put(ITEM, b"back")
            return real(fake, argv)

        with mock.patch.object(FakeTool, "__call__", also_makes_the_item):
            with self.assertRaises(ApplyError) as caught:
                self.apply(add, disown=[ITEM])
        self.assertIn("it is not proven", str(caught.exception))
        self.assertIn(("example", "mcp", "item"), self.owned())


if __name__ == "__main__":
    unittest.main()
