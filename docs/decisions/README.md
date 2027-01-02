# Decision records

Short ADRs. Each one gives the decision, the reason and the open points. Status is `Accepted` (decided by the maintainer or directly implied by the design) or `Proposed` (a reasonable default that still needs the maintainer's confirmation). To change a decision, add a new ADR that supersedes the old one.

| # | Title | Status |
|---|---|---|
| [0001](0001-names-and-distribution.md) | Names and distribution | Accepted |
| [0002](0002-config-and-state-locations.md) | Config and state locations per OS | Accepted |
| [0003](0003-source-layout-on-disk.md) | Source layout on disk | Accepted |
| [0004](0004-minimum-python-and-dependencies.md) | Minimum Python and zero runtime dependencies | Accepted |
| [0005](0005-journal-backup-ledger.md) | One journal, backup and ledger format; the `undo` guarantee | Accepted |
| [0006](0006-atomic-writes.md) | Atomic writes, permissions and symlinks | Accepted |
| [0007](0007-skills-distribution.md) | Skills distribution per OS | Accepted (several behaviors unverified) |
| [0008](0008-adapter-engine-boundary.md) | Adapter and engine boundary | Accepted |
| [0009](0009-adapter-interface-v1.md) | Adapter interface v1 | Accepted |
| [0010](0010-engine-v1.md) | Engine v1 | Accepted |
| [0011](0011-claude-code-adapter.md) | Claude Code adapter | Accepted |
| [0012](0012-codex-adapter-and-shared-links.md) | Codex adapter and shared skill links | Accepted |
| [0013](0013-antigravity-adapter.md) | Antigravity adapter | Accepted |
| [0014](0014-tool-detection.md) | Tool detection and version probes | Accepted |
| [0015](0015-source-layout-v1.md) | Source layout v1 | Proposed |
| [0016](0016-unknown-formats-are-refused.md) | Unknown formats are refused | Proposed |
| [0017](0017-init-import-adoption-snapshot.md) | Init, import, adoption, and safety snapshots | Proposed |
| [0018](0018-commands-sync-status-undo.md) | Commands v1 (sync, status, undo) | Proposed |
| [0019](0019-verification-results-v0.1.md) | Verification results v0.1 | Proposed |
| [0020](0020-release-and-publishing.md) | Release and publishing | Proposed |
| [0021](0021-mcp-source-and-adapter-alignment.md) | MCP source and adapter alignment | Proposed |
| [0022](0022-interrupted-cli-recovery.md) | Report unfinished operations and require inspection of unverified CLI steps | Accepted |
| [0023](0023-structured-secret-masking.md) | Derive secret detection and masking from the same analysis | Accepted |
| [0024](0024-drift-model-and-status.md) | Drift model and status v1-additive | Accepted |
| [0025](0025-session-notice-and-host-surfaces.md) | Session-start drift notice and host surfaces | Accepted |
| [0026](0026-resolve-command.md) | The `resolve` command | Accepted |
| [0027](0027-engine-v1-1.md) | Engine v1.1 | Accepted |
| [0028](0028-source-schema-disable-and-shared-skills.md) | Source schema for per-tool disable, the hook switch, and shared skill folders | Accepted |
| [0035](0035-junctions-and-safe-restore.md) | Junctions without a target, and a restore that never loses the current entry | Accepted |
| [0036](0036-windows-state-directory-acl.md) | Private permissions for the state directory on Windows | Accepted |
| [0037](0037-stored-item-keys.md) | `status` lists stored items that the readers skip | Accepted |
| [0038](0038-plain-manifest-entry-is-a-link.md) | A plain manifest entry counts as a skill link | Accepted |
| [0039](0039-resolve-propagation-scope.md) | Which other tools `resolve` can write | Accepted |
| [0040](0040-entries-that-lead-through-another-entry.md) | Entries that lead through another entry | Accepted |
| [0041](0041-composing-file-edits.md) | Composing edits of one tool file | Accepted |
| [0042](0042-resolve-mcp-policy.md) | MCP policy in resolve | Accepted |
| [0043](0043-ci-platforms.md) | Test on Windows and Linux only | Accepted |
| [0044](0044-terminal-first.md) | Release Terminal session notices first | Accepted |
