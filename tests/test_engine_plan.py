"""engine/plan.py: build_plan merges the adapters' ops; render_plan shows them with secrets masked."""

import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

import _bootstrap  # noqa: F401  (adds src/ to sys.path)
from engine_support import EngineCase, can_make_dir_link
from example_adapter import ExampleAdapter, ExampleCliAdapter, FakeExampleCli
from one_setup_all_agents.adapters import get_adapter
from one_setup_all_agents.commands._cli import cli_observer
from one_setup_all_agents.engine import journal
from one_setup_all_agents.engine.apply import apply_plan
from one_setup_all_agents.engine.plan import (
    DesiredState,
    build_plan,
    merge_links,
    plan_items,
    render_plan,
)
from one_setup_all_agents.engine.revert import revert_operation
from one_setup_all_agents.model import (
    INSTRUCTIONS_KEY,
    Conflict,
    EditFile,
    HeaderRef,
    ItemRef,
    Kind,
    Link,
    McpServer,
    OwnedView,
    Plan,
    RunCli,
    SkillRef,
    Transfer,
    Unsupported,
    WantedLink,
)

SERVER = McpServer(
    "demo-server", command="demo-cmd", args=("--flag",), env=(("DEMO_MODE", "test"),)
)


class SharedSkillsAdapter(ExampleAdapter):
    """A second tool that reads the same skills folder as `example` (the shared agents folder)."""

    id = "shared"
    label = "Shared"

    def paths(self, env, scope):
        base = super().paths(env, scope)
        return replace(base, skills_dir=env.home / ".example" / "skills")


class PlanCase(EngineCase):
    def skill(self, name):
        folder = self.env.config_dir / "skills" / name
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "SKILL.md").write_text(f"---\nname: {name}\n---\n", "utf-8")
        return SkillRef(name, folder)

    def desired(self):
        return DesiredState(
            instructions="# Demo\n", mcp={"demo-server": SERVER}, skills=[self.skill("demo-skill")]
        )


    def apply(self, plan, label):
        """Apply through the engine, which reads the items back through their adapters."""
        made_up = {adapter.id: adapter for adapter in (ExampleAdapter(), SharedSkillsAdapter())}

        def find(tool):
            return made_up.get(tool) or get_adapter(tool)

        return apply_plan(self.env, plan, label=label, observer=cli_observer(self.env, find))


