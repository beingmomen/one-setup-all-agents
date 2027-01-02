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

For Codex and OpenCode on Linux, a fixture edit changed the command returned for the project
server from a child directory. Removing the project server revealed the same-named global server
and kept a separate project-only member. Restoring the project file's bytes from a different
checkout brought back the original override. A discovery repeat kept the project file
byte-identical after its first read. In the OpenCode JSONC fixture, the comment survived the
first read that added `$schema`.

The Claude linked-worktree result is important for the adapter contract. Distinct Git worktrees
can share a native MCP slot even when the project engine gives each worktree its own state.
Project-local MCP must account for collisions at that native slot before it writes there.

The OpenCode result means a native discovery command can itself write a team checkout. The
product must account for that side effect when selecting a read path.

## Windows CLI runs

The [Windows runner](https://github.com/beingmomen/one-setup-all-agents/actions/runs/53297646483/job/165056083262)
repeated the storage probe with Claude Code 2.1.358. A directory junction and a linked Git
worktree both used the primary checkout slot. The native key used forward slashes and an
uppercase drive letter. Invoking the CLI with the alternate drive-letter case found the same
local entry. Neither checkout changed across mutation and replay. The unrelated project's trust
value and data remained intact. As on Linux, the CLI materialized a false trust flag for the
primary checkout.

The [Codex runner](https://github.com/beingmomen/one-setup-all-agents/actions/runs/53299841719/job/165062977375)
repeated the Linux trust and instruction probe with Codex 0.172.0-alpha.2. The trusted and
untrusted results matched Linux at the root and in a child directory, including same-name MCP
precedence, the nonempty override file, and the byte limit. The checkout and the supplied trust
config stayed byte-identical.

The [OpenCode runner](https://github.com/beingmomen/one-setup-all-agents/actions/runs/53299841719/job/165062977243)
repeated MCP discovery with OpenCode 1.19.6. Both file extensions and both native layouts
resolved from the root and a child directory. The project won a same-name collision with
the global member, both files retained their native MCP layout, and `opencode.jsonc` won the
collision when both project files existed. Discovery added `$schema` in each project file
tested. The Windows run covered MCP config discovery. The dummy-model instruction capture
was run on Linux.

## Reproduce these checks

Pass explicit paths to installed CLI binaries when testing pinned releases. The probes create and
clean up their own fixtures. The optional `--scratch-dir` points at a directory for temporary
files.

```sh
python docs/verification/project_scope_probe.py --codex codex --claude claude --opencode opencode
python docs/verification/project_scope_instruction_probe.py --claude claude --opencode opencode
```

## Checks still open

- **Antigravity:** probe instructions in `.agents/rules/`, `.agent/rules/`, and `AGENTS.md`.
  Record activation and size limits and check App, CLI and IDE discovery. Verify whether a
  workspace MCP store exists before making a claim about native project MCP.
- **Remaining host combinations:** verify any platform or release whose behavior will be enabled
  by default. Results above apply to the tested Linux CLI releases.
- **Product integration:** run add, read, edit, remove, an empty repeat plan and undo through the
  project CLI after it exists. The M0 probes characterize native storage and replay behavior.

## Antigravity desktop fixture

Run `python docs/verification/antigravity_project_fixture.py antigravity-fixtures` from a
directory where the fixture path is new. On Windows, `py -3` can serve as the Python command.
The script creates separate disposable Git repositories and prints the prompt to use. It leaves
existing repositories and Antigravity settings alone.

1. Open `control` in the installed App, IDE or CLI and start a fresh session. Send the printed
   prompt. Record a reply of `NONE` and look for any file-read action in the transcript.
2. Repeat in `root-instructions`, `workspace-rules`, and `legacy-rules`. Use a fresh session
   each time. Compare the plain workspace rule with `always-on-rules`. Record whether the tool
   recognizes the candidate `always_on` front matter or offers another activation format.
3. If the workspace rule is discoverable, repeat in `long-rule`. The first marker is near the
   beginning and the last marker is after more than 24,000 bytes. Treat a missing marker as
   inconclusive if the session read files on demand or the rule never activated.
4. On each surface, check whether the MCP controls explicitly offer a workspace store. Record
   the label or path category shown. Existing global MCP configuration can stay in place
   without any changes.

Record the OS, Antigravity version, surface, project trust state, fixture name, reply and any
checkout changes. Share the fixture observations and omit personal paths or account details.
