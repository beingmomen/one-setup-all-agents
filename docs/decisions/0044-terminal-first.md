# 0044: Release Terminal session notices first

Status: Accepted. Amends [0025](0025-session-notice-and-host-surfaces.md) after #18.

## Decision

The maintainer approved Terminal-first. #19 (M5A) covers Claude Code, Codex,
OpenCode and Antigravity in interactive root Terminal sessions, including hook
ownership, removal, undo and persistent defer. Desktop delivery moves to
[#47](https://github.com/beingmomen/one-setup-all-agents/issues/47) (M5B).
It no longer gates #19 or #20. Keep the per-channel checks of 0025 and the
Windows and Linux test policy of 0043. Do not use UserPromptSubmit.

## Reason

[Host verification](../verification/host-surfaces.md#claude-desktop-startup-notice-failed)
found that Claude Desktop ran SessionStart but hid startup and resume messages.
The first-prompt workaround could repeat. Track
[the upstream report](https://github.com/anthropics/claude-code/issues/119821)
and retest the current Desktop build before enabling its channel.

## Consequences

Use SessionStart for Claude Code, Codex and Antigravity and a TUI toast for
OpenCode. Timing depends on the host. Codex and Antigravity may only show
a notice after the first prompt. Keep the notice out of model context.

Shared configuration still requires Desktop safety tests. A launcher must prove
the session is interactive, in a terminal and at the root before checking drift.
An inherited entry point alone is insufficient. Silence is required on doubt,
including nested shells and non-interactive runs. Measure cold and warm starts
and verify no timeout error or surviving process, including in Desktop. Leave
installation disabled until verified. Desktop users can run
`all-agents status --details` in a terminal.
