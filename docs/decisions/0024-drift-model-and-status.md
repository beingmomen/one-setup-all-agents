# 0024: Drift model and status v1-additive

Status: Accepted

Updated on the enumeration of stored items by [0037](0037-stored-item-keys.md).

This updates the `status` command of [0018](0018-commands-sync-status-undo.md) and adds two
optional read methods to the adapter interface of [0009](0009-adapter-interface-v1.md), without
changing its existing rules. It is implemented by #15.

## Context

`status` reports one coarse state per tool and kind. A single `Conflict` can hide executable work in
the same kind, `claims` and `releases` are reported together, and a local item that the source does
not know is not shown at all. The readers also filter members (for example entries the Codex
decoder skips), so the absence of an item in a reader result does not prove that it is absent in
the tool. `resolve` ([0026](0026-resolve-command.md)) and the session notice
([0025](0025-session-notice-and-host-surfaces.md)) need one honest, per-item view.

## Decision

**Four drift states.** In global scope every eligible comparison of one tool, kind and item key has
at most one state:

- `local_only`: only the local item is present;
- `shared_only`: only the effective shared item is present;
- `different`: both are present and their owned views differ;
- `unreadable`: observation or comparison is not possible.

Proven equal and proven absent on both sides give no state. Ownership is a field, not a state. A
plan `Conflict` is not a state: it is a blocker of the item. `Unsupported` is a capability gap and
never creates drift by itself. Disabled and uninstalled tools have no active comparisons. Unfinished
operations stay an overlay as in [0022](0022-interrupted-cli-recovery.md).

**Effective shared state.** Classification uses what the source wants for that tool
(`desired_for`: `tools`, `skills_exclude`, and later `disabled_for` of
[0028](0028-source-schema-disable-and-shared-skills.md)).

- An unowned local member whose key the source deliberately leaves out for this tool produces no
  record. An owned one stays visible as an owned `local_only` record. Its `sync_action` is `remove`
  only when the finalized `sync` plan has an executable content removal for it. A blocked withdrawal
  (for example by the baseline rule of [0027](0027-engine-v1-1.md) or a shared consumer) or a
  ledger-only withdrawal has `sync_action: "none"` and carries the blocker or metadata advice.
- When the source has no `instructions.md`, instructions are unmanaged. A readable local
  instructions file is then an unowned `local_only` record with `origin: "unknown"` and
  `sync_action: "none"`, so it alone does not cause exit 2 (see Exit codes), and `resolve import`
  can act on it. An owned file in that case keeps its true `owned` value and also has
  `sync_action: "none"`. An absent shared file never authorizes deleting or withdrawing local
  instructions.

**`origin`.** It says which side moved away from the last recorded agreement (the baseline of
[0027](0027-engine-v1-1.md)). It names no author and no order of events.

- With a valid baseline of the same `basis`: only the local view differs from it → `local`; only
  the shared view differs → `shared`; both differ → `both`. Proven absence counts as a value.
- No baseline, a different `basis`, or an `UNKNOWN` input → `unknown`. Unowned items have no
  baseline, so their `origin` is always `unknown`. Until #16 ships, every record has `unknown`.

**Raw observation.** `ToolAdapter.raw_member(env, scope, kind, key)` returns adapter-private bytes
for a present member, `None` only for verified absence, and `UNKNOWN` when inspection is not
possible. It defaults to `UNKNOWN`. Built-in adapters return the raw stored MCP member (also one the
neutral reader skips), the exact managed instructions bytes, and for skills a cheap descriptor of
the entry (plain folder, link or junction including a dangling one, marked copy, manifest
membership) with no tree content except the existing marker of a marked copy. A whole tree hash is
used only in a bounded comparison or an import. Raw bytes never enter output or the journal. A
positive normalized read may support display; a negative one never grants authority to act on
absence.

**Legacy mode for drop-in adapters.** An adapter that does not override `raw_member` keeps today's
`status` summaries and exit rules, from its plan ops and reader problems. The default does not make
it `unreadable`. Whenever its unchanged summary would otherwise cause an exit 2 that no row
explains, it gets a kind-wide compatibility row (below) with the matching executable direction,
blocker or unreadable state. The adapter contract test requires every built-in adapter to override
`raw_member`, and #15 adds a status and exit test for a drop-in adapter.

**One comparison projection.** 0009 gets one optional method:

```python
def owned_view(self, env, scope, kind, key, *, member, desired) -> OwnedView: ...

@dataclass(frozen=True)
class OwnedView:
    basis: str                      # id of the projection rule; changes when the rule changes
    local: bytes | None | Unknown   # local member projected on the fields this adapter owns
    desired: bytes | None | Unknown # desired value projected the same way
```