class BuildPlanTests(PlanCase):
    def test_disable_protects_approved_removal_with_no_wanted_member(self):
        adapter = get_adapter("claude")
        state = DesiredState(mcp={}, mcp_disabled_here=frozenset({"held", "outside"}))
        with patch.object(adapter, "plan_mcp", wraps=adapter.plan_mcp) as spy:
            plan = plan_items(self.env, adapter, Kind.MCP, state, ["held"], {})
        spy.assert_not_called()
        (conflict,) = plan.conflicts
        self.assertEqual(conflict.subject, ItemRef("claude", Kind.MCP, "held"))
        self.assertFalse(plan.work)

    def test_the_ops_of_every_kind_are_collected_in_a_fixed_order(self):
        plan = build_plan(self.env, [ExampleAdapter()], self.desired())
        kinds = [
            op.claims[0].kind if not isinstance(op, Unsupported) else op.kind
            for op in plan.ops
            if isinstance(op, (EditFile, Link, Unsupported))
        ]
        self.assertEqual(
            kinds,
            [Kind.INSTRUCTIONS, Kind.MCP, Kind.SKILLS, Kind.HOOKS, Kind.PERMISSIONS, Kind.MEMORY],
        )
        self.assertEqual(len(plan.executable), 3)

    def test_unsupported_kinds_are_in_the_plan_and_do_not_make_it_non_empty(self):
        plan = build_plan(self.env, [ExampleAdapter()], DesiredState())
        self.assertEqual({op.kind for op in plan.ops}, {Kind.HOOKS, Kind.PERMISSIONS, Kind.MEMORY})
        self.assertTrue(plan.is_empty)

    def test_a_core_kind_that_is_none_is_not_managed_and_not_asked(self):
        plan = build_plan(self.env, [ExampleAdapter()], DesiredState(instructions="# Demo\n"))
        self.assertEqual(len(plan.executable), 1)

    def test_kinds_limit_what_is_asked(self):
        plan = build_plan(self.env, [ExampleAdapter()], self.desired(), kinds=[Kind.MCP])
        self.assertEqual([type(op) for op in plan.ops], [EditFile])

    def test_owned_comes_from_the_ledger_per_tool_and_kind(self):
        adapter = ExampleAdapter()
        self.apply(build_plan(self.env, [adapter], self.desired()), "first")
        self.assertEqual(journal.owned_for(self.state, "example", "mcp"), {"demo-server"})
        # the source no longer has the server: the ledger says it is ours, so it is removed
        gone = replace(self.desired(), mcp={})
        plan = build_plan(self.env, [adapter], gone)
        edit = next(op for op in plan.executable if op.releases)
        self.assertEqual(edit.releases, (ItemRef("example", Kind.MCP, "demo-server"),))
        # with the ledger emptied, the same server is the user's own: left alone, not removed
        journal.set_owned(self.state, "example", "mcp", [])
        self.assertEqual(
            [op for op in build_plan(self.env, [adapter], gone).executable if op.releases], []
        )
        # the instructions are owned under their fixed key
        self.assertEqual(
            journal.owned_for(self.state, "example", "instructions"), {INSTRUCTIONS_KEY}
        )

    def test_a_second_plan_after_the_apply_is_empty(self):
        adapter = ExampleAdapter()
        self.apply(build_plan(self.env, [adapter], self.desired()), "x")
        self.assertTrue(build_plan(self.env, [adapter], self.desired()).is_empty)

    def test_planning_writes_nothing(self):
        desired = self.desired()  # makes the skill source folder
        before = self.listing(self.root)
        build_plan(self.env, [ExampleAdapter(), ExampleCliAdapter()], desired)
        self.assertEqual(self.listing(self.root), before)
        self.assertFalse(self.state.exists())

    def test_a_mapping_gives_each_tool_its_own_desired_state(self):
        adapters = [ExampleAdapter(), ExampleCliAdapter()]
        plan = build_plan(
            self.env,
            adapters,
            {"example": self.desired(), "example-cli": DesiredState(instructions="# Only this\n")},
        )
        tools = [(op.claims[0].tool, op.claims[0].kind) for op in plan.executable]
        self.assertEqual(
            tools,
            [
                ("example", Kind.INSTRUCTIONS),
                ("example", Kind.MCP),
                ("example", Kind.SKILLS),
                ("example-cli", Kind.INSTRUCTIONS),
            ],
        )
        plan = build_plan(self.env, adapters, {"example": self.desired()})
        self.assertEqual({op.claims[0].tool for op in plan.executable}, {"example"})

    def test_run_cli_ops_of_a_cli_adapter_are_planned_and_applied_through_the_fake(self):
        adapter = ExampleCliAdapter()
        cli = FakeExampleCli(self.env.home)
        plan = build_plan(self.env, [adapter], DesiredState(mcp={"demo-server": SERVER}))
        self.assertTrue(any(isinstance(op, RunCli) for op in plan.ops))
        observer = cli_observer(self.env, lambda _tool: adapter)
        apply_plan(self.env, plan, label="x", run_cli=cli, observer=observer)
        self.assertEqual(len(cli.calls), 1)
        self.assertTrue(
            build_plan(self.env, [adapter], DesiredState(mcp={"demo-server": SERVER})).is_empty
        )


class BaselineGuardTests(PlanCase):
    """Which ops the baseline check looks at, with an owned item that has no baseline."""

    ITEM = ItemRef("example", Kind.MCP, "demo-server")

    def plan(self, op, *, agrees):
        class Tool(ExampleAdapter):
            def plan_mcp(self, env, scope, desired, owned):
                return [op] if "demo-server" in owned else []

            def owned_view(self, env, scope, kind, key, *, member, desired):
                return OwnedView("made-up/1", b"same", b"same" if agrees else b"other")

        journal.set_owned(self.state, "example", "mcp", ["demo-server"])
        return build_plan(self.env, [Tool()], DesiredState(mcp={"demo-server": SERVER}))

    def test_a_step_without_a_claim_counts_by_its_subject(self):
        step = self.tool().step(["tool", "remove"], ["tool", "add"], "remove", item=self.ITEM)
        plan = self.plan(step, agrees=False)
        self.assertEqual(plan.work, [])
        self.assertEqual([op.key for op in plan.conflicts], ["demo-server"])

    def test_an_item_that_is_equal_on_both_sides_needs_none(self):
        """Its op records the baseline itself, so there is no work of its own for that."""
        edit = EditFile(self.home / "f", lambda _old: b"", None, "tidy", claims=(self.ITEM,))
        plan = self.plan(edit, agrees=True)
        self.assertEqual((plan.work, plan.conflicts), ([edit], []))


