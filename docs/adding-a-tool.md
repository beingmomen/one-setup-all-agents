# Guide to Adding a New Tool Adapter

This guide walks you through adding a new tool adapter to `one-setup-all-agents`.

Before starting, read `docs/decisions/0008-adapter-engine-boundary.md` and `docs/decisions/0009-adapter-interface-v1.md`.

## The Core Rule: Separation of Concerns

The central architectural rule of this project is:

> **Adapters detect, read and plan. They never write.**

Only the `engine/` package writes files, takes backups, manages locks, writes journals, and executes undos. Because adapters only plan operations (`Op` objects) rather than executing them, every tool gets atomic updates, backup snapshots, drift protection, and complete multi-step undo for free.

## Prerequisites

- Python 3.11 or newer.
- No new runtime dependencies: all adapter logic must rely exclusively on the Python standard library.
- Neutral fixtures: test fixtures must never contain real user paths, personal usernames, real tokens, or machine-dependent paths.
- Two boundary tests protect this architecture:
  - `tests/test_tool_boundary.py`: static boundary test asserting that no file outside `adapters/` (and its tests) references any concrete tool id, label, or tool-specific configuration file.
  - `tests/test_drop_in_tool.py`: dynamic boundary test proving that an adapter can be added in a single module without touching engine or model code.
  - See `tests/demo_tool_adapter.py` for a complete reference implementation of a drop-in adapter.

## The ToolAdapter Contract

Every adapter inherits from `ToolAdapter` (in `src/one_setup_all_agents/adapters/base.py`).

### Required Class Attributes

- `id`: A unique, short lowercase identifier used in CLI arguments and journal ledgers (e.g. `"demo-tool"`).
- `label`: A human-readable display name (e.g. `"Demo Tool"`).
- `capabilities`: A `frozenset[Kind]` listing the configuration kinds this tool can express (`Kind.INSTRUCTIONS`, `Kind.MCP`, `Kind.SKILLS`).

### Optional Terminal notice methods

The defaults stay silent. See [ADR 0044](decisions/0044-terminal-first.md).
Implementing these methods does not enable hook installation.

- `override_env_names` lists allowed directory overrides. Never include credentials.
- `session_context(event, environ)` checks the host event after the launcher has verified an interactive root Terminal session. Reject unknown sources, forks and child events.
- `render_notice(message)` encodes one ASCII line for display to the user. Keep it out of model context.

### Discovery Methods

- `detect(env)`: Abstract method. Checks whether the tool is installed in `env` and returns a `Detection` object containing installation status, configuration directory roots, and any detection warnings. It is strictly read-only and never spawns processes.
- `version_probe(env, binary)`: Declares how to probe the binary's version without executing it directly during detection. Defaults to `VersionProbe((str(binary), "--version"), parse_version)`. Return `None` if running the tool has unavoidable side effects.
- `paths(env, scope)`: Abstract method. Returns a `Paths` dataclass containing the locations of instructions, MCP configuration, settings, and skills directory for the given `Scope` (e.g. global). All paths must be derived from `env.home` or `env.environ`; never query the host operating system directly.

### Reading Methods

- `read_instructions(env, scope)`: Abstract method. Reads and returns the current `Instructions` file (with `path` and decoded `text`), or `None` if absent.
- `read_mcp(env, scope)`: Abstract method. Reads the tool's configured MCP servers into a dictionary `{name: McpServer}`, including any unowned user servers.
- `read_skills(env, scope)`: Abstract method. Reads the skills visible to the tool, returning a list of `SkillRef`.
- `snapshot_files(env, scope)`: Returns a tuple of existing configuration file paths to preserve in the safety backup snapshot prior to any writes. Defaults to paths for instructions, MCP, and settings.
- `import_notes(env, scope)`: Returns a list of `ImportNote` items describing unimported secrets or unsupported settings during initialisation. Defaults to an empty list. Set `renamed` on a note whose value is a reference to a variable of another name, so that the advice says to rename it.