`basis` identifies the effective projection, including any conditional field set that affects
the comparison, also when a side is absent. Equality is equality of `local` and `desired` under the
same `basis`, both known. An unknown side
gives no equality claim. The projection may depend on the desired value (the Codex timeout rule of
[0012](0012-codex-adapter-and-shared-links.md)) and reuses each adapter's existing reconciliation
rules. The default handles only what it can compare faithfully and otherwise returns `UNKNOWN`.
The same projection feeds equality and the baseline digest, so they cannot disagree.

The contract test is one-way. Over every built-in adapter's fixtures: equal projections need no
item-content op, once independent blockers and metadata-only ops are excluded; and what a plan wrote
reads back as the desired projection. A `Conflict` on an equal item is allowed (an override file,
the literal-header rule of [0021](0021-mcp-source-and-adapter-alignment.md)) and is tested on its
own. A plan with no op does not prove equality.

**Status JSON.** Schema 1 stays. A new top-level array `changes` is always present (empty when
uninitialised or on a fatal error). Existing fields keep their meaning.

| Field | Contract |
|---|---|
| `id` | 16 lowercase hex characters, or `null` on a kind-wide row |
| `tool` | registered adapter id |
| `kind` | `instructions`, `mcp` or `skills` |
| `name` | masked item name, or `null` on a kind-wide row |
| `state` | `local_only`, `shared_only`, `different`, `unreadable`, or `null` on an issue-only row |
| `owned` | boolean, or `null` on a kind-wide row |
| `origin` | `local`, `shared`, `both` or `unknown` |
| `sync_action` | what a plain `sync` would do now: `add`, `update` (a remove-and-add replacement included), `remove` or `none` (metadata-only work included) |
| `recommendation` | `sync`, `resolve`, `inspect`, `recover` or `none` |
| `blockers` | array of masked, human-readable strings; empty when none |
| `details` | `null` without `--details`; else `{"paths": [...], "diff": [...]}`, masked, display only |

- `id` is the first 16 lowercase hex characters of SHA-256 over UTF-8
  `"global\0" + tool + "\0" + kind + "\0" + key`. NUL is refused in the components. The id is
  emitted as validated data after the masking of user-controlled fields, so the output mask does not
  hide it. It carries no authority and no secrecy; [0026](0026-resolve-command.md) re-resolves it.
- An issue-only row (`state: null`) is an item with a blocker and no difference. It has a real
  `id`, `name` and `owned`.
- A kind-wide row has `id`, `name` and `owned` set to `null` for a problem that no single member
  explains. A failed container read is a kind-wide row with `state: "unreadable"` and produces no
  guessed member records. Other kind-wide rows have `state: null`.
- At most one row per item. Order is not guaranteed. Stable: member names, types, enum meanings and
  the id recipe. Text in `name`, `blockers` and `details` is display only. Consumers ignore unknown
  members and treat an unknown enum value as needing attention.
- `sync_action` is derived from structured per-item plan attribution and observed presence, never
  by parsing op descriptions. A conflict in a kind does not hide independent changes in it.
- `recommendation: "resolve"` is emitted only once the `resolve` command exists (#17).

**Exit codes.** This is the only exit rule; other sections refer to it. `status` exits 2 when any
row has `sync_action` other than `none`, a non-empty `blockers`, or `state: "unreadable"`, or when
an operation is unfinished. Otherwise it exits 0, so unowned `local_only` inventory with no blocker
and no executable effect gives 0. With these rows, `changes` explains every exit 2 except unfinished
operations, which stay in `unfinished_operations`. Exit 1 for source and state errors is unchanged.
Argparse usage errors stay outside the status envelope.

**Flags.**

- `--tool ID` is repeatable. It filters tools, kinds and `changes`, but not
  `unfinished_operations`: those stay listed with their known attribution or unknown scope, and
  keep their exit effect, because they block the next write in this state directory.
- `--details` shows the masked paths, diffs, origin, recommendation and blockers. It works with
  `--json`.
- `--quiet` cannot be combined with `--json` or `--details` (usage error). It prints nothing when
  nothing would cause exit 2 under the rule above. Otherwise it prints one line, by
  priority: unfinished operation (recovery command) → unreadable → conflict or missing CLI → drift
  that `sync` can fix (`run 'all-agents sync'`). It never says `sync` for the first three. It exits
  0 except for errors.
- `status` and `status --details` write nothing (no baseline, no state directory).

## Limits

- Project scope is out of scope; ids are defined for global scope only. A later scope adds its own
  prefix, so global ids do not change.
- `origin` is only as good as the baseline. It is `unknown` until #16 records baselines.
- Before #18 there is no `disabled_for`; the effective shared state is `tools` and `skills_exclude`.