class SharedLinkTests(PlanCase):
    def setUp(self):
        super().setUp()
        self.skills = self.env.home / ".example" / "skills"

    def plan(self, desired):
        return build_plan(self.env, [ExampleAdapter(), SharedSkillsAdapter()], desired)

    def test_identical_links_from_two_adapters_become_one_op_with_both_owners(self):
        plan = self.plan(DesiredState(skills=[self.skill("demo-skill")]))
        links = [op for op in plan.executable if isinstance(op, Link)]
        self.assertEqual(len(links), 1)
        self.assertEqual(
            {(r.tool, r.key) for r in links[0].claims},
            {("example", "demo-skill"), ("shared", "demo-skill")},
        )

    def test_applying_the_merged_plan_records_both_tools_as_owners(self):
        if not can_make_dir_link(self.root):
            self.skipTest("this machine cannot create a directory link")
        self.apply(self.plan(DesiredState(skills=[self.skill("demo-skill")])), "x")
        self.assertEqual(journal.owned_for(self.state, "example", "skills"), {"demo-skill"})
        self.assertEqual(journal.owned_for(self.state, "shared", "skills"), {"demo-skill"})

    def test_removals_of_the_same_link_are_merged_too(self):
        ref_a, ref_b = (ItemRef(t, Kind.SKILLS, "s") for t in ("example", "shared"))
        dest = self.skills / "s"
        merged = merge_links(
            [Link(dest, None, "a", releases=(ref_a,)), Link(dest, None, "b", releases=(ref_b,))]
        )
        self.assertEqual(len(merged), 1)
        self.assertEqual(set(merged[0].releases), {ref_a, ref_b})

    def test_one_tool_withdrawing_while_another_still_wants_the_link_keeps_the_link(self):
        ref_a, ref_b = (ItemRef(t, Kind.SKILLS, "s") for t in ("example", "shared"))
        dest, src = self.skills / "s", self.home / "src"
        for first, second in (
            (Link(dest, None, "gone", releases=(ref_a,)), Link(dest, src, "keep", claims=(ref_b,))),
            (Link(dest, src, "keep", claims=(ref_b,)), Link(dest, None, "gone", releases=(ref_a,))),
        ):
            merged = merge_links([first, second])
            self.assertEqual(len(merged), 1)
            self.assertEqual(merged[0].target, src)
            self.assertEqual(merged[0].claims, (ref_b,))
            self.assertEqual(merged[0].releases, (ref_a,))

    def test_different_targets_for_one_path_write_nothing_and_report_both(self):
        ref_a, ref_b = (ItemRef(t, Kind.SKILLS, "s") for t in ("example", "shared"))
        dest = self.skills / "s"
        one, two = self.home / "one", self.home / "two"
        merged = merge_links(
            [Link(dest, one, "a", claims=(ref_a,)), Link(dest, two, "b", claims=(ref_b,))]
        )
        self.assertEqual([type(op) for op in merged], [Conflict, Conflict])
        self.assertEqual(
            [(op.tool, op.key, op.path) for op in merged],
            [("example", "s", dest), ("shared", "s", dest)],
        )

    def test_the_fallback_flag_survives_only_if_every_adapter_allows_it(self):
        dest, src = self.skills / "s", self.home / "src"
        both = merge_links(
            [
                Link(dest, src, "a", allow_copy_fallback=True),
                Link(dest, src, "b", allow_copy_fallback=True),
            ]
        )
        one = merge_links([Link(dest, src, "a", allow_copy_fallback=True), Link(dest, src, "b")])
        self.assertTrue(both[0].allow_copy_fallback)
        self.assertFalse(one[0].allow_copy_fallback)

    def test_the_merged_op_affects_what_each_of_them_affects(self):
        skill = self.skill("one")
        refs = [ItemRef(tool, Kind.SKILLS, "one") for tool in ("codex", "opencode")]
        ops = [
            Link(self.home / "one", skill.path, "x", claims=(ref,), affected=((ref.tool, ref.kind),))
            for ref in refs
        ]
        (merged,) = merge_links(ops)
        self.assertEqual(merged.affected, (("codex", Kind.SKILLS), ("opencode", Kind.SKILLS)))

    def test_links_with_different_paths_are_not_merged(self):
        src = self.home / "src"
        merged = merge_links([Link(self.skills / "a", src, "a"), Link(self.skills / "b", src, "b")])
        self.assertEqual(len(merged), 2)


