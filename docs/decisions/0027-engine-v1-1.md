# 0027: Engine v1.1

Status: Accepted

Updated on a shared entry that leads through another entry by [0040](0040-entries-that-lead-through-another-entry.md).

This updates the journal, ledger and `undo` guarantee of [0005](0005-journal-backup-ledger.md), the
boundary of [0008](0008-adapter-engine-boundary.md), the `RunCli` op of
[0009](0009-adapter-interface-v1.md), the engine of [0010](0010-engine-v1.md), the
Claude Code CLI steps of [0011](0011-claude-code-adapter.md), the shared links of
[0012](0012-codex-adapter-and-shared-links.md), the CLI recovery of
[0022](0022-interrupted-cli-recovery.md), and adds a global flag to
[0018](0018-commands-sync-status-undo.md). It is implemented by #16, split into three parts (see the
end). All three parts are implemented.

## Context

`resolve` ([0026](0026-resolve-command.md)) needs writes that the engine cannot do safely today:
deleting an unowned item, changing ownership without a file op, and updating an owned item only
when nobody changed it since the last agreement. Some existing gaps also matter now: effects start
before every observation is checked, a CLI step has no subject check, recovery of an operation with
no entries is undefined, and a scoped `sync` can unlink a skill link that another tool still uses.

## Decision

**Format 2.** `LEDGER_VERSION` and `JOURNAL_VERSION` become 2. The new reader accepts 1 and 2.

- No new guarded CLI entry, independent ledger-table delta or ledger-only transfer is written
  before the format-2 barrier is active.
- If a format-1 operation is unfinished, `sync` and `resolve` refuse with their existing recovery
  exits and name `undo --recover` (0022). The user finishes it through that targeted recovery with
  the new executable; that recovery follows 0022 and does not upgrade.
- The upgrade happens in the first approved run that writes an operation (an `undo` counts too)
  when nothing is unfinished: the ledger is upgraded under the lock, before that run's journal is
  opened.
- Reads, previews, dry runs, cancelled runs and runs refused in preflight never upgrade.
- Old journals are not rewritten. They stay readable and undoable with the rules of 0022, with a
  warning that their subject state cannot be checked. There is no down-migration.
- A 0.1.2 `sync` that was already planned can resume after the newer process stops between the
  ledger upgrade and the first format-2 journal. It may leave an empty format-1 open journal before
  it fails on the upgraded ledger. Recovery closes that stub without running any tool operation.
  #16 has a test for this race.
- Cost: after the first write, 0.1.2 refuses `status`, `sync` and `undo` on that state directory;
  use the newer version. The error for an unknown newer version says so in plain words. An owned
  item that already differs at the upgrade has no baseline and becomes a `Conflict` (see Baseline).
  The changelog and release notes of #16 state both costs and tell users to run `all-agents sync`
  before upgrading.
- Reason: 0.1.2 ignores fields it does not know. Run on format-1 state of this design, its `undo`
  of a ledger-only operation reports success and leaves the table change in place, a false success
  it cannot produce on its own state. The released reader refuses an unknown version
  ([0016](0016-unknown-formats-are-refused.md)), so a version bump is the barrier that works.

**Preflight.** Under the write lock and before the operation is opened, the engine refuses
unfinished work and checks again the confirmed source, the relevant ledger refs (and baselines, from
16c on), the tool states, the shared consumers, and path and subject identities. It verifies every
original file hash, every link precondition and the first CLI state per subject. A target-exists
check is deferred only for a target that a validated earlier op in the same batch produces, and is
checked again when the link runs. Each effect's own preconditions are checked again right before it
runs. Preview and apply use the same finalization.

- A stale batch-start preflight writes no operation journal, ledger delta, source effect or tool
  effect. Taking the lock (the lock file) and the 0036 permission repair are allowed.
- A later mismatch stops execution and reverts the verified effects where that is safe; otherwise
  the operation stays pending (0022). `resolve` exit codes for both cases are in 0026.

**Order.** CLI steps first, then source files, then tool files and links. A batch where a CLI step
depends on a file or link written in the same batch is refused.

**Path identity.** A path is identified by its named entry, `realpath(parent)/name`, compared with
the rules of the destination file system. An `EditFile` also has its effective write target (a final
file symlink is followed, as today). The engine refuses with `PlanError`: two ops on one named entry
that cannot be combined, two named entries with the same effective target, an `EditFile` and a
`Link` on one entry, an uncertain alias, and a file or link op on storage that a `RunCli` in the
same batch declares. Identity is resolved again under the lock and must equal the preview's.
Combining several edits of one file into one write moves to #18 (see Composition).

**CLI steps.** A planned adapter `RunCli` carries `subject: ItemRef`, its declared storage target,
the expected raw before fingerprint and the semantic wanted result. The journal entry records:

