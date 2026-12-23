# 0025: Session-start drift notice and host surfaces

Status: Accepted

This adds a hidden command to the commands of [0018](0018-commands-sync-status-undo.md) and a first
hook kind to the adapter interface of [0009](0009-adapter-interface-v1.md). It uses the records of
[0024](0024-drift-model-and-status.md), the ledger deltas of [0027](0027-engine-v1-1.md) and the
`drift_warning` key of [0028](0028-source-schema-disable-and-shared-skills.md). It is implemented by
#19. Nothing here is implemented yet, and #19 stays held for all four tools until the maintainer
decides, after #18 and before any #19 code.

## Context

The host checks of #14 ([host surfaces](../verification/host-surfaces.md)) show that each surface
starts hooks at a different moment, handles a timeout differently, and that Claude Desktop runs the
`SessionStart` hook but does not show its message. This ADR fixes the contract that does not depend
on that open choice. The host-dependent parts are listed under Open.

## Decision

**The hidden command.** `_session-start --host ID` is routed like the other hidden commands. It
receives the global `--config-dir` and `--state-dir` (0027) and allowlisted routing overrides.

- It always exits 0 and writes nothing to standard error.
- It writes nothing: no state, lock, journal, ledger, cache, bytecode or deduplication record. It
  never takes the engine lock. A zero-write snapshot test covers home, config and state directories.
- It reads only the host tool: no detection of all tools, no full plan, no version probes. Skills
  use bounded observation; an inconclusive result is silent.
- It arms a silent watchdog (`os._exit(0)`) before adapter imports. The budget is 1000 ms by
  default (`ALL_AGENTS_HOOK_TIMEOUT_MS`), measured from that point. The watchdog starts after Python
  launches, so it does not enforce the host-side budget.
- It is safe to run twice. It makes no once-per-session promise: Claude Desktop ran the startup
  hook twice in some sessions, sometimes with different session ids, and a zero-write child cannot
  keep a deduplication record.

**When it speaks.** In an interactive root session on a verified, opted-in host, it prints at most
one line, for the first condition that applies:

1. an unfinished operation attributed to this host tool;
2. confirmed, non-deferred drift for this host tool: a record in state `local_only`, `shared_only`
   or `different`, genuine unowned `local_only` items included;
3. a source that is known to be invalid, as fixed text, only when the current `config.toml` on
   its own proves the opt-in and the host proves eligibility; if the opt-in cannot be verified, it
   stays silent.

Unowned `local_only` items are described as settings "only in this tool", with read-only details
guidance, never as something `sync` repairs. They do not change the `status` exit rule or
`status --quiet` of 0024.

It stays silent for:

- an operation with unknown scope;
- a blocker alone (an issue-only or kind-wide row), `unreadable` records, an `Unsupported` gap
  alone, and an ineffective skill exclusion;
- unowned items the source excludes for this tool (they have no record);
- opt-out (`ALL_AGENTS_NO_DRIFT_WARNING` or the source flag);
- non-interactive and subagent sessions, and host forks (Codex `SessionStart` with source `fork`,
  Antigravity when `rootConversationId` and `conversationId` differ);
- uninitialised config, journal or state errors, reader problems, `UNKNOWN`, adapter exceptions,
  and timeout.

**The text.** ASCII, one line, no item names, paths, raw values or raw error text. It may show a
count, the host label, an operation id and a safe terminal command. It must read correctly under
Antigravity Desktop's "Error" label. When recovery needs a non-default state directory, the notice
does not print the path: it shows a placeholder or points to `all-agents status`. The adapter
formats the line for its host.

**Defer.** A deferral silences one item in the notice until its local or shared observation
changes. It is a fingerprint of the observed pair and its comparison `basis`, with explicit absence;
an unknown observation never matches. It does not change `status` output or exit codes. The `defer`
action belongs to `resolve` in #19, and storage uses the generic ledger-table deltas of 0027, so a
deferral is journaled and undoable. No deferral exists before #19.

**Installing the hook.** `[tools.<id>].drift_warning` is the only switch (schema in 0028). `sync`
reconciles the hook from it as the owned `Kind.HOOKS` item
`ItemRef(tool, hooks, "all-agents-session-start")`, with preview, confirmation, journal and `undo`.

- With a verified opt-in and no existing definition, `sync` installs and claims the hook.
- `sync` retires only a matching owned definition. A foreign, independently changed or ambiguous
  definition stays in place and is reported as a conflict. Other hooks and host trust records are
  kept.
- A true flag for an unverified host pair gives a visible diagnostic and installs nothing. `init`
  offers the flag only for verified pairs.
- There is one hook key, no setup or remove command, and no details hook in the first release.

- The interpreter is a durable absolute path that imports the installed package with `-I -B`, or
  the verified fallback `-B -E -P`. Interpreters in temporary or cache locations (for example an
  ephemeral `uvx` environment) are refused.
- The hook argv bakes the absolute config and state directories and allowlisted routing overrides,
  never credentials. A test proves safe startup from a folder with a planted module.
- The definition stays stable where possible, because a changed Codex hook needs a new trust review.
  The install preview names the host steps the user must still take (Codex hook trust, OpenCode
  Desktop plugin enable, Claude Desktop workspace trust).

**Host cap and timing.** Each surface uses its verified deadline: the host's hook timeout, or the
plugin's own timer where the host has none (OpenCode). The installed deadline defaults to 2 s. The
effective child watchdog is always shorter than the installed deadline, also when a supported
budget override is present. Another deadline needs recorded cold and warm launch-to-exit
measurements for that surface. A cap of 10 s or more is never used. The 300 ms warm p95 and 1 s cold
p95 are targets, not gates.

**Gate per surface.** Before a surface ships, measured cold and warm starts show no host error row
and leave no child running after the cap. Before each host channel ships, it is shown that the
output reaches the user, is absent in subagents, and is absent when a failed or timed-out process is
silent. A silent miss on a cold start is recorded as a limit. A known failure of the gate needs the
maintainer's explicit acceptance before that surface ships.

## Open

- **Claude Desktop channel.** `SessionStart` runs but its message is hidden. `UserPromptSubmit` is an
  unproven candidate, neither accepted nor rejected. At the #19 decision point: first check whether
  the current Claude Desktop shows the `SessionStart` message; if not, run the live spike listed in
  #19; the maintainer then accepts a channel or formally defers M5.
- **Host caps per surface.** The cap and the timeout unit are host-specific. A cold p95 of about
  20.1 s was measured in a test VM, against the 1 s target; the warm p95 was 184 ms in the VM and
  349 ms on the first host. How much of a cold start happens before Python starts is not verified.
- **Release rule.** #14 requires Terminal and Desktop for all four tools. Shipping on Terminal first
  needs a maintainer decision and a guard for settings that Claude Desktop shares with the CLI.
- **Not verified:** OpenCode Desktop 2.6.7 subagent silence, empty output, timeout, baked arguments
  and shell inheritance; the cause of a lost first notice in Codex Desktop; hooks with Smart App
  Control On outside Claude.
- **Hold.** #19 stays held for all four tools until the decision above. This ADR does not change
  that hold. Formal deferral and closure of #20 require reproducible host-limitation evidence in
  the host-surface report, explicit maintainer approval, and a standalone follow-up for #19 linking
  this ADR.

## Limits

- The notice is a hint, not a guarantee: a cold start can miss it silently, and a host can drop it.
- Accepted covers the stable scope above; the Open section stays open.