class WithdrawnSharedLinkTests(PlanCase):
    """Tool A withdraws a skill, tool B still wants it and plans nothing (the link is as wanted).

    The removal must not delete the shared link; A stops owning it and B owns it (ADR 0012).
    """

    def setUp(self):
        super().setUp()
        if not can_make_dir_link(self.root):
            self.skipTest("this machine cannot create a directory link")
        self.dest = self.home / ".example" / "skills" / "demo-skill"
        self.skill_ref = self.skill("demo-skill")

    def plan(self, example_skills, shared_skills):
        return build_plan(
            self.env,
            [ExampleAdapter(), SharedSkillsAdapter()],
            {
                "example": DesiredState(skills=example_skills),
                "shared": DesiredState(skills=shared_skills),
            },
        )

    def owners(self):
        return {
            tool: journal.owned_for(self.state, tool, "skills") for tool in ("example", "shared")
        }

    def sync_both(self):
        self.apply(self.plan([self.skill_ref], [self.skill_ref]), "both")
        self.assertEqual(self.owners(), {"example": {"demo-skill"}, "shared": {"demo-skill"}})

    def test_the_removal_moves_only_the_ownership_and_the_link_survives(self):
        self.sync_both()
        plan = self.plan([], [self.skill_ref])
        self.assertEqual(plan.executable, [])
        (op,) = plan.work
        self.assertIsInstance(op, Transfer)
        self.assertEqual(op.target, self.skill_ref.path)
        self.assertEqual(op.releases, (ItemRef("example", Kind.SKILLS, "demo-skill"),))
        self.assertEqual(op.claims, (ItemRef("shared", Kind.SKILLS, "demo-skill"),))
        self.apply(plan, "withdraw")
        self.assertTrue(self.dest.is_dir(), "the shared link was deleted under the other tool")
        self.assertEqual(self.owners(), {"example": set(), "shared": {"demo-skill"}})
        self.assertTrue(self.plan([], [self.skill_ref]).is_empty)

    def test_the_release_is_journaled_and_undone(self):
        self.sync_both()
        before = self.listing()
        op_id = self.apply(self.plan([], [self.skill_ref]), "withdraw")
        self.assertIsNotNone(op_id, "the ownership change must be journaled")
        self.assertEqual(self.owners(), {"example": set(), "shared": {"demo-skill"}})
        revert_operation(self.env, op_id)
        self.assertEqual(self.owners(), {"example": {"demo-skill"}, "shared": {"demo-skill"}})
        self.assertEqual(self.listing(), before)

    def test_a_tool_that_was_equal_but_unowned_gains_ownership_and_undo_takes_it_back(self):
        self.apply(build_plan(self.env, [ExampleAdapter()], self.desired_with()), "a")
        self.assertEqual(self.owners(), {"example": {"demo-skill"}, "shared": set()})
        before = self.listing()
        op_id = self.apply(self.plan([], [self.skill_ref]), "withdraw")
        self.assertTrue(self.dest.is_dir())
        self.assertEqual(self.owners(), {"example": set(), "shared": {"demo-skill"}})
        revert_operation(self.env, op_id)
        self.assertEqual(self.owners(), {"example": {"demo-skill"}, "shared": set()})
        self.assertEqual(self.listing(), before)

    def desired_with(self):
        return DesiredState(skills=[self.skill_ref])

    def test_when_every_owner_withdraws_the_link_is_removed(self):
        self.sync_both()
        plan = self.plan([], [])
        (op,) = plan.executable
        self.assertIsNone(op.target)
        self.assertEqual({r.tool for r in op.releases}, {"example", "shared"})
        self.apply(plan, "all gone")
        self.assertFalse(self.dest.exists())
        self.assertEqual(self.owners(), {"example": set(), "shared": set()})

    def test_a_tool_that_is_not_in_the_build_does_not_keep_the_link(self):
        self.sync_both()
        plan = build_plan(
            self.env, [ExampleAdapter()], {"example": DesiredState(skills=[])}
        )  # `shared` is not asked: it cannot keep anything
        (op,) = plan.executable
        self.assertIsNone(op.target)

    def test_a_tool_that_does_not_manage_skills_in_this_run_does_not_keep_the_link(self):
        self.sync_both()
        plan = build_plan(
            self.env,
            [ExampleAdapter(), SharedSkillsAdapter()],
            {"example": DesiredState(skills=[]), "shared": DesiredState(mcp={})},
        )
        (op,) = [op for op in plan.executable if isinstance(op, Link)]
        self.assertIsNone(op.target)

    def test_a_link_that_does_not_point_where_the_other_tool_wants_is_not_removed(self):
        self.sync_both()
        other = self.skill("elsewhere").path
        wish = WantedLink(self.dest, other, ItemRef("shared", Kind.SKILLS, "demo-skill"))
        removal = Link(
            self.dest, None, "gone", releases=(ItemRef("example", Kind.SKILLS, "demo-skill"),)
        )
        (conflict,) = merge_links([removal], [wish])
        self.assertIsInstance(conflict, Conflict)
        self.assertEqual((conflict.tool, conflict.key), ("example", "demo-skill"))
        self.assertIn("shared still uses this entry", conflict.reason)

    def test_the_wanting_tool_must_be_another_one(self):
        self.sync_both()
        ref = ItemRef("example", Kind.SKILLS, "demo-skill")
        removal = Link(self.dest, None, "gone", releases=(ref,))
        own_wish = [WantedLink(self.dest, self.skill_ref.path, ref)]
        self.assertIsNone(merge_links([removal], own_wish)[0].target)

    def test_a_removal_without_wanted_links_is_unchanged(self):
        ref = ItemRef("example", Kind.SKILLS, "demo-skill")
        removal = Link(self.dest, None, "gone", releases=(ref,))
        self.assertEqual(merge_links([removal]), [removal])

    def test_the_kept_link_is_shown_in_the_dry_run(self):
        self.sync_both()
        text = render_plan(self.plan([], [self.skill_ref]))
        self.assertIn("keep the shared link", text)
        self.assertIn("shared", text)