| Field | Contract |
|---|---|
| `subject` | the item the step changes |
| `storage` | SHA-256 of the resolved path of the CLI-owned storage for that subject (for Claude, `.claude.json` after `CLAUDE_CONFIG_DIR`); no environment values |
| `before_fingerprint` | SHA-256 of the subject's raw member (every stored field) before the step; distinct `ABSENT` and `UNKNOWN` |
| `after_fingerprint` | the observed raw fingerprint after the step |
| `effect` | `"none"` only for a step that was never launched |
| `inverse_started` | written durably before every inverse is launched |

- At batch preflight and again right before each launch, the storage identity must equal the
  previewed one and the raw fingerprint must equal `before_fingerprint` (for a chained step, the
  verified after-state of the previous step). A fingerprint matches only when both observations are
  known, proven `ABSENT` included; `UNKNOWN` never matches.
- A mismatch at batch preflight opens no operation. A mismatch after the operation is open means
  the step is not launched: it may be recorded with `effect: "none"`, and the run fails and reverts
  its verified steps. `effect: "none"` entries are ignored by the ambiguity check and by revert.
- A verified forward step needs exit 0 and a known readback: the subject's owned view equals the
  wanted one (or is proven absent for a removal), and native fields the adapter promised to keep
  are kept.
- A launched step with a nonzero exit stays ambiguous (0022), even when a readback equals the before
  state: equal end states do not prove that the command made no other effect. If the child may
  still be running, nothing is inferred from a snapshot and no inverse runs.
- Manual recovery of an ambiguous fingerprinted step (0022) requires that the child has stopped.
  The engine then verifies that the subject's raw fingerprint equals `before_fingerprint` (the
  manually restored state) and that the storage identity matches, acknowledges the step without
  running its inverse, and preflights the earlier verified transitions before reverting them. For
  an interrupted inverse the after-state is not required, because the inverse may already have
  restored the before-state.
- Undo and recovery check the newest still-effective entry per subject before any ordinary path
  restore. Right before each automatic inverse, they check the storage identity and the matching
  `after_fingerprint` again, then write `inverse_started`. A verified inverse needs a successful
  runner result and a readback equal to `before_fingerprint`; otherwise it is unverified (0022).
- A missing observer, a mismatch or an unknown state allows no automatic inverse, also under
  `--force`; `--force` may only acknowledge manual recovery (0022).
- Entries from format-1 journals undo as today, with one warning line. `inverse_started` is written
  before their inverse too.
- The raw-fingerprint and owned-view callbacks are injected from `commands/`; `engine/` imports no
  adapter.

**Ownership inputs.**

- `delete_authority` is a confirmed grant that names one unowned ref, its observed native member
  and its destination identity. It needs exactly one genuine removal effect that releases that ref
  and no claiming effect for it. Before the journal opens and right before the removal, the engine
  proves that the ref is still unowned, the member is present in the confirmed state, the target
  identity is unchanged, every remaining consumer is protected, and an inverse or backup can
  restore it. An unknown or changed state refuses the grant. It gives no authority to replace,
  claim or edit another member, and it is kept apart from ownership: undo restores the item
  unowned.
- `disown` removes ownership with no tool op. It is allowed only under the lock when a fresh
  `raw_member` returns `None`, and only inside a confirmed `resolve` write. `sync` never disowns.

**Baseline.** The ledger keeps a baseline per owned item: the `basis` and SHA-256 of its owned view
([0024](0024-drift-model-and-status.md)), or the `basis` with `ABSENT`. Unowned items have none.

- Every verified write that leaves both sides equal records the new baseline in the same operation.
  A release or `disown` removes it in the same operation.
- Backfill: an approved `sync` evaluates the owned refs in its selected managed scope, also refs
  proven absent on both sides. A new or changed baseline is previewed as executable ledger-only work
  before the "nothing to do" exit, checked again under the lock and journaled even without a tool op.
  A still-managed owned ref with verified absent local and shared sides records `(basis, ABSENT)`.
  An unknown observation or an unmanaged kind gives no such proof. `status`, previews and dry runs
  never write a baseline.
- **Rule:** `sync` changes or removes an owned item only when its local owned view matches a valid
  baseline of the same `basis`. Otherwise the item is a `Conflict`, also with `--yes`, until the user
  reconciles it or the sides verifiably agree.
- So an owned item that vanished from both sides and later reappears by hand differs from its
  `ABSENT` baseline, and `sync` reports a conflict instead of removing it. #16 tests this through a
  normal `sync --yes` that commits an `ABSENT`-only delta and then refuses a same-name recreation.
- No baseline is derived from the journal. The four checks once proposed (newest operation done,
  item claimed, file bytes unchanged since, local view known) are not enough: a reproduced Codex case
  kept a hand-set timeout that the historical projection did not manage, and a derived baseline
  would let `sync` overwrite it. A later ADR would have to prove the historical projection.

**Ledger-table deltas and ledger-only operations.** The journal records generic per-table changes
(ownership, baseline, later deferral). An operation may consist only of such changes.

- Before any ledger replacement, the operation journal holds the operation-level tool and kind
  attribution and an idempotent before/after delta for each affected table. All affected tables are
  replaced in one atomic ledger write under the same lock. Only then are the durable phase and the
  operation status finalized.
