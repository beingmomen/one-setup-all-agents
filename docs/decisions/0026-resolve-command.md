# 0026: The `resolve` command

Status: Accepted, with one case added to the unowned skill `delete-local` by
[0038](0038-plain-manifest-entry-is-a-link.md), and with propagation refined by
[0039](0039-resolve-propagation-scope.md)

This adds a fifth public command to [0018](0018-commands-sync-status-undo.md). It acts on the
records of [0024](0024-drift-model-and-status.md) and writes through the engine of
[0027](0027-engine-v1-1.md). It is implemented by #17; the disable actions come with #18 and `defer`
with #19. Implemented: the command, all actions for MCP servers, instructions and skills, and
propagation.

## Context

`sync` applies the shared source to every tool. It cannot import a local item into the source,
promote a local edit, remove a shared item, or delete an unowned local item. Users need to choose
per item, see the exact effect on every tool and file, and undo the result.

## Decision

**Command line.** `all-agents resolve --tool ID [--item ID|NAME ...] [--preview [--json]]`.

- `--tool` names one target tool. `--item` takes a record id or an exact name. Selectors are
  re-resolved against current observations; an ambiguous match (a name that also matches another
  item's id, duplicate ids) is refused.
- The action per item, the source variant when tools diverge, and propagation are chosen in the
  TTY. Propagation is off by default and is not offered for skill import in the first release.
- There is no `--action`, `--from`, `--propagate`, `--decisions`, `--yes` or hook flag. They can be
  added later without breaking anything.
- Approval is TTY only: one final `[y/N]` after the exact preview. EOF, a declined confirmation and
  Ctrl+C before apply change nothing.

**Non-TTY and preview.** A non-TTY run, and any run with `--preview`, is a read-only inspection.
In human output it shows the findings and, when useful, a command to run in a terminal, using the
validated tool and record ids (never names) and without `--preview` or `--json`. `--json` requires
`--preview` and emits one JSON document on stdout, `{schema: 1, state, changes, blockers,
operation_id?}`, with no separate handoff text. A preview with no action chosen yet has
`state: "selection_required"`: it lists the eligible actions and blockers and promises no writes.
`changes` lists exact masked planned effects (tool or source, kind, item id, action, paths) only
when a plan exists. The other states are `ready`, `noop`, `blocked`, `needs_inspection` and
`error`.

**Exit codes.**

| Code | Meaning |
|---|---|
| `0` | applied, no-op, cancelled, or a preview or handoff |
| `1` | source or state read error, or an apply failure that left nothing pending |
| `2` | usage error, including an unknown tool or item |
| `3` | blocked: an explicitly selected item has no eligible action (in either output form), or the confirmed batch is blocked |
| `4` | stale: the confirmed plan no longer matches under the lock (0027) and no effect is pending |
| `5` | an unfinished operation; prints the targeted `all-agents undo --recover <op_id>` |

After argument validation, a known unfinished operation takes precedence over source or planning
failures. An apply failure that leaves an operation pending, a late stale check included, exits 5.
A changed preview is never applied without a new confirmation. `status` and `sync` keep their own
codes.

**Planning.** `resolve` replans the selected items with a reduced desired state plus owned overrides
and `delete_authority` (0027). It never filters a finished list of ops, so every unselected item is
preserved. A blocked action cannot be chosen. A batch is applied whole or not at all: an unresolved
blocker in the final selection prevents confirmation, and the user changes the selection or skips
the item, then reviews a new preview. Every action that ends with both sides equal records the
baseline (0027).

Propagation is off by default: immediate tool writes are limited to the selected eligible tool,
plus unavoidable shared physical effects named in the preview. With propagation, the batch expands
to the eligible confirmed consumers.

One such effect is a shared instructions file. When the file of the selected tool is a link, is in
a linked folder, or is also the file of another tool, the findings, the preview and `--json`
(`linked_file: {changes, also_read_by}` in a choice) say which file changes and which tools read it.

Two files can never be settled, so every action for them is refused: one that leads into the shared
config folder, and one that another active tool also reads while the two tools need other
instructions (their appendices differ).

`status` and `resolve` recommend `resolve` for instructions only when one of its actions works
there, and `inspect` otherwise.

**Action matrix.** `L` is the selected tool's item, `S` the effective shared item. `skip` (no
effect) is available everywhere. `unreadable` items allow only inspection and `skip`.