class RealToolsSharedSkillsTests(PlanCase):
    """The real OpenCode and Codex adapters both link into one temporary ~/.agents/skills."""

    def setUp(self):
        super().setUp()
        if not can_make_dir_link(self.root):
            self.skipTest("this machine cannot create a directory link")
        from one_setup_all_agents.adapters.codex import CodexAdapter
        from one_setup_all_agents.adapters.opencode import OpenCodeAdapter

        self.adapters = [OpenCodeAdapter(), CodexAdapter()]
        self.skill_a, self.skill_b = self.skill("demo-skill-a"), self.skill("demo-skill-b")
        self.shared = self.home / ".agents" / "skills"

    def plan(self, opencode, codex):
        return build_plan(
            self.env,
            self.adapters,
            {"opencode": DesiredState(skills=opencode), "codex": DesiredState(skills=codex)},
        )

    def owners(self):
        return {t: journal.owned_for(self.state, t, "skills") for t in ("opencode", "codex")}

    def test_one_tool_withdrawing_a_skill_leaves_the_link_to_the_other_and_undo_restores_both(self):
        both = [self.skill_a, self.skill_b]
        self.apply(self.plan(both, both), "both")
        both_owned = self.owners()
        self.assertEqual(both_owned["opencode"], {"demo-skill-a", "demo-skill-b"})
        self.assertEqual(both_owned["codex"], {"demo-skill-a", "demo-skill-b"})
        before = self.listing()

        # OpenCode drops skill b; Codex keeps both: the shared link of b must survive.
        plan = self.plan([self.skill_a], both)
        (op,) = plan.work
        self.assertIsInstance(op, Transfer)
        self.assertEqual(op.link, self.shared / "demo-skill-b")
        op_id = self.apply(plan, "opencode drops b")
        self.assertTrue((self.shared / "demo-skill-b" / "SKILL.md").is_file())
        self.assertEqual(self.owners()["opencode"], {"demo-skill-a"})
        self.assertEqual(self.owners()["codex"], {"demo-skill-a", "demo-skill-b"})
        self.assertTrue(self.plan([self.skill_a], both).is_empty)

        # now Codex drops b too: the last owner is gone, so the link goes
        last = self.apply(self.plan([self.skill_a], [self.skill_a]), "codex drops b")
        self.assertFalse((self.shared / "demo-skill-b").exists())
        self.assertTrue((self.shared / "demo-skill-a").is_dir())

        revert_operation(self.env, last)  # newest first
        self.assertTrue((self.shared / "demo-skill-b").is_dir())
        revert_operation(self.env, op_id)
        self.assertEqual(self.owners(), both_owned)
        self.assertEqual(self.listing(), before)

    def test_a_tool_that_never_made_the_link_gains_it_when_the_owner_withdraws(self):
        self.apply(self.plan([self.skill_a], None), "opencode only")
        self.assertEqual(self.owners(), {"opencode": {"demo-skill-a"}, "codex": set()})
        plan = self.plan([], [self.skill_a])  # the same skill moves from one tool to the other
        self.apply(plan, "moves")
        self.assertTrue((self.shared / "demo-skill-a").is_dir())
        self.assertEqual(self.owners(), {"opencode": set(), "codex": {"demo-skill-a"}})
        self.assertTrue(self.plan([], [self.skill_a]).is_empty)

    def test_agy_lists_its_skills_in_a_manifest_and_leaves_the_shared_links_alone(self):
        from one_setup_all_agents.adapters.antigravity import AntigravityAdapter

        adapters = [*self.adapters, AntigravityAdapter()]
        both = [self.skill_a, self.skill_b]
        desired = {t: DesiredState(skills=both) for t in ("opencode", "codex", "agy")}
        plan = build_plan(self.env, adapters, desired)
        links = [op for op in plan.executable if isinstance(op, Link)]
        edits = [op for op in plan.executable if isinstance(op, EditFile)]
        self.assertEqual(
            {op.link for op in links}, {self.shared / "demo-skill-a", self.shared / "demo-skill-b"}
        )
        self.assertEqual([op.path.name for op in edits], ["skills.json"])
        self.assertEqual(edits[0].path.parent, self.home / ".gemini" / "config")
        self.apply(plan, "all three")
        self.assertEqual(
            journal.owned_for(self.state, "agy", "skills"), {"demo-skill-a", "demo-skill-b"}
        )

        # OpenCode and agy drop b; Codex keeps it: the shared link stays, agy's entry goes
        later = dict(desired)
        later["opencode"] = later["agy"] = DesiredState(skills=[self.skill_a])
        plan = build_plan(self.env, adapters, later)
        kinds = sorted(type(op).__name__ for op in plan.work)
        self.assertEqual(kinds, ["EditFile", "Transfer"])
        self.apply(plan, "drop b")
        self.assertTrue((self.shared / "demo-skill-b" / "SKILL.md").is_file())
        self.assertEqual(journal.owned_for(self.state, "agy", "skills"), {"demo-skill-a"})
        self.assertTrue(build_plan(self.env, adapters, later).is_empty)


