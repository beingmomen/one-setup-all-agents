# 0037: `status` lists stored items that the readers skip

Status: Accepted

This adds one optional read method to the adapter interface of
[0009](0009-adapter-interface-v1.md) and updates the raw observation of
[0024](0024-drift-model-and-status.md). It is implemented by #15.

`raw_member` can return an item that the neutral reader skips, but `status` asked for it only when
the shared config, the ledger or the plan already named it. An MCP entry with only
`enabled = false`, or a skill link whose target is gone, was therefore missing from `changes`.

## Decision

- `ToolAdapter.raw_keys(env, scope, kind)` returns the keys of all stored items of one kind as a
  `frozenset`, or `UNKNOWN` when they cannot be inspected. It is read-only.
- It holds every key that `read_*` returns, and `raw_member` never returns `None` for a key in it.
  The adapter contract test checks both and requires every built-in adapter to override the method.
- The default is `UNKNOWN`: `status` then knows only the items that the readers, the shared config,
  the ledger or the plan name.
- `status` classifies the extra keys like any other item. An unowned one is `local_only` and does
  not change the exit code. `--details` never shows its stored bytes.
- Skills: beyond what the reader returns, the keys hold only links whose target is missing and, for
  a tool with a skills manifest, entries whose folder is missing. Files and the folder names that a
  tool reserves are not skills.
- `read_*`, `init` and `sync` do not change.

Numbers 0029 to 0034 stay reserved for the project scope decisions (#10).