| Kind and state | Actions | Effect |
|---|---|---|
| MCP `local_only`, owned, `S` no longer requests it | `apply-shared`, `import` | `apply-shared` removes the verified local member and releases ownership and baseline. `import` adds the safe local definition to the source. |
| MCP `local_only`, unowned | `delete-local`, `import` | `delete-local` removes exactly that member under `delete_authority`; no source write, no claim, and undo returns it unowned. `import` adds it to the source and adopts it only after a verified equal readback. |
| MCP `shared_only` | `install`, `remove-shared` | `install` writes and claims the member; it also restores an owned item that is missing locally. `remove-shared` removes the source entry. |
| MCP `different` | `apply-shared`, `promote`, `remove-shared` | `apply-shared` writes `S` to the tool; an unowned member is replaced only after the preview named it. `promote` updates only the fields the origin adapter stores and keeps source-only fields. |
| Instructions | `import` (`local_only`), `apply-shared` (`shared_only`, `different`), `promote` (`different`) | No deletion and no `remove-shared`. |
| Skills `local_only` | `import`, `delete-local` | `import` writes a validated regular-file tree to the source and leaves the local entry as it is; a plain folder there stays a `Conflict`, which the preview says. `delete-local` is an owned withdrawal, or an unowned link or marked copy that can provably be restored. |
| Skills `shared_only` | `install` | Through the adapter's link or manifest planning. |
| Skills `different`, owned | `apply-shared` | Only through the existing safe relink, refresh of an unedited marked copy, or manifest update. |

- `remove-shared` needs a readable inventory of every enabled and installed tool: a reader problem,
  an `UNKNOWN` raw state, ambiguous membership or a shared-skill breakage in any of them blocks it.
  Disabled and undetected tools are inspected on a best-effort basis and shown with their limits.
  Owned local members are withdrawn only in the approved write scope (see Propagation above); for
  any other consumer the preview shows the later withdrawal as conditional on a future safe plan.
  An incomplete inventory or an unsafe intended withdrawal refuses the action. Foreign local members
  are kept. The inventory covers every required consumer but grants no write authority over
  another tool's ledger refs: an owned ref proven absent locally is released with `disown` (0027)
  only within the confirmed write scope, and the preview shows that ownership change.
- Blockers, not actions: a plain-folder delete or replace, a non-restorable link delete, an edited
  marked copy, promoting a local skill tree over the shared one, and `remove-shared` for
  instructions and skills.
- `promote` refuses a transport change when a preserved field would become invalid or the evidence
  for removing it is missing. When tools diverge, the user picks the source variant in the TTY.
- Instructions: an appendix is stripped only on an exact match of the rendered suffix with a
  round-trip check, otherwise the action is blocked. Every enabled tool is replanned for its size
  limit (Antigravity 24,000 bytes) before apply.

**Not in the first release.** No `forget` action: a stale ownership entry is handled by the baseline
rule of 0027, and `disown` is used only inside `remove-shared`. No `disable` or `enable` until #18
([0028](0028-source-schema-disable-and-shared-skills.md)). No `defer` until #19
([0025](0025-session-notice-and-host-surfaces.md)). No hook actions.

**Source edits.** All approved changes to one physical source file form one engine `EditFile`; for
`mcp.jsonc` that is one transform for all chosen members, edited field by field (`jsonc_edit`),
keeping comments and unrelated members, never re-rendered whole. Every source destination's
effective path must stay inside the approved source root: ambiguous or changed aliases, skill
destinations that escape the root, and existing unselected targets are refused, and path identities
are checked again under the lock. The final source is validated in memory before it is written. An
edit refuses a touched object that has duplicate keys (the general JSONC reader keeps the last one),
and checks that every unselected member is unchanged.

**Secret guards.** These block the selected action:

- `server_secret_problems`, an import note that prevents a faithful conversion, Claude's
  `_unsafe_field`, and the engine's argv secret check;
- credential-shaped names or content in imported or promoted instructions and skills, scanned before
  formatting;
- in skill imports: `.env` and credential-looking files, non-regular entries, members that escape
  the tree or are links or reparse points, and unreadable or oversize trees.

In instructions, which are prose, only a value that looks like a real secret blocks: a known token
shape, a private key, a password in a web address, or a value behind a secret name with a part of 16
characters or more, between the marks of a path or a name, that is random by itself. Every other
line that is shown with something hidden is listed as a warning before the approval. A number of up
to 6 digits and one lowercase word of up to 8 letters are shown, except behind the name of a
password: it holds `password`, `passwd`, `passphrase`, `passcode` or `pwd`, has `pass`, `pin` or
`secret` as a part, or ends in `pass` or `secret` (`bypass` and `compass` are not passwords). The
scan and the mask also read a line without its backticks and `*`, and a table cell that is a secret
name followed by a cell of one word as `name: value`.

Unrelated literal values elsewhere in a tool file only give a warning: whole-file backups stay
private under [0005](0005-journal-backup-ledger.md) and
[0036](0036-windows-state-directory-acl.md). Structured values are masked before diffing, and all
previews, diffs, errors and JSON go through the output mask.

## Limits

- The secret scan is conservative and heuristic.
- A plain skill folder is inventory only; matching tree bytes do not allow replacing it with a link.
- Undo restores file-backed effects to exact bytes (0005); CLI effects are restored through the
  tool's verified inverse (0011, 0027). Item-level undo is a later decision (0027).
