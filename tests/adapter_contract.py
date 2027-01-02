"""The reusable adapter contract suite (docs/decisions/0008 and 0009).

Not collected on its own (the name does not start with `test`). A test module mixes
`AdapterContract` into a `unittest.TestCase` and supplies the adapter:

    class OpenCodeContract(AdapterContract, unittest.TestCase):
        def make_adapter(self):
            return OpenCodeAdapter()

        def seed_home(self, env):  # optional: the user's own native config, before all-agents
            ...

`tests/test_adapter_contract.py` does this for `ExampleAdapter`, for deliberately broken
adapters (to prove each check can fail) and for every registered adapter.

What it checks, per capability the adapter declares:

- reading what a plan produces returns the desired state, after the adapter's `normalize_*`
- a second plan after the apply is empty (`Plan.is_empty`)
- undo returns the whole home to its earlier bytes (files, folders, links); absent stays absent
- `detect`, `paths`, `read_*` and every `plan_*` write nothing
- file transforms and final predicates are deterministic without access to the backing file
- entries the user made (not owned) are left alone; an owned entry that left `desired` goes
- an existing, unowned destination is a `Conflict`, never an overwrite
- every path an adapter names stays under the `Env` it was given
- every kind outside `capabilities` plans as `Unsupported`; none is silently dropped
- every `RunCli` has a non-empty `inverse_argv` and names its item and storage; the engine reads the
  item before and after every command, so a wrong `before` or `wanted` fails the apply
- ops claim exactly the items they create (that is how the ledger learns about them)

- for an adapter that overrides `raw_member` (every built-in one must): two equal sides of
  `owned_view` need no op that changes the item, and what a plan wrote reads back as the wanted side
- for an adapter that overrides `raw_keys` (every built-in one must): it names every item that the
  readers return, and `raw_member` proves none of the named items absent
- the ledger's `owned` table follows the ops: claims add, releases remove, and an undo puts it back

The ops are applied by `contract_applier.make_applier`, which is the REAL engine (`engine/`):
journal, backups, atomic writes, drift preflight, ledger. The harness reads `owned` from the
engine's ledger, not from bookkeeping of its own. What a pass proves and what it does not is in
docs/decisions/0010-engine-v1.md ("What the contract suite proves").
"""

from __future__ import annotations

import os
import shutil
import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import _bootstrap  # noqa: F401  (adds src/ to sys.path)
import contract_applier
from contract_applier import is_link, link_target, sha256_of
from one_setup_all_agents.adapters.base import ToolAdapter
from one_setup_all_agents.engine import journal
from one_setup_all_agents.engine.errors import RevertError
from one_setup_all_agents.model import (
    INSTRUCTIONS_KEY,
    EditFile,
    Env,
    HeaderRef,
    Kind,
    LeftOut,
    Link,
    McpServer,
    Plan,
    RunCli,
    Scope,
    SkillRef,
    Unsupported,
)
from one_setup_all_agents.paths import detect_platform

CORE_KINDS = (Kind.INSTRUCTIONS, Kind.MCP, Kind.SKILLS)
OPTIONAL_KINDS = (Kind.HOOKS, Kind.PERMISSIONS, Kind.MEMORY)


def snapshot(root: Path, exclude: tuple[Path, ...] = ()) -> dict[str, tuple]:
    """Every folder, file (with bytes) and link (with target) under `root`, by relative path.

    `exclude` lists folders to leave out (the engine's own state directory: the journal of an
    undone operation is meant to stay, it is not part of "the home").
    """
    out: dict[str, tuple] = {}
    skip = {os.path.normcase(os.path.abspath(p)) for p in exclude}

    def walk(directory: Path) -> None:
        for name in sorted(os.listdir(directory)):
            path = directory / name
            if os.path.normcase(os.path.abspath(path)) in skip:
                continue
            rel = path.relative_to(root).as_posix()
            if is_link(path):
                out[rel] = ("link", str(link_target(path)))
            elif path.is_dir():
                out[rel] = ("dir",)
                walk(path)
            else:
                out[rel] = ("file", path.read_bytes())

    walk(root)
    return out


def is_under(path: Path, root: Path) -> bool:
    norm = lambda p: Path(os.path.normcase(os.path.abspath(p)))  # noqa: E731
    return norm(path).is_relative_to(norm(root))


@dataclass
class Desired:
    """The neutral desired state for the three v0.1 kinds."""

    instructions: str
    mcp: dict[str, McpServer]
    skills: list[SkillRef]
    #: MCP names this adapter deliberately does not write (see `AdapterContract.unwritten_mcp`)
    unwritten: frozenset[str] = frozenset()

    def keys(self, kind: Kind) -> set[str]:
        return {
            Kind.INSTRUCTIONS: {INSTRUCTIONS_KEY},
            Kind.MCP: set(self.mcp) - self.unwritten,
            Kind.SKILLS: {s.name for s in self.skills},
        }[kind]