### Item Methods (optional)

`status` uses the first three methods to report every item on its own row (`docs/decisions/0024-drift-model-and-status.md`, `docs/decisions/0037-stored-item-keys.md`). `sync` uses `raw_member`, `owned_view` and `local_view` to see whether an owned item is still as it was when the tool and the shared config last agreed (`docs/decisions/0027-engine-v1-1.md`). All are read-only, and the bytes they return stay inside the program: they are compared and hashed, never shown.

- `raw_member(env, scope, kind, key)`: Returns one stored item exactly as the tool holds it, including an entry that `read_mcp` or `read_skills` skips. Return `None` only when the item is proven absent, and `UNKNOWN` when it cannot be inspected (a file that does not parse, no permission). For a skill, return a cheap description of the entry (its kind and target), not its content. Defaults to `UNKNOWN`.
- `raw_keys(env, scope, kind)`: Returns the keys of all stored items of one kind as a `frozenset`, including those that `read_mcp` or `read_skills` skips (an entry without a command or URL, a skill link whose target is missing). It must hold every key that the readers return, and `raw_member` must not return `None` for a key in it. Leave out what is no item, such as a plain file in the skills folder. Return `UNKNOWN` when the items cannot be listed. Defaults to `UNKNOWN`: `status` then does not list the items that your readers skip, unless the shared config or the ledger names them.
- `owned_view(env, scope, kind, key, *, member, desired)`: Returns an `OwnedView(basis, local, desired)`: both sides of one item, projected on the fields your adapter owns. `member` is the result of `raw_member`, and `desired` is the neutral value of this item or `None`. Equal sides promise that the plan holds no operation that changes the item's content, so use the same comparison rule as your `plan_*` methods. The local side must depend only on what the tool holds: if a change in the shared config moves it, `sync` takes that for an edit in the tool. Change `basis` whenever the rule or its set of fields changes, and let `local_view` still answer for the old one, or every item recorded by it becomes a conflict. The default compares instructions byte for byte and claims nothing about MCP servers and skills. A hash of the local side is stored in the ledger, so a value that may be a secret must not be a field you own.
- `local_view(env, scope, kind, key, *, member, basis)`: Returns the local side of `member` by the rule named `basis`, which an earlier `owned_view` used. Override it only when your set of fields depends on `desired`, for example a timeout that counts only when the shared config sets one. Return `UNKNOWN` for a rule you do not know, and also when the item holds a value that only the present rule covers: it was never recorded, so somebody else set it. The default knows the rule that `owned_view` uses for `desired=None`, and the older rules of `linked_skill_view`.

An adapter that does not override `raw_member` can only add items: `sync` reports a conflict for every owned item it would change or remove, because nobody can tell whether it was edited in the tool. `status` then reports the tool per kind, from its plan and its reader problems. `adapters/_common.py` has helpers for the usual layouts (`stored_item`, `stored_keys`, `whole_file_view`, `entry_view`, `linked_skill_view`). The contract suite runs its per-item checks only when `raw_member` is overridden, and the check on the keys only when `raw_keys` is overridden too; every built-in adapter must override these three methods.

### Planning Methods

