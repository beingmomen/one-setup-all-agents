# 0029 — Project-scope host surfaces

Status: Proposed

#22 records the tested project-scope behavior in the
[verification report](../verification/project-scope.md).

## Verified constraints

- Codex project instruction and MCP discovery depend on the repository trust state on the
  tested release. The trust entry is evidence to read. Existing trust configuration remains
  under Codex control.
- Claude Code can map a checkout and its linked worktree to the same local MCP slot. Project
  state identity and the location of the tool's native configuration are separate checks.
- OpenCode can rewrite project configuration during discovery. A team-scope reader needs a
  read path with zero checkout writes.

## Open verification

The current results cover Linux CLI runs, Windows Codex instruction and MCP discovery, Windows
Claude Code MCP storage, and Windows OpenCode MCP discovery. The Antigravity workspace checks
in the report are still open. Each unverified surface remains disabled until its prerequisite
is verified.