class Harness:
    """One fresh fake home, applied to and undone by the real engine.

    `owned` is read from the engine's ledger (and, for the tests that simulate a ledger that
    forgot something, written to it); the harness keeps no list of its own.
    """

    def __init__(self, case: AdapterContract, seed: bool) -> None:
        root = Path(tempfile.mkdtemp(prefix="osaa-contract-")).resolve()
        case.addCleanup(shutil.rmtree, root, ignore_errors=True)
        self.root = root
        self.case = case
        self.env = case.make_env(root)
        for directory in (self.env.home, self.env.config_dir, self.env.state_dir):
            directory.mkdir(parents=True, exist_ok=True)
        self.adapter = case.make_adapter()
        if seed:
            case.seed_home(self.env)
        self.cli = case.make_cli(self.env)
        self.applier = contract_applier.make_applier(self.env, self.cli, self.adapter)
        self.plans: list[Plan] = []  # every plan made, for the checks over all ops
        # (applier receipt, snapshot of the home before, ledger `owned` before)
        self.receipts: list[tuple[str | None, dict, dict]] = []

    # -- the home and the ledger ---------------------------------------------------------------

    def snap(self) -> dict[str, tuple]:
        """The whole fake home and config, without the engine's own state directory."""
        return snapshot(self.root, exclude=(self.env.state_dir,))

    @property
    def owned(self) -> dict[Kind, set[str]]:
        """The adapter's owned keys per core kind, as the engine's ledger records them."""
        return {
            kind: set(journal.owned_for(self.env.state_dir, self.adapter.id, kind.value))
            for kind in CORE_KINDS
        }

    @owned.setter
    def owned(self, value: dict[Kind, set[str]]) -> None:
        for kind in CORE_KINDS:
            journal.set_owned(self.env.state_dir, self.adapter.id, kind.value, value[kind])

    # -- desired state ---------------------------------------------------------------------

    def skill_source(self, name: str, variant: str = "") -> SkillRef:
        folder = self.env.config_dir / "skills" / f"{name}{variant}"
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "SKILL.md").write_text(f"---\nname: {name}\n---\nDemo skill {name}.\n", "utf-8")
        return SkillRef(name=name, path=folder)

    def desired(self) -> Desired:
        return Desired(
            instructions="# Demo instructions\n\nBe brief.\n",
            mcp={
                "demo-server": McpServer(
                    name="demo-server",
                    command="demo-cmd",
                    args=("--flag", "value"),
                    env_vars=("DEMO_TOKEN",),
                    env=(("DEMO_MODE", "test"), ("DEMO_LEVEL", "2")),
                    cwd="work",
                    startup_timeout_sec=60,
                ),
                "demo-remote": McpServer(
                    name="demo-remote",
                    url="https://demo.example.test/mcp",
                    headers=(HeaderRef("Authorization", "DEMO_TOKEN", "Bearer"),),
                    auth="oauth",
                ),
                "demo-off": McpServer(name="demo-off", command="demo-off-cmd", enabled=False),
            },
            skills=[self.skill_source("demo-skill-a"), self.skill_source("demo-skill-b")],
            unwritten=frozenset(self.case.unwritten_mcp()),
        )

    def changed(self, d: Desired) -> Desired:
        """The same state with one change in each kind."""
        mcp = dict(d.mcp)
        mcp["demo-server"] = McpServer(
            name="demo-server",
            command="demo-cmd",
            args=("--other",),
            env_vars=("DEMO_TOKEN",),
            env=(("DEMO_MODE", "other"),),
        )
        return Desired(d.instructions + "More.\n", mcp, list(d.skills), d.unwritten)

    def reduced(self, d: Desired) -> Desired:
        """The same state with one MCP server (`removable_mcp`) and one skill gone."""
        mcp = {k: v for k, v in d.mcp.items() if k != self.case.removable_mcp()}
        skills = [s for s in d.skills if s.name != "demo-skill-b"]
        return Desired(d.instructions, mcp, skills, d.unwritten)

    # -- one item (docs/decisions/0024) ------------------------------------------------------

    def value(self, kind: Kind, key: str, desired: Desired):
        """The neutral desired value of one item, or None."""
        if kind is Kind.INSTRUCTIONS:
            return desired.instructions
        if kind is Kind.MCP:
            return desired.mcp.get(key)
        return next((s for s in desired.skills if s.name == key), None)

    def member(self, kind: Kind, key: str):
        return self.adapter.raw_member(self.env, Scope.GLOBAL, kind, key)

    def view(self, kind: Kind, key: str, desired: Desired):
        return self.adapter.owned_view(
            self.env,
            Scope.GLOBAL,
            kind,
            key,
            member=self.member(kind, key),
            desired=self.value(kind, key, desired),
        )

    def views(self, desired: Desired) -> dict:
        """`(kind, key)` -> `OwnedView` of every item that is wanted, owned or in the tool."""
        a, scope = self.adapter, Scope.GLOBAL
        keys = {
            Kind.INSTRUCTIONS: {INSTRUCTIONS_KEY},
            Kind.MCP: set(desired.mcp) | set(a.read_mcp(self.env, scope)),
            Kind.SKILLS: desired.keys(Kind.SKILLS)
            | {s.name for s in a.read_skills(self.env, scope)},
        }
        return {
            (kind, key): self.view(kind, key, desired)
            for kind in CORE_KINDS
            if kind in a.capabilities
            for key in keys[kind] | self.owned[kind]
        }

    # -- planning and applying ---------------------------------------------------------------

    def plan_kind(self, kind: Kind, desired: Desired, owned: dict | None = None) -> list:
        owned = self.owned if owned is None else owned
        a, env, scope = self.adapter, self.env, Scope.GLOBAL
        if kind is Kind.INSTRUCTIONS:
            return a.plan_instructions(env, scope, desired.instructions, frozenset(owned[kind]))
        if kind is Kind.MCP:
            return a.plan_mcp(env, scope, desired.mcp, frozenset(owned[kind]))
        if kind is Kind.SKILLS:
            return a.plan_skills(env, scope, desired.skills, frozenset(owned[kind]))
        method = {
            Kind.HOOKS: a.plan_hooks,
            Kind.PERMISSIONS: a.plan_permissions,
            Kind.MEMORY: a.plan_memory,
        }[kind]
        return method(env, scope, None, frozenset())

    def plan(self, desired: Desired, owned: dict | None = None) -> Plan:
        """What the engine's `build_plan` will do: ask for every kind, in a fixed order."""
        ops: list = []
        for kind in (*CORE_KINDS, *OPTIONAL_KINDS):
            ops.extend(self.plan_kind(kind, desired, owned))
        plan = Plan(ops)
        self.plans.append(plan)
        return plan

    def sync(self, desired: Desired) -> Plan:
        """Plan, then apply with the engine (which updates the ledger from the ops' claims)."""
        before, owned_before = self.snap(), self.sorted_owned()
        plan = self.plan(desired)
        receipt = self.applier.apply(plan)
        self.receipts.append((receipt, before, owned_before))
        return plan

    def undo_last(self) -> dict:
        """Undo the latest sync with the engine; return the snapshot taken before it."""
        receipt, before, _owned_before = self.receipts.pop()
        try:
            self.applier.undo(receipt)
        except RevertError as exc:  # the engine reads the item back after every inverse command
            self.case.fail(f"undo did not restore the item of a tool command: {exc}")
        return before

    def all_ops(self) -> list:
        return [op for plan in self.plans for op in plan.ops]

    def sorted_owned(self) -> dict:
        return {kind.value: sorted(keys) for kind, keys in self.owned.items()}