- Recovery and undo use the recorded phase and compare every relevant current value with its
  recorded before and after values. A value already reversed is safe to repeat; an unrelated value
  or an inconsistent transition stops for inspection. An empty list of entries proves neither
  success nor failure; a zero-entry operation follows the same rules and uses the outer undo id for
  recovery. Recovery of an interrupted undo reverses every table delta, not only ownership.
- 16b keeps writing and reversing `owned_delta`, also in format-2 journals. From 16c, the reversal
  path is chosen by the fields an operation records, not by its format number: an `owned_delta`
  alone is reversed as the ownership change, and table deltas are reversed as recorded. Ownership is
  reversed exactly once.
- The settlement of interrupted restore artifacts before the path drift check of
  [0035](0035-junctions-and-safe-restore.md) stays, including its refusal to discard an independent
  replacement, also under `--force`.
- Tests interrupt before and after the table replacement, for a ledger-only apply and a ledger-only
  undo.

**Shared links.** Before a shared-path effect is confirmed or executed:

- all eligible consumers are taken from the full desired state, independent of the tools and kinds
  selected for writing (`--tool`, `--only`), and matched by physical identity;
- a withdrawal transfers ownership only when the existing entry satisfies every remaining consumer,
  checked again under the lock; the transfer is ledger-only and the entry on disk is not rewritten.
  From 16c this replaces the no-op `Link` carrier of 0012 Part B. A transfer never relinks;
- a marked copy satisfies a consumer only when its marker names the same canonical source as the
  wanted target and both its own tree and the current source tree match the marker digest;
- conflicting target requests, missing or unreadable evidence, or any unmet remaining consumer block
  writes to that path; a separate repair may run only if it satisfies every consumer and the normal
  guards;
- the preview shows releases and new claims outside the selected scope;
- before a destructive link op, the engine checks that the link can be restored (for example the
  privilege to recreate a Windows symlink).

**Global `--state-dir`.** `--state-dir DIR` is a global flag before the subcommand. Precedence: the
flag, then `ALL_AGENTS_STATE_DIR`, then the default. 0036 applies to the effective state directory.
A recovery hint includes `--state-dir` whenever the effective directory differs from the default
computed without overrides, shown through `mask_home` and quoted for the platform, or as a marked
placeholder when that is not possible.

**Undo guarantees.** File-backed effects are restored to exact bytes, as 0005 promises. CLI effects
restore the verified member through the tool's inverse, as 0011 accepted; the CLI container is not
byte-equal. #16 tests both guarantees. An item-level undo for files a tool rewrites after `sync`
(Codex Desktop rewrote `config.toml` in #14) is a later ADR.

**Composition (in #18).** Several edits of one file become one ordered chain of pure transforms from
one `expect_sha256`: one backup, one journal entry, one atomic write. Different `expect_sha256`
values mean stale. A ref in both claims and releases is a `PlanError`. Modes must agree, and the
result is sensitive if any part is. Each transform must parse and must leave everything outside its
own items unchanged. Every constituent edit's postcondition is verified against the final composed
bytes; a valid final parse alone is not enough. Conflicting constituent effects block the composed
write, and a transform that fails turns its items into `Conflict`s. The opt-in contract and the
remaining overlap refusals are in [0041](0041-composing-file-edits.md).

**Split of #16.** All three parts land before #17 writes anything, in this order for 16b and 16c.
No release is needed between 16b and 16c, but each part must be correct on its own.

| Part | Scope |
|---|---|
| 16a, shared links | consumer inventory, physical identity, copy and marker checks, refusal instead of unlink, restorability. It writes no new journal or ledger fields. The legacy no-op `Link` carrier of 0012 stays until 16c, used only when a fresh check under the lock proves that the existing entry satisfies every remaining consumer and execution will be a no-op; otherwise a `Conflict` and nothing written. Independent of #15 |
| 16b, transaction safety | format 2 first (reader for 1 and 2, upgrade rule, legacy stub, plain-words error), then preflight without baseline checks, order, path identity and refusals, CLI steps, storage identity, `effect`, `inverse_started`, injected callbacks; ownership still through `owned_delta` |
| 16c, ledger | table deltas, reversal chosen by recorded fields, ledger-only operations and their recovery, the ledger-only link transfer, `delete_authority`, `disown`, baseline checks, baseline and backfill, `--state-dir` |

## Limits

- Hard links are not detected. Atomic replacement acts on the named entry and may split a hard-link
  relationship. Exact-byte restore is per recorded entry; a hard-link relationship is not restored.
- If no approved run observed an item's absence, or the run's scope did not cover the item, `sync`
  cannot know it was gone. The removal is previewed and undoable.
- An owned item that already differs at upgrade has no baseline and stays a `Conflict` until
  reconciled.
- The dangling-link fix that #16 once listed is done by #27
  ([0035](0035-junctions-and-safe-restore.md)).