- `plan_instructions(env, scope, desired, owned)`: Abstract method. Compares `desired` instructions against the current state and returns `Op` objects. If the file exists and is unowned, return a `Conflict`.
- `plan_mcp(env, scope, desired, owned)`: Abstract method. Compares desired MCP servers against current servers, updating only owned entries. Returns `Op` objects (e.g. `EditFile` or `RunCli`).
- `plan_skills(env, scope, desired, owned)`: Abstract method. Compares desired skills against current skills and returns `Link` ops linking or unlinking skill directories.
- `plan_skill_switches(env, scope, disabled, active, owned, *, planned_targets, visibility)`: Optional. Declare `skill_disable_supported` if the tool can disable one skill while its folder entry remains available to another reader. Return verified native edits with separate `Kind.SKILL_SWITCHES` claims and releases. The engine supplies new link targets and visibility preferences, including those outside the current write scope. Implement `raw_member` and `owned_view` for the switch, and leave foreign settings intact. The default produces no native edits.
- `wanted_links(env, scope, desired)`: Returns a `WantedLink` for every skill link this adapter wants, whether or not it plans an op for it, also when the source folder is missing. `sync` asks every enabled and installed tool, also one that `--tool` does not select, and never removes a link in a shared folder that one of them still wants. Leave `Link.consumers` alone: the engine sets it. When another tool still wants the link, the engine turns your removal into a `Transfer`, which changes only the ledger.
- `plan_hooks(env, scope, desired, owned)`: Hook planning for future releases. Default returns an `Unsupported` op.
- `plan_permissions(env, scope, desired, owned)`: Permission planning for future releases. Default returns an `Unsupported` op.
- `plan_memory(env, scope, desired, owned)`: Memory planning for future releases. Default returns an `Unsupported` op.

### Normalization and Documentation

- `normalize_instructions(text)`: Normalizes instruction text to match what survives a write and read cycle. Defaults to returning `text` unchanged.
- `normalize_mcp(servers, env=None)`: Normalizes desired `McpServer` mappings by stripping fields the tool's format cannot store (e.g. resetting `startup_timeout_sec=None`). Anything not explicitly stripped must survive round-trip tests. Leave a server out of the result when the tool cannot hold it at all, so when `plan_mcp` would refuse to write it. `env` (passed by `init` and the contract tests) lets a tool whose format depends on its existing config file answer for that file; ignore it otherwise.
- `mcp_stored_fields(server, env)`: Returns the `McpServer` field names the tool keeps for a server like `server` (http or stdio), as a `frozenset`. `resolve` uses it for `promote`: a field that is not listed keeps its shared value. List only fields that survive a `normalize_mcp` round trip. Defaults to an empty set, which means "not known", and `promote` is then not offered for the tool.
- `mcp_left_out(env, scope, name)`: Returns a `LeftOut` with what the stored entry `name` holds and `read_mcp` does not carry over. `unread` names what belongs to a field of `McpServer` but was not read exactly: `resolve` then does not take the entry into the shared config. `tool_only` names the settings that only this tool knows: `resolve` says that the shared config does not get them, and refuses when one of them may limit what the server can do. An empty value counts there, only a null does not. `off` repeats those of `tool_only` that are `false`, and `empty` those that are an empty list. What has an import note is in neither. Defaults to `None`, which means "not known", and `import` and `promote` are then not offered for the tool.
- `instructions_refusal(text)`: Returns why the tool could not hold `text` as its instructions, or `None`. `resolve` asks every enabled tool, installed or not, before a version of one tool becomes the shared instructions, and `plan_instructions` must refuse the same texts. Defaults to `None`: the tool holds any text.
- `planned_member(env, scope, name, ops)`: Returns what `raw_member` will return for the MCP server `name` once `ops` have run, without running anything. `resolve` compares it with the stored entry to show every value that is added, changed or deleted. Defaults to `UNKNOWN`, and `resolve` then does not write this tool.
- `mcp_atomic_replace` defaults to false. Set it only when every MCP write replaces a file atomically, so hard links to other names retain their content.
- `policy_structure(raw, name, *, writing)` checks the exact MCP file bytes for ambiguity that ordinary readers might hide. The default adds no checks beyond `raw_keys` and `raw_member`. Reject duplicate containers and ambiguous candidates. When a CLI rewrites the container, also reject duplicate sibling keys for a write.
- `switch_only(env, before, after, enabled)` proves that an existing native member changes only its effective switch to the requested value. Compare all other fields recursively, including types and unknown fields. Reject ambiguous switches. The default returns false, leaving existing entries untouched by policy changes.
- `notes()`: Returns a list of strings documenting known limits or quirks of the tool displayed by `status`.