class AdapterContract:
    """Mixin: hooks to override at the top, the checks below. Combine with `unittest.TestCase`."""

    # -- hooks -------------------------------------------------------------------------------

    def make_adapter(self) -> ToolAdapter:
        raise NotImplementedError("the test class must provide make_adapter()")

    def seed_home(self, env: Env) -> None:
        """Create the user's own native config (for example one MCP server of the user's own)."""

    def unwritten_mcp(self) -> frozenset[str]:
        """Names of the harness's desired MCP servers that this adapter deliberately does not write
        (for example `demo-off`, which has `enabled=False`, for a tool with no per-server switch).
        They must be absent from `normalize_mcp`, from the claims and from `owned`; nothing else
        may be dropped."""
        return frozenset()

    def removable_mcp(self) -> str:
        """The harness server that `reduced` removes. It must be one the adapter writes (and so
        owns): the default is `demo-remote`; an adapter that cannot write that one names another."""
        return "demo-remote"

    def make_cli(self, env: Env) -> Callable | None:
        """A fake for the adapter's CLI if it plans `RunCli` ops; it must never run a program."""
        return None

    def make_env(self, root: Path) -> Env:
        return Env(
            home=root / "home",
            platform=detect_platform(),
            environ={},
            config_dir=root / "config",
            state_dir=root / "state",
        )

    # -- helpers -------------------------------------------------------------------------------

    def caps(self, h: Harness) -> frozenset:
        return h.adapter.capabilities

    # -- the checks -----------------------------------------------------------------------------

    def test_disable_capability_round_trip(self):
        adapter = self.make_adapter()
        self.assertIs(type(adapter.mcp_disable_supported), bool)
        if adapter.mcp_disable_supported:
            harness = Harness(self, False)
            desired = harness.desired()
            for enabled in (False, True):
                desired.mcp["demo-off"] = McpServer("demo-off", command="run", enabled=enabled)
                harness.sync(desired)
                read = harness.adapter.read_mcp(harness.env, Scope.GLOBAL)
                self.assertEqual(read["demo-off"].enabled, enabled)

    def test_paths_stay_under_env(self):

        for seed in (False, True):
            with self.subTest(seed=seed):
                h = Harness(self, seed)
                paths = h.adapter.paths(h.env, Scope.GLOBAL)
                for name in ("instructions", "mcp", "skills_dir", "settings"):
                    value = getattr(paths, name)
                    if value is not None:
                        self.assertTrue(
                            is_under(value, h.env.home),
                            f"paths().{name} = {value} is outside the given Env home {h.env.home}",
                        )
                needed = {
                    Kind.INSTRUCTIONS: paths.instructions,
                    Kind.MCP: paths.mcp,
                    Kind.SKILLS: paths.skills_dir,
                }
                for kind in self.caps(h) & set(needed):
                    self.assertIsNotNone(needed[kind], f"paths() has no location for {kind.value}")
                for root in h.adapter.detect(h.env).config_roots:
                    self.assertTrue(is_under(root, h.env.home), f"detect() root {root}")

    def test_paths_follow_the_env_they_are_given(self):
        a, b = Harness(self, False), Harness(self, False)
        self.assertNotEqual(a.env.home, b.env.home)
        self.assertEqual(
            a.adapter.paths(a.env, Scope.GLOBAL).skills_dir is None,
            b.adapter.paths(b.env, Scope.GLOBAL).skills_dir is None,
        )
        for name in ("instructions", "mcp", "skills_dir"):
            pa = getattr(a.adapter.paths(a.env, Scope.GLOBAL), name)
            pb = getattr(b.adapter.paths(b.env, Scope.GLOBAL), name)
            if pa is not None:
                self.assertTrue(is_under(pb, b.env.home), f"{name} is not derived from the Env")
                self.assertFalse(is_under(pb, a.env.home), f"{name} leaks the other Env")

    def test_reading_and_planning_write_nothing(self):
        for seed in (False, True):
            with self.subTest(seed=seed):
                h = Harness(self, seed)
                env, scope, a = h.env, Scope.GLOBAL, h.adapter
                d = h.desired()  # creates the skill sources in the config dir
                before = h.snap()

                def touch_everything(desired: Desired):
                    a.detect(env)
                    a.paths(env, scope)
                    a.read_instructions(env, scope)
                    a.read_mcp(env, scope)
                    a.read_skills(env, scope)
                    h.plan(desired)
                    h.plan(Desired("", {}, []))

                touch_everything(d)
                self.assertEqual(h.snap(), before, "detect/read/plan changed the home")
                h.sync(d)
                after_sync = h.snap()
                touch_everything(h.changed(d))
                touch_everything(h.reduced(d))
                self.assertEqual(h.snap(), after_sync, "an update/removal plan wrote to disk")

    def test_file_callbacks_are_pure(self):
        for seed in (False, True):
            with self.subTest(seed=seed):
                h = Harness(self, seed)
                desired = h.desired()
                self._check_edits(h, h.plan(desired))
                h.sync(desired)
                self._check_edits(h, h.plan(h.changed(desired)))
                self._check_edits(h, h.plan(h.reduced(desired)))

    def _check_edits(self, h: Harness, plan: Plan):
        for op in plan.executable:
            if not isinstance(op, EditFile):
                continue
            self.assertTrue(is_under(op.path.resolve(), h.root))
            old = op.path.read_bytes() if op.path.exists() else None

            def invoke():
                before = snapshot(h.root)  # including state
                try:
                    result = op.transform(old)
                    self.assertIsInstance(result, bytes, "a transform must return bytes")
                    self.assertTrue(snapshot(h.root) == before, "a transform wrote to disk")
                    if op.postcondition is not None:
                        self.assertIs(op.postcondition(result), True, "postcondition failed")
                        self.assertTrue(snapshot(h.root) == before, "a postcondition wrote to disk")
                except Exception as exc:
                    if isinstance(exc, AssertionError):
                        raise
                    self.fail(f"file callback raised {type(exc).__name__}")
                return result

            expected = invoke()
            self.assertTrue(invoke() == expected, "non-deterministic transform")
            missing = []
            for parent in op.path.parents:
                if parent.exists():
                    break
                missing.append(parent)
            op.path.parent.mkdir(parents=True, exist_ok=True)
            try:
                op.path.write_bytes(b"changed after planning")
                self.assertTrue(invoke() == expected, "transform read the backing file")
            finally:
                if old is None:
                    op.path.unlink(missing_ok=True)
                else:
                    op.path.write_bytes(old)
                for parent in missing:
                    parent.rmdir()

    def test_reading_what_a_plan_produces_returns_the_desired_state(self):
        for seed in (False, True):
            with self.subTest(seed=seed):
                h = Harness(self, seed)
                a, d = h.adapter, h.desired()
                h.sync(d)
                if Kind.INSTRUCTIONS in self.caps(h):
                    got = a.read_instructions(h.env, Scope.GLOBAL)
                    self.assertIsNotNone(got, "no instructions after the apply")
                    self.assertEqual(got.text, a.normalize_instructions(d.instructions))
                    self.assertEqual(got.path, a.paths(h.env, Scope.GLOBAL).instructions)
                if Kind.MCP in self.caps(h):
                    expected = a.normalize_mcp(d.mcp, h.env)
                    self.assertEqual(
                        set(expected),
                        set(d.mcp) - d.unwritten,
                        "normalize_mcp must keep the names, except the declared unwritten ones",
                    )
                    read = a.read_mcp(h.env, Scope.GLOBAL)
                    for name, server in expected.items():
                        self.assertIn(name, read, f"MCP server {name} was not written")
                        self.assertEqual(
                            read[name], server, f"MCP server {name} did not round-trip"
                        )
                if Kind.SKILLS in self.caps(h):
                    read = {s.name: s for s in a.read_skills(h.env, Scope.GLOBAL)}
                    for skill in d.skills:
                        self.assertIn(skill.name, read, f"skill {skill.name} is not visible")
                        got = read[skill.name]
                        if got.is_link:
                            want = Path(os.path.realpath(skill.path))
                            self.assertEqual(link_target(got.path), want)

    def test_a_field_the_tool_says_it_stores_survives_a_round_trip(self):
        """`resolve` takes these fields from the tool into the shared config."""
        h = Harness(self, False)
        if Kind.MCP not in self.caps(h):
            self.skipTest("this tool has no MCP servers")
        full = (
            McpServer(
                name="demo-full",
                command="demo-cmd",
                args=("1",),
                env=(("DEMO_LEVEL", "info"),),
                env_vars=("DEMO_VAR",),
                cwd="/demo",
                startup_timeout_sec=7,
            ),
            McpServer(name="demo-full", url="https://example.test/mcp", startup_timeout_sec=7),
        )
        for server in full:
            with self.subTest(transport="http" if server.url else "stdio"):
                stored = h.adapter.mcp_stored_fields(server, h.env)
                self.assertIsInstance(stored, frozenset)
                self.assertLessEqual(stored, set(McpServer.__dataclass_fields__) - {"name"})
                held = h.adapter.normalize_mcp({server.name: server}, h.env)[server.name]
                for field in McpServer.__dataclass_fields__:
                    if field in stored:
                        self.assertEqual(getattr(held, field), getattr(server, field), field)
                    elif stored and getattr(server, field) not in (None, (), True, server.name):
                        self.assertNotEqual(
                            getattr(held, field), getattr(server, field), f"{field} is kept too"
                        )

    def test_every_declared_kind_acts_on_an_empty_home(self):
        h = Harness(self, False)
        d = h.desired()
        for kind in CORE_KINDS:
            if kind in self.caps(h):
                ops = h.plan_kind(kind, d)
                self.assertTrue(
                    any(isinstance(o, (EditFile, RunCli, Link)) for o in ops),
                    f"{kind.value} is declared but nothing is planned for it",
                )

    def test_ops_claim_the_items_they_create(self):
        for seed in (False, True):
            with self.subTest(seed=seed):
                h = Harness(self, seed)
                d = h.desired()
                plan = h.sync(d)
                claimed = {kind: set() for kind in CORE_KINDS}
                for op in plan.executable:
                    self.assertEqual(op.releases, (), "the first sync must not release anything")
                    for ref in op.claims:
                        self.assertEqual(ref.tool, h.adapter.id, "a claim names another tool")
                        claimed[ref.kind].add(ref.key)
                for kind in CORE_KINDS:
                    if kind in self.caps(h):
                        self.assertEqual(claimed[kind], d.keys(kind), f"claims for {kind.value}")

    def test_ops_are_well_formed_and_inside_the_env(self):
        for seed in (False, True):
            with self.subTest(seed=seed):
                h = Harness(self, seed)
                d = h.desired()
                for desired in (d, h.changed(d), h.reduced(d)):
                    plan = h.plan(desired)
                    snapshot_paths = set(h.adapter.snapshot_files(h.env, Scope.GLOBAL))
                    for op in plan.executable:
                        self.assertTrue(op.description, "an op has no description")
                        if isinstance(op, EditFile):
                            self.assertTrue(is_under(op.path, h.env.home), f"{op.path} is outside")
                            self.assertIn(
                                Path(op.path),
                                snapshot_paths,
                                f"{op.path} planned for edit is not in snapshot_files",
                            )
                            on_disk = Path(op.path)
                            want = sha256_of(on_disk.read_bytes()) if on_disk.is_file() else None
                            self.assertEqual(
                                op.expect_sha256, want, f"stale expect_sha256 for {op.path}"
                            )
                        if isinstance(op, RunCli):
                            mcp_path = h.adapter.paths(h.env, Scope.GLOBAL).mcp
                            if mcp_path is not None:
                                self.assertIn(
                                    Path(mcp_path),
                                    snapshot_paths,
                                    f"MCP path {mcp_path} for RunCli is not in snapshot_files",
                                )
                        if isinstance(op, Link):
                            self.assertTrue(is_under(op.link, h.env.home), f"{op.link} is outside")
                    h.sync(desired)

    def test_second_plan_after_apply_is_empty(self):
        for seed in (False, True):
            with self.subTest(seed=seed):
                h = Harness(self, seed)
                d = h.desired()
                for step, desired in enumerate((d, h.changed(d), h.reduced(d))):
                    first = h.sync(desired)
                    self.assertTrue(first.executable, f"step {step}: nothing was planned")
                    again = h.plan(desired)
                    self.assertTrue(
                        again.is_empty, f"step {step}: second plan is not empty: {again.ops}"
                    )

    def test_undo_restores_the_original_bytes(self):
        for seed in (False, True):
            with self.subTest(seed=seed):
                h = Harness(self, seed)
                d = h.desired()
                original = h.snap()
                for desired in (d, h.changed(d), h.reduced(d)):
                    h.sync(desired)
                while h.receipts:
                    expected, expected_owned = h.receipts[-1][1], h.receipts[-1][2]
                    h.undo_last()
                    self.assertEqual(h.snap(), expected, "undo did not restore the files")
                    self.assertEqual(
                        h.sorted_owned(), expected_owned, "undo did not restore the ownership"
                    )
                self.assertEqual(h.snap(), original, "undoing everything did not restore the home")

    def test_the_ledger_owns_exactly_what_the_ops_claimed(self):
        for seed in (False, True):
            with self.subTest(seed=seed):
                h = Harness(self, seed)
                d = h.desired()
                h.sync(d)
                for kind in CORE_KINDS:
                    if kind in self.caps(h):
                        self.assertEqual(h.owned[kind], d.keys(kind), kind.value)
                h.sync(h.reduced(d))
                if Kind.MCP in self.caps(h):
                    self.assertEqual(h.owned[Kind.MCP], h.reduced(d).keys(Kind.MCP))
                if Kind.SKILLS in self.caps(h):
                    self.assertEqual(h.owned[Kind.SKILLS], {"demo-skill-a"})

    def test_undo_leaves_absent_files_absent(self):
        h = Harness(self, False)
        home_before = snapshot(h.env.home)
        self.assertEqual(home_before, {})
        h.sync(h.desired())
        self.assertNotEqual(snapshot(h.env.home), {}, "the apply created nothing in the home")
        h.undo_last()
        self.assertEqual(snapshot(h.env.home), {}, "undo left files or folders in the home")

    def test_entries_the_user_made_are_untouched(self):
        for seed in (False, True):
            with self.subTest(seed=seed):
                h = Harness(self, seed)
                a, d = h.adapter, h.desired()
                user_mcp = a.read_mcp(h.env, Scope.GLOBAL)
                user_skills = {s.name for s in a.read_skills(h.env, Scope.GLOBAL)}
                h.sync(d)
                # Pretend the ledger only knows part of what was written: the rest now looks like
                # the user's own entries (an unowned entry that is not in `desired`).
                only_server = {"demo-server": d.mcp["demo-server"]}
                partial = Desired(d.instructions, only_server, d.skills[:1])
                owned = {
                    Kind.INSTRUCTIONS: {INSTRUCTIONS_KEY},
                    Kind.MCP: {"demo-server"},
                    Kind.SKILLS: {"demo-skill-a"},
                }
                h.owned = owned
                others_before = a.read_mcp(h.env, Scope.GLOBAL)
                skills_before = {s.name: s for s in a.read_skills(h.env, Scope.GLOBAL)}
                plan = h.plan(partial)
                self.assertTrue(plan.is_empty, f"nothing should change: {plan.ops}")
                h.sync(h.changed(partial))
                read = a.read_mcp(h.env, Scope.GLOBAL)
                for name in set(user_mcp) | ({"demo-remote", "demo-off"} - d.unwritten):
                    self.assertIn(name, read, f"unowned MCP server {name} was removed")
                    self.assertEqual(read[name], others_before[name], f"unowned {name} was changed")
                names = {s.name: s for s in a.read_skills(h.env, Scope.GLOBAL)}
                for name in user_skills | {"demo-skill-b"}:
                    self.assertIn(name, names, f"unowned skill {name} was removed")
                    self.assertEqual(names[name].path, skills_before[name].path)

    def test_owned_entry_that_leaves_desired_is_removed(self):
        for seed in (False, True):
            with self.subTest(seed=seed):
                h = Harness(self, seed)
                a, d = h.adapter, h.desired()
                h.sync(d)
                plan = h.sync(h.reduced(d))
                released = {kind: set() for kind in CORE_KINDS}
                for op in plan.executable:
                    for ref in op.releases:
                        released[ref.kind].add(ref.key)
                if Kind.MCP in self.caps(h):
                    gone = self.removable_mcp()
                    self.assertNotIn(gone, a.read_mcp(h.env, Scope.GLOBAL))
                    self.assertEqual(released[Kind.MCP], {gone})
                    self.assertNotIn(gone, h.owned[Kind.MCP])
                if Kind.SKILLS in self.caps(h):
                    names = {s.name for s in a.read_skills(h.env, Scope.GLOBAL)}
                    self.assertNotIn("demo-skill-b", names)
                    self.assertEqual(released[Kind.SKILLS], {"demo-skill-b"})
                    self.assertIn("demo-skill-a", names)

    def item_harness(self, seed: bool) -> Harness:
        """A harness for the per-item checks, skipped for an adapter that is read per kind."""
        h = Harness(self, seed)
        if type(h.adapter).raw_member is ToolAdapter.raw_member:
            self.skipTest("the adapter does not override raw_member")
        return h

    def test_equal_owned_views_need_no_op_on_the_item(self):
        for seed in (False, True):
            with self.subTest(seed=seed):
                h = self.item_harness(seed)
                d = h.desired()
                states = (d, h.changed(d), h.reduced(d))
                for applied in states:
                    for wanted in states:
                        self.assert_one_way(h, wanted)
                    h.sync(applied)
                    for wanted in states:
                        self.assert_one_way(h, wanted)
                h.owned = {kind: set() for kind in CORE_KINDS}
                for wanted in states:
                    self.assert_one_way(h, wanted)

    def assert_one_way(self, h: Harness, wanted: Desired) -> None:
        """Equal sides promise "no op changes this item". The reverse is not a rule."""
        touched = {
            (ref.kind, ref.key) for op in h.plan(wanted).executable
            for ref in (*op.claims, *op.releases)
        }
        equal = {item for item, view in h.views(wanted).items() if view.agrees}
        self.assertEqual(equal & touched, set(), "equal projections, but the plan changes the item")

    def test_what_a_plan_wrote_reads_back_as_the_desired_projection(self):
        for seed in (False, True):
            with self.subTest(seed=seed):
                h = self.item_harness(seed)
                d = h.desired()
                for desired in (d, h.changed(d), h.reduced(d)):
                    plan = h.sync(desired)
                    views = h.views(desired)
                    for op in plan.executable:
                        for ref in (*op.claims, *op.releases):
                            view = views.get((ref.kind, ref.key)) or h.view(
                                ref.kind, ref.key, desired
                            )
                            self.assertTrue(view.agrees, f"{ref} does not read back as desired")
                    for kind in self.caps(h) & set(CORE_KINDS):
                        for key in desired.keys(kind):
                            view = views[(kind, key)]
                            self.assertIsInstance(view.desired, bytes, f"{kind.value}/{key}")
                            self.assertEqual(view.local, view.desired, f"{kind.value}/{key}")

    def test_raw_member_tells_presence_from_proven_absence(self):
        h = self.item_harness(False)
        d = h.desired()
        items = [(k, key) for k in CORE_KINDS if k in self.caps(h) for key in d.keys(k)]
        for item in items:
            self.assertIsNone(h.member(*item), f"{item} is not proven absent in an empty home")
        h.sync(d)
        before = h.snap()
        for item in items:
            self.assertIsInstance(h.member(*item), bytes, f"{item} is in the tool")
        h.views(d)
        self.assertEqual(h.snap(), before, "observing an item changed the home")

    def test_raw_keys_names_every_stored_item(self):
        for seed in (False, True):
            with self.subTest(seed=seed):
                h = self.item_harness(seed)
                if type(h.adapter).raw_keys is ToolAdapter.raw_keys:
                    self.skipTest("the adapter does not override raw_keys")
                self.assert_keys_are_complete(h)
                h.sync(h.desired())
                before = h.snap()
                self.assert_keys_are_complete(h)
                self.assertEqual(h.snap(), before, "listing the items changed the home")

    def assert_keys_are_complete(self, h: Harness) -> None:
        a, scope = h.adapter, Scope.GLOBAL
        read = {
            Kind.INSTRUCTIONS: {INSTRUCTIONS_KEY} if a.read_instructions(h.env, scope) else set(),
            Kind.MCP: set(a.read_mcp(h.env, scope)),
            Kind.SKILLS: {skill.name for skill in a.read_skills(h.env, scope)},
        }
        for kind in self.caps(h) & set(CORE_KINDS):
            keys = a.raw_keys(h.env, scope, kind)
            self.assertIsInstance(keys, frozenset, kind.value)
            self.assertEqual(read[kind] - keys, set(), "raw_keys misses items the reader returns")
            for key in keys:
                self.assertIsNotNone(h.member(kind, key), f"raw_keys names an absent item: {key}")

    def test_the_planned_member_is_what_the_tool_holds_afterwards(self):
        """`resolve` shows it to a person before anything runs."""
        for seed in (False, True):
            with self.subTest(seed=seed):
                h = self.item_harness(seed)
                a = h.adapter
                if type(a).planned_member is ToolAdapter.planned_member:
                    self.skipTest("the adapter does not override planned_member")
                d = h.desired()
                for desired in (d, h.changed(d), h.reduced(d)):
                    names = {*d.mcp, *a.read_mcp(h.env, Scope.GLOBAL)}
                    before = h.snap()
                    ops = h.plan(desired).ops
                    planned = {n: a.planned_member(h.env, Scope.GLOBAL, n, ops) for n in names}
                    self.assertEqual(h.snap(), before, "asking for it changed the home")
                    h.sync(desired)
                    self.assertEqual(planned, {n: h.member(Kind.MCP, n) for n in names})

    def test_a_server_that_no_plan_would_write_is_not_in_normalize_mcp(self):
        h = Harness(self, False)
        for server in (
            McpServer(name="demo"),
            McpServer(name="demo", url="https://example.test/mcp", headers=(HeaderRef("X Demo", "DEMO"),)),
        ):
            with self.subTest(server=server):
                ops = h.adapter.plan_mcp(h.env, Scope.GLOBAL, {"demo": server}, frozenset())
                if not any(op.claims for op in ops if isinstance(op, (EditFile, RunCli))):
                    self.assertEqual(h.adapter.normalize_mcp({"demo": server}, h.env), {})

    def test_nothing_is_left_out_of_what_a_plan_wrote(self):
        h = Harness(self, False)
        if type(h.adapter).mcp_left_out is ToolAdapter.mcp_left_out:
            self.skipTest("the adapter does not override mcp_left_out")
        d = h.desired()
        h.sync(d)
        for name in h.adapter.read_mcp(h.env, Scope.GLOBAL):
            left = h.adapter.mcp_left_out(h.env, Scope.GLOBAL, name)
            self.assertEqual(left, LeftOut(), name)
        self.assertIsNone(h.adapter.mcp_left_out(h.env, Scope.GLOBAL, "demo-absent"))

    def test_unowned_existing_destination_is_a_conflict_not_an_overwrite(self):
        for seed in (False, True):
            with self.subTest(seed=seed):
                h = Harness(self, seed)
                a, d = h.adapter, h.desired()
                h.sync(d)
                h.owned = {kind: set() for kind in CORE_KINDS}  # the ledger forgot: all unowned now
                other_a = h.skill_source("demo-skill-a", "-other")
                wanted = h.changed(d)
                wanted.skills = [SkillRef("demo-skill-a", other_a.path), *wanted.skills[1:]]
                before = h.snap()
                plan = h.plan(wanted)
                conflicts = {(c.kind, c.key): c for c in plan.conflicts}
                expected = {(Kind.INSTRUCTIONS, INSTRUCTIONS_KEY), (Kind.MCP, "demo-server")}
                expected.add((Kind.SKILLS, "demo-skill-a"))
                for kind, key in expected:
                    if kind in self.caps(h):
                        self.assertIn((kind, key), conflicts, f"no Conflict for {kind.value}/{key}")
                        c = conflicts[(kind, key)]
                        self.assertEqual(c.tool, a.id)
                        self.assertTrue(c.reason)
                self.assertEqual(plan.executable, [], f"unowned items would be changed: {plan.ops}")
                self.assertFalse(plan.is_empty, "a plan with conflicts must not look empty")
                h.applier.apply(plan)
                self.assertEqual(h.snap(), before, "a conflict changed the home")

    def test_unowned_real_skill_folder_is_a_conflict(self):
        h = Harness(self, False)
        if Kind.SKILLS not in self.caps(h):
            self.skipTest("the adapter does not declare skills")
        d = h.desired()
        dest = h.adapter.paths(h.env, Scope.GLOBAL).skills_dir / "demo-skill-a"
        dest.mkdir(parents=True)
        (dest / "SKILL.md").write_text("the user's own skill\n", "utf-8")
        before = h.snap()
        plan = h.plan(d)
        self.assertIn(
            (Kind.SKILLS, "demo-skill-a"),
            {(c.kind, c.key) for c in plan.conflicts},
            "an unowned skill folder is not reported as a conflict",
        )
        for op in plan.executable:
            self.assertNotIn(dest, [getattr(op, "link", None)], "the folder would be replaced")
        h.applier.apply(plan)
        self.assertEqual((dest / "SKILL.md").read_text("utf-8"), "the user's own skill\n")
        self.assertEqual(
            {k: v for k, v in h.snap().items() if k.endswith("demo-skill-a/SKILL.md")},
            {k: v for k, v in before.items() if k.endswith("demo-skill-a/SKILL.md")},
        )

    def test_kinds_outside_capabilities_plan_as_unsupported(self):
        h = Harness(self, False)
        d = h.desired()
        plan = h.plan(d)
        for kind in Kind:
            if kind in self.caps(h) or kind is Kind.SKILL_SWITCHES:
                continue
            ops = h.plan_kind(kind, d)
            self.assertTrue(ops, f"{kind.value} is not declared and is silently dropped")
            for op in ops:
                self.assertIsInstance(op, Unsupported, f"{kind.value}: {op}")
                self.assertEqual(op.kind, kind)
                self.assertEqual(op.tool, h.adapter.id)
                self.assertTrue(op.reason)
            self.assertTrue(
                any(isinstance(o, Unsupported) and o.kind is kind for o in plan.ops),
                f"{kind.value} is missing from the full plan",
            )

    def test_run_cli_ops_have_an_inverse(self):
        for seed in (False, True):
            with self.subTest(seed=seed):
                h = Harness(self, seed)
                d = h.desired()
                for desired in (d, h.changed(d), h.reduced(d)):
                    self.assert_inverses(h.plan(desired))  # before the engine would refuse it
                    h.sync(desired)
                h.owned = {kind: set() for kind in CORE_KINDS}
                h.plan(h.changed(d))
                self.assert_inverses(Plan(h.all_ops()))

    def assert_inverses(self, plan: Plan) -> None:
        for op in plan.ops:
            if isinstance(op, RunCli):
                self.assertTrue(list(op.argv), "RunCli with no argv")
                self.assertTrue(list(op.inverse_argv), f"RunCli {list(op.argv)} has no inverse")
                self.assertIsNotNone(op.subject, f"RunCli {list(op.argv)} names no item")
                self.assertIsNotNone(op.storage, f"RunCli {list(op.argv)} names no storage")
                self.assertNotEqual(list(op.argv), list(op.inverse_argv))
                self.assertTrue(all(isinstance(x, str) for x in op.argv))
                self.assertTrue(all(isinstance(x, str) for x in op.inverse_argv))

    # for the negative tests: how many RunCli ops the runs above produced
    def run_cli_count(self, h: Harness) -> int:
        return sum(isinstance(op, RunCli) for op in h.all_ops())


__all__ = ["AdapterContract", "Desired", "Harness", "snapshot", "is_under"]
