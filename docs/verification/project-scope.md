# Project-scope verification

Evidence for #22 and ADR [0029](../decisions/0029-project-scope-host-surfaces.md).

## Linux CLI run

Each CLI ran in a disposable home and throwaway Git repository. The probe records the binary
version, invocation directory, configuration view, and changes to the fixture home and checkout.
The instruction probes for Claude Code and OpenCode send only fixture prompts and accept only a
dummy model response from a loopback server. All tool configuration and Git credentials from the
real environment are excluded from the child process environment.

| Tool and release | Instructions | MCP discovery and precedence | Observed writes |
| --- | --- | --- | --- |
| Codex 0.172.0-alpha.2 | A trusted repository includes global and root `AGENTS.md` from the root and a child directory. A child can append its own file. A nonempty root `AGENTS.override.md` replaces the root file and keeps the global and child files. A small `project_doc_max_bytes` retained the start of the fixture and truncated its ending. An explicitly untrusted repository showed only global instructions. | A trusted checkout loaded root `.codex/config.toml` and preferred the project entry on a name collision. An explicitly untrusted checkout selected the global entry. Both results held from a child directory. The fixture trust entry was `[projects."<absolute checkout path>"]` with `trust_level = "trusted"` or `"untrusted"`. | Discovery kept the checkout and the trust configuration byte-identical. A fresh disposable home gained installation state and bundled skills. |
| Claude Code 2.1.358 | Prompt capture included the global `CLAUDE.md` and root `CLAUDE.md`. Root `CLAUDE.local.md` added its marker when present. | A local MCP entry won over a same-named user entry. A command at the root, in a child, or in a linked Git worktree used the primary checkout's `projects[<key>]` slot. A command through a directory symlink used that same slot. Adding a distinct name from the linked worktree wrote the primary checkout slot too. | The two checkouts stayed byte-identical. Claude created `hasTrustDialogAccepted = false` for the primary checkout and preserved the unrelated project's existing true value and data. It wrote its native config, a backup, and diagnostic logs under the disposable home. |
| OpenCode 1.19.6 | Prompt capture included global instructions and root `AGENTS.md`. The root `CLAUDE.md` marker was absent until the probe removed root `AGENTS.md`. | Root `opencode.json` and `opencode.jsonc` both resolved from the root and a child. Both `mcp.<name>` and `mcp.servers.<name>` resolved in the probe. Project definitions won name collisions and global-only entries remained. The `opencode.jsonc` entry won when both project files declared the same name. | `debug config` added `$schema` to each tested project configuration on first discovery. It kept the original native MCP layout in each file. |

On Claude Code, removing the local entry from the child directory exposed the user entry.
Replaying the inverse add from the child restored the local override. An edit using remove and add
was visible from both the root and the child. This replay exercises the native commands. The
`all-agents` project scope is still under development.

The Claude linked-worktree result is important for the adapter contract. Distinct Git worktrees
can share a native MCP slot even when the project engine gives each worktree its own state.
Project-local MCP must account for collisions at that native slot before it writes there.

The OpenCode result means a native discovery command can itself write a team checkout. The
product must account for that side effect when selecting a read path.

## Reproduce these checks

Pass explicit paths to installed CLI binaries when testing pinned releases. The probes create and
clean up their own fixtures. The optional `--scratch-dir` points at a directory for temporary
files.

```sh
python docs/verification/project_scope_probe.py --codex codex --claude claude --opencode opencode
python docs/verification/project_scope_instruction_probe.py --claude claude --opencode opencode
```

## Checks still open

- **Windows Claude Code:** the Project scope probe workflow captures native key spelling and
  checks alternate drive-letter case, junctions, linked worktrees and trust state in temporary
  repositories. Record its observed results here once the run completes.
- **Antigravity:** probe instructions in `.agents/rules/`, `.agent/rules/`, and `AGENTS.md`.
  Record activation and size limits and check App, CLI and IDE discovery. Verify whether a
  workspace MCP store exists before making a claim about native project MCP.
- **Remaining host combinations:** verify any platform or release whose behavior will be enabled
  by default. Results above apply to the tested Linux CLI releases.
- **Product integration:** run add, read, edit, remove, an empty repeat plan and undo through the
  project CLI after it exists. The M0 probes characterize native storage and replay behavior.