class RenderTests(PlanCase):
    SECRETS = ["FAKE-ENV-SECRET-aaa111", "FAKE-ARG-SECRET-bbb222", "FAKE-URL-SECRET-ccc333"]

    def test_an_empty_plan_says_there_is_nothing_to_do(self):
        text = render_plan(Plan())
        self.assertIn("0 change(s)", text)
        self.assertIn("Nothing to do.", text)
        self.assertIn(
            "Nothing to do.", render_plan(Plan([Unsupported("example", Kind.HOOKS, "r")]))
        )

    def test_each_kind_of_entry_is_shown(self):
        plan = Plan(
            [
                EditFile(
                    Path("/x/a.json"),
                    lambda old: b"",
                    "abc",
                    "update the MCP servers",
                    sensitive=True,
                ),
                EditFile(Path("/x/new.md"), lambda old: b"", None, "write the instructions"),
                Link(Path("/x/skills/s"), Path("/src/s"), "link skill s", allow_copy_fallback=True),
                Link(Path("/x/skills/t"), None, "withdraw skill t"),
                RunCli(
                    ["tool", "mcp", "add", "demo-server"],
                    ["tool", "mcp", "remove", "demo-server"],
                    "add",
                ),
                Conflict(
                    "example",
                    Kind.MCP,
                    "demo-server",
                    "exists and was not created here",
                    Path("/x/a.json"),
                ),
                Unsupported("example", Kind.HOOKS, "hooks are not supported by this adapter yet"),
            ]
        )
        text = render_plan(plan).replace("\\", "/")  # Windows paths use backslashes
        for expected in (
            "Plan: 5 change(s), 1 conflict(s), 1 unsupported",
            "edit file /x/a.json [sensitive]: update the MCP servers",
            "create file /x/new.md: write the instructions",
            "link /x/skills/s -> /src/s (copy if linking fails)",
            "remove link /x/skills/t",
            "run tool mcp add demo-server",
            "inverse: tool mcp remove demo-server",
            "Conflicts (left alone, not changed):",
            "example mcp 'demo-server' at /x/a.json: exists and was not created here",
            "example hooks: hooks are not supported by this adapter yet",
        ):
            self.assertIn(expected, text)

    def test_file_contents_are_never_shown(self):
        plan = Plan([EditFile(Path("/x/a"), lambda old: b"CONTENT-NEVER-SHOWN", None, "write a")])
        self.assertNotIn("CONTENT-NEVER-SHOWN", render_plan(plan))

    def test_secrets_in_commands_descriptions_and_conflicts_are_masked(self):
        env_secret, arg_secret, url_secret = self.SECRETS
        blob = (
            '{"command": "npx", "args": ["-y", "pkg", "--token", "%s"], "env": {"DEMO_API_KEY": "%s"}}'
            % (arg_secret, env_secret)
        )
        plan = Plan(
            [
                RunCli(
                    [
                        "tool",
                        "add",
                        "--token",
                        arg_secret,
                        "--url",
                        f"https://h.example.test/x?token={url_secret}",
                    ],
                    ["tool", "remove", "--api-key", env_secret],
                    f"add with token={arg_secret}",
                ),
                RunCli(
                    ["tool", "add-json", "demo-server", blob],
                    ["tool", "remove", "demo-server"],
                    "add json",
                ),
                EditFile(Path("/x/a"), lambda old: b"", None, f"set password={env_secret}"),
                Link(Path("/x/l"), Path("/src"), f"link with secret={url_secret}"),
                Conflict("example", Kind.MCP, "demo-server", f"differs; token={url_secret}"),
            ]
        )
        text = render_plan(plan)
        for secret in self.SECRETS:
            self.assertNotIn(secret, text)
        self.assertIn("***", text)
        self.assertIn("tool add-json demo-server", text)  # still reviewable

    def test_a_server_with_a_header_reference_shows_the_variable_name_only(self):
        server = McpServer(
            "demo-remote",
            url="https://demo.example.test/mcp",
            headers=(HeaderRef("Authorization", "DEMO_TOKEN", "Bearer"),),
        )
        plan = build_plan(
            self.env, [ExampleCliAdapter()], DesiredState(mcp={"demo-remote": server})
        )
        text = render_plan(plan)
        self.assertIn("DEMO_TOKEN", text)
        self.assertIn("demo-remote", text)

    def test_a_real_plan_renders_without_touching_the_disk(self):
        desired = self.desired()
        before = self.listing(self.root)
        plan = build_plan(self.env, [ExampleAdapter()], desired)
        text = render_plan(plan)
        self.assertIn("Plan: 3 change(s), 0 conflict(s), 3 unsupported", text)
        self.assertEqual(self.listing(self.root), before)