### Native MCP disable

Declare `mcp_disable_supported: ClassVar[bool] = True` only when the adapter can store,
read and project both switch values without removing the server. Exercise off, on and
repeat sync for every native layout in a temporary home. The default is false. For a
per-tool disable the engine then withholds the name from both desired and owned planner
inputs and reports a conflict. Keep global disable behavior in the adapter. For a global
withdrawal gap, include exact item references and masked messages in `Unsupported.global_gaps`
and unrelated messages in `other_gaps` so replanning can preserve the right explanations.
Report unowned literal headers through `import_notes` without their values.

## Operation Rules

When planning operations, every adapter must adhere to the following rules:

1. **Claims and Releases**:
   - Every state-modifying op (`EditFile`, `RunCli`, `Link`) must set `claims` for items it creates or updates, and `releases` for items it removes.
   - Items are referenced by `ItemRef(adapter.id, kind, item_key)`.
   - The engine ledger uses these to track ownership, and `status` takes the direction of a change (add, update or remove) from them. A `description` is for people only and is never parsed.
   - An op that changes something without a claim or a release says what in `affected`, as `(tool id, kind)` pairs, so that `status` can name it while an operation is unfinished.
2. **Mandatory Inverse for CLI Commands**:
   - Every `RunCli` operation must specify `inverse_argv`.
   - Without an inverse command, the engine cannot undo changes.
   - The adapter must override `raw_member` and `owned_view`. The engine reads the item through them right before and after every command and every inverse.
   - One command changes one item. Name it in `subject`, also in a step that neither claims nor releases it (the removal half of a replacement).
   - `storage` is the file that holds the item. It must be the path that `paths()` returns for that kind.
   - `before` is `fingerprint(member)` from `engine/clistep.py`, where `member` is what `raw_member` returns for the state the plan was made from (`None` when the item is absent).
   - `wanted` is the neutral value the item must have afterwards, or `None` when it must be gone. It is compared through `owned_view`.
   - `keeps` is optional: a pure function that says whether the stored item still has the fields you promised to carry over.
   - A command that fails, or an item that does not read back as wanted, needs manual recovery. Do not plan a command whose result the tool stores in another form than `owned_view` accepts.
3. **Conflict Over Overwrite**:
   - Never overwrite existing, unowned configuration. If a user already created a server or file that differs from `desired`, yield a `Conflict` op instead of replacing it.

4. **One Op per Place**:
   - Combine all changes of one file into one `EditFile`. Two ops that meet in one file or folder are refused, also through a link or another spelling, and so is a file or link op on the `storage` of a command.
   - The order of the ops within your adapter is kept, but all commands of a run come first, then the shared source files, then the files and links of the tools.

## Testing and Contract Suite

### Reusable Contract Suite

Every adapter is tested against `tests/adapter_contract.py`. To plug into the contract test runner:

- `REGISTERED_SEEDS`: In `tests/test_adapter_contract.py`, map your adapter id to a seed function `seed_home(env)` that creates initial fixture files (e.g. the user's own native config before `all-agents`).
- `REGISTERED_EXTRAS`: Optional mapping in `tests/test_adapter_contract.py` from adapter id to a function returning extra members for its contract class (the hooks `make_env` and `make_cli` of `AdapterContract`, needed by an adapter that plans `RunCli` ops).
- `unwritten_mcp`: Hook returning names of harness desired MCP servers that this adapter deliberately does not write (defaults to `frozenset()`).
- `removable_mcp`: Hook specifying the name of an MCP server to delete during the removal test (defaults to `"demo-remote"`).

## Registering the Adapter

Once your adapter class is implemented, register it in `src/one_setup_all_agents/adapters/__init__.py`:

1. Import your adapter class (e.g. `from .demo_tool import DemoToolAdapter`).
2. Add the adapter class to the `ADAPTERS` tuple:

```python
from .demo_tool import DemoToolAdapter

ADAPTERS: tuple[type[ToolAdapter], ...] = (
    # ...,
    DemoToolAdapter,
)
```

Adding the adapter to `ADAPTERS` in `adapters/__init__.py` automatically exposes it to discovery, reading, planning, CLI help text generation, and the boundary tests.

### Platform Behavior Rule

Always label unverified platform behavior. If a file location or CLI option is not confirmed by a live test on a given operating system (Windows, Linux, macOS), state that it is unverified in your docstrings, in `notes()`, and in the accompanying decision record. Never guess platform behaviors.

## Worked Example

Below are excerpts from `tests/demo_tool_adapter.py` illustrating a complete adapter implementation.

### Class Definition and Paths

<!-- excerpt: tests/demo_tool_adapter.py -->
```python
class DemoToolAdapter(ToolAdapter):
    id = "demo-tool"
    label = "Demo Tool"
    capabilities = frozenset({Kind.INSTRUCTIONS, Kind.MCP, Kind.SKILLS})

    # -- discovery ----------------------------------------------------------------------

    def detect(self, env: Env) -> Detection:
        root = env.home / ROOT_NAME
        return Detection(installed=root.is_dir(), config_roots=(root,))

    def paths(self, env: Env, scope: Scope) -> Paths:
        root = env.home / ROOT_NAME
        return Paths(
            instructions=root / "DEMO.md", mcp=root / "demo-tool.json", skills_dir=root / "skills"
        )
```

### Reading State and Planning Instructions

<!-- excerpt: tests/demo_tool_adapter.py -->
```python
# -- reading ------------------------------------------------------------------------


def read_instructions(self, env: Env, scope: Scope) -> Instructions | None:
    path = self.paths(env, scope).instructions
    if not path.is_file():
        return None
    return Instructions(path=path, text=path.read_bytes().decode("utf-8"))


def read_mcp(self, env: Env, scope: Scope) -> dict[str, McpServer]:
    raw = _raw_servers(self.paths(env, scope).mcp)
    return {name: _decode(name, entry) for name, entry in raw.items()}


def read_skills(self, env: Env, scope: Scope) -> list[SkillRef]:
    return read_skill_dir(self.paths(env, scope).skills_dir)


# -- planning -----------------------------------------------------------------------


def plan_instructions(self, env: Env, scope: Scope, desired: str, owned: Owned) -> list[Op]:
    path = self.paths(env, scope).instructions
    return plan_whole_file_instructions(self.id, path, desired, owned)


def plan_skills(
    self, env: Env, scope: Scope, desired: Sequence[SkillRef], owned: Owned
) -> list[Op]:
    return plan_skill_links(self.id, self.paths(env, scope).skills_dir, desired, owned)
```

### Planning MCP with Conflict Detection

<!-- excerpt: tests/demo_tool_adapter.py -->
```python
def plan_mcp(
    self, env: Env, scope: Scope, desired: Mapping[str, McpServer], owned: Owned
) -> list[Op]:
    path = self.paths(env, scope).mcp
    old = path.read_bytes() if path.is_file() else None
    current = _raw_servers(path)
    ops: list[Op] = []
    upserts: dict[str, dict] = {}
    for name, server in desired.items():
        entry = _encode(server)
        if current.get(name) == entry:
            continue
        if name in current and name not in owned:
            reason = "an MCP server with this name exists and was not created by all-agents"
            ops.append(Conflict(self.id, Kind.MCP, name, reason, path))
            continue
        upserts[name] = entry
    removals = [n for n in sorted(owned - desired.keys()) if n in current]
    if upserts or removals:
        ops.append(self._edit(path, old, upserts, removals))
    return ops


def normalize_mcp(
    self, servers: Mapping[str, McpServer], env: Env | None = None
) -> dict[str, McpServer]:
    return {n: replace(s, startup_timeout_sec=None) for n, s in servers.items()}
```
