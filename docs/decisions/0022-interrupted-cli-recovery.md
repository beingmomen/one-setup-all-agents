# 0022: Report unfinished operations and require inspection of unverified CLI steps

Status: Accepted

Updated on CLI step fingerprints, `effect: "none"` and `inverse_started` before every inverse by [0027](0027-engine-v1-1.md).

This updates the CLI recovery behavior in [0010](0010-engine-v1.md), the Claude Code
replacement behavior in [0011](0011-claude-code-adapter.md), and the command behavior in
[0018](0018-commands-sync-status-undo.md).

A tool CLI can change its configuration before exiting with an error or losing its parent.
The engine only verifies a CLI step by its observed zero exit code. A nonzero exit, a runner
exception, or a journal entry left planned leaves the step's effect unknown. Automatically
running the inverse can remove an independent entry or restore stale state.

- An unverified CLI step leaves its operation pending. Ordinary recovery reports the operation
  and step. Ensure the child has stopped, inspect the tool state, and restore the state from
  immediately before that step. Run `all-agents undo --recover OP_ID --force` to acknowledge
  the manual recovery.
- The acknowledgement marks the step handled in the journal without running its inverse.
  Recovery then reverses earlier verified steps in reverse order. In a Claude replacement, if
  adding the replacement is unverified, reconcile the add first. Recovery re-adds the old entry
  as the inverse of the verified removal.
- During this recovery, `--force` acknowledges the unverified steps and existing drift checks
  still apply. The journal records that an inverse has started before running it. If the
  inverse fails, or the process stops before committing the reverted entry, recovery stops
  with that inverse pending inspection. Reconcile the tool to its state immediately before
  the original forward step. A separate `undo --recover OP_ID --force` acknowledges the
  inverse without rerunning it. The journal distinguishes forward and inverse acknowledgements.
  For other operations, ordinary `--force` safety copies and failing-inverse warnings are
  unchanged.
- If an unfinished operation was recovered, that invocation of `undo` ends after recovery;
  the preceding completed apply remains on the undo stack.
- `undo --recover OP_ID` checks that the selected operation is unfinished while holding the
  engine lock and recovers only that operation. If it has finished or is missing, the command
  exits with an error without undoing completed work or recovering a different operation.
  Recovery hints name the unfinished operation, including the outer ID of an interrupted
  undo. `--recover` may be used with `--force` and is mutually exclusive with `--list`.
- `sync` checks the journals before source validation, planning, or reporting a no-op. The
  engine repeats the check while holding the write lock.
- `status` reports unfinished operations even when the tool configuration matches the source.
  The read-only scan uses the journal directory, independent of the ledger index. Human output
  lists operation IDs and known tool/kind pairs, with global/unknown scope when provenance is
  missing. Schema 1 JSON adds `unfinished_operations`, whose entries contain `id`, `state`
  (`needs_inspection`), `affected` (tool/kind pairs), and `unknown_scope` (boolean). For
  affected tools and kinds, `previous_state` preserves the state superseded by
  `needs_inspection`. Non-quiet status returns 2 for unfinished operations. Quiet status
  emits one warning and returns 0. Existing source or state errors still return 1.
- Affected pairs come from claims, releases, or an optional journal `affected` field. Claude
  Code's replace-removal records its affected tool/kind without changing ownership. An
  interrupted undo uses the pending entries in its target's journal. Old entries without
  provenance have unknown scope. The summary omits item keys, command arguments, and errors.

Journal format 1 remains readable. Previously closed failures with no pending revert stay
closed because they do not record a recoverable pending step. The runner still returns an
integer, so a reported exit 127 is not evidence that no process ran.