class RenderMaskingTests(unittest.TestCase):
    def test_clean_json_plan_display_keeps_sort_order_and_header_reference(self):
        config = '{"mode":"on","headers":{"Authorization":"Bearer ${TOKEN}"}}'
        plan = Plan([RunCli(["tool", "add", config], ["tool", "remove"], "add demo")])
        self.assertIn(
            '{"headers": {"Authorization": "Bearer ${TOKEN}"}, "mode": "on"}',
            render_plan(plan),
        )

    def test_secret_keys_and_numbers_are_masked_and_no_line_is_lost(self):
        from one_setup_all_agents.model import Conflict, Kind, RunCli

        payload = (
            '{"headers": {"Authorization": "demo-raw"}, "env": {"API_KEY": 987654321}, '
            '"cookie": {"sid": "demo-cookie"}}'
        )
        name = "a1b2c3d4e5f6g7h8i9j0k1l2m3n4o5p6"
        plan = Plan(
            [
                Conflict("claude", Kind.MCP, name, "an entry this tool did not create"),
                Conflict("opencode", Kind.MCP, "a", "value ${V:-don't} is invalid"),
                Conflict("codex", Kind.MCP, "b", "another conflict that stays visible"),
                RunCli(["claude", "mcp", "add-json", "c", payload], ["claude"], "add c"),
            ]
        )
        text = render_plan(plan)
        self.assertNotIn("demo-raw", text)
        self.assertNotIn("987654321", text)
        self.assertNotIn("demo-cookie", text)
        self.assertNotIn(name, text)
        self.assertIn("another conflict that stays visible", text)

    def test_a_json_argument_is_judged_field_by_field(self):
        from one_setup_all_agents.engine.plan import runcli_has_secret
        from one_setup_all_agents.model import RunCli

        clean = (
            '{"type":"stdio","command":"npx","args":["--endpoint","http://localhost:8080",'
            '"@modelcontextprotocol/server-demo"]}'
        )
        self.assertFalse(runcli_has_secret(RunCli(["claude", "add-json", "d", clean], ["x"], "d")))
        tricky = (
            '{"url":"https://a:b","@c":1,"headers":{"Authorization":"demo-raw"},'
            '"env":{"API_KEY":987654321},"args":["--token",4242]}'
        )
        op = RunCli(["claude", "add-json", "d", tricky], ["x"], "d")
        self.assertTrue(runcli_has_secret(op))
        text = render_plan(Plan([op]))
        for raw in ("demo-raw", "987654321", "4242"):
            self.assertNotIn(raw, text)

    def test_a_json_argument_with_a_key_written_twice_is_refused(self):
        from one_setup_all_agents.engine.plan import runcli_has_secret
        from one_setup_all_agents.model import RunCli

        doc = '{"env":{"api_key":"demo-literal","api_key":"${API_KEY}"}}'
        op = RunCli(["claude", "add-json", "d", doc], ["x"], "d")
        self.assertTrue(runcli_has_secret(op))
        self.assertNotIn("demo-literal", render_plan(Plan([op])))

    def test_a_held_back_replacement_is_one_conflict_keyed_by_its_server(self):
        from one_setup_all_agents.engine.plan import _refused_runcli
        from one_setup_all_agents.model import ItemRef, RunCli

        remove = RunCli(["claude", "remove", "demo"], ["claude"], "replace (remove old) demo")
        add = RunCli(
            ["claude", "add-json", "demo", "{}"],
            ["claude", "remove", "demo"],
            "add demo",
            claims=(ItemRef("claude", Kind.MCP, "demo"),),
        )
        found = [_refused_runcli([remove, add], i, "claude", Kind.MCP) for i in (0, 1)]
        self.assertEqual({c.key for _, c in found}, {"demo"})
        self.assertEqual(len({identity for identity, _ in found}), 1)

    def test_two_servers_whose_names_mask_alike_stay_two_conflicts(self):
        from one_setup_all_agents.engine.plan import _refused_runcli
        from one_setup_all_agents.model import ItemRef, RunCli

        names = ["a1b2c3d4e5f6g7h8i9j0k1l2m3n4o5p6", "z9y8x7w6v5u4t3s2r1q0p9o8n7m6l5k4"]
        ops = [
            RunCli(["claude", "remove", n], ["claude"], "remove", releases=(ItemRef("claude", Kind.MCP, n),))
            for n in names
        ]
        found = [_refused_runcli(ops, i, "claude", Kind.MCP) for i in (0, 1)]
        self.assertEqual({c.key for _, c in found}, {"***"})
        self.assertEqual(len({identity for identity, _ in found}), 2)

    def test_a_direct_reason_replaces_the_conflict_of_its_own_server_only(self):
        from one_setup_all_agents.engine.plan import _hold_back
        from one_setup_all_agents.model import ItemRef, RunCli

        secret = "ghp_" + "Ab1" * 8
        # three credential-shaped names: all mask to ***
        names = [
            "a1b2c3d4e5f6g7h8i9j0k1l2m3n4o5p6",
            "z9y8x7w6v5u4t3s2r1q0p9o8n7m6l5k4",
            "q1w2e3r4t5y6u7i8o9p0a1s2d3f4g5h6",
        ]
        ops = []
        for n, arg in zip(names, ("{}", secret, secret), strict=True):
            # the argv names a neutral alias so that only `arg` decides the direct reason
            ops.append(RunCli(["claude", "remove", "demo"], ["claude"], "replace (remove old)"))
            claim = (ItemRef("claude", Kind.MCP, n),)
            ops.append(RunCli(["claude", "add-json", "demo", arg], ["claude"], "add", claims=claim))
        held = _hold_back(ops, "claude", Kind.MCP)
        self.assertEqual([c.key for c in held], ["***"] * 3)
        direct = [not c.reason.startswith("not run") for c in held]
        self.assertEqual(direct, [False, True, True])

    def test_a_stray_apostrophe_never_hides_later_entries(self):
        from one_setup_all_agents.model import Conflict, Kind, Unsupported

        plan = Plan(
            [
                Conflict("opencode", Kind.MCP, "a", "value ${V:-don't} is invalid"),
                Conflict("codex", Kind.MCP, "b", "important conflict that stays visible"),
                Unsupported("opencode", Kind.MCP, "c: variable name 'x}' cannot be written"),
            ]
        )
        text = render_plan(plan)
        self.assertIn("important conflict that stays visible", text)
        self.assertIn("Not supported by the tool", text)


if __name__ == "__main__":
    unittest.main()
