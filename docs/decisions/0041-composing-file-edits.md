# 0041: Composing edits of one tool file

Status: Accepted

Extends [0009](0009-adapter-interface-v1.md) and implements the composition rule of
[0027](0027-engine-v1-1.md). The first editor to opt in is the Codex MCP editor. The consumer
planned in [0028](0028-source-schema-disable-and-shared-skills.md) is separate work.

## Context

Two editors can start from the same file. Applying both independently would invalidate the second
editor's expected hash. Checking only that the final file parses would allow one editor to undo
another's change or silently alter a field that only the tool understands.

## Decision

- Build provisional plans per kind. Choose baseline backfills on the original operations, after
  ownership checks, secret guards and link merging. Finalize the complete batch before confirmation.
- Group at least two file edits in encounter order within one planning scope. Both the named entry
  and the effective file must match. All claims, releases and affected pairs belong to one tool.
  Each edit must change a named item and provide its own proof. Whole-file instructions, snapshots,
  copies and writes to the shared source are excluded. Distinct names for one final symlink target
  still conflict. Hard links retain the named-entry semantics of 0027.
- Check the raw operations for path and item dependencies. Only the collision inside an eligible
  group is allowed. No other operation may depend on one of its exact item references, even if the
  group fails. This includes command subjects, link consumers and baseline records. Separate
  adoption and disowning of those items are refused. A release still needs ownership or one valid
  deletion grant.
- A different expected digest, including absence versus any existing file, means stale. Read and
  verify the original once in preparation. An empty file supplies empty bytes. Absence supplies
  `None`. Modes must match exactly, including an unspecified mode. Any sensitive part makes the
  edit sensitive. Preserve an existing mode. For creation use the explicit mode if given, else
  `0600` for sensitive data, else the umask default ([0006](0006-atomic-writes.md)). On POSIX a
  combined creation with an explicit mode must allow owner read for verification and undo.
- Each transform parses its input and result, checks its own changes and preserves the rest
  relative to that input. Every `postcondition` checks the same final bytes for its complete native
  values, including types and actual absence of removed items. Both callbacks are deterministic
  and use only supplied bytes and fixed planning inputs. Format knowledge stays in adapters.
- Keep the first position and the ordered union of claims, releases and affected pairs. Repeated
  claims require all proofs to pass. Duplicate releases or a claim and release of the same item
  are errors. A failed transform or proof holds the whole file and reports each exact item once,
  without callback text. A confirmed sync can still apply independent work. Direct apply of a raw
  failing batch and a blocked resolve selection apply nothing.
- Freeze the approved bytes in memory, bound to the original digest or absence. Check all original
  routes and the pinned physical path under lock and before the effect. Use that physical spelling
  for capture, directory creation, replacement, readback and the journal's existing `real_path`.
  Undo remains bound to the file that changed even if a displayed parent link is redirected.
  There is one capture and one journal entry. Apply never repeats the constituent callbacks.
  When the approved bytes already match, record `effect: "none"` before readback and skip
  replacement. Verification still gates ownership and baseline changes. Undo reverses those
  records and leaves the file alone, including any subsequent edits.
- Save the planned entry with an empty `created_dirs` list. Create missing ancestors from the
  top down. After each successful exclusive `mkdir`, save that directory in the same entry,
  deepest first for cleanup. A directory already created by another writer stays theirs.
  A crash between `mkdir` and the journal save can leave an empty directory behind. Recovery
  only removes empty directories whose creation the journal confirms.
- Set the optional `pinned_path: true` on a combined edit's journal entry. Its `real_path` is
  the absolute physical file. Before undo, rollback or recovery, check each component of that
  path and of the recorded directories without following links. A missing suffix is allowed.
  A symlink or junction in a physical route blocks even forced recovery until the route is
  repaired. A refused write needs only its recorded directories checked and cleaned up.
  Pinned restores replace regular files in one rename and never move a link or a tree aside.
  Entries without the flag retain the existing restore behavior and journal version.

The small race in 0006 remains between a final check and a filesystem operation, including a
restore or directory removal. The journal pins a path. It cannot distinguish two ordinary
directories that occupied the same name at different times.
