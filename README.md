# one-setup-all-agents

**One setup for all your AI coding agents.** A shared agent config for Claude Code, Codex, OpenCode and Antigravity: write your config once, give every agent the same setup, and use one journal for recovery and undo.

> **Status: pre-alpha.** The five public commands (`init`, `sync`, `status`, `resolve`, `undo`) are implemented with full engine safety guarantees (atomic writes, journaled operations, backups, and undo). Real-world verification against live tool environments is in progress. Do not install it expecting a finished production release.

## Why

If you use more than one AI coding agent, you keep the same things in several places: your global instructions, your MCP servers, your skills. Each tool stores them in a different file with a different format, and they drift apart. Syncing them by hand is tedious, and a sync tool that rewrites your real config files is scary.

`one-setup-all-agents` is built around the second problem. It does not try to support the most tools. It tries to be the one you trust with your real config:

- **Write once.** One source config; every detected tool gets the same instructions, MCP servers and skills.
- **Safe by default.** `sync` shows a dry run first. Every write is atomic, backed up and recorded.
- **Journaled recovery and undo.** `all-agents undo` recovers unfinished work or reverses the last completed operation.
- **Nothing to trust blindly.** Zero runtime dependencies (Python standard library only). Secrets are referenced by environment-variable name; their values are never read from your environment, printed, or written by `all-agents` into your configs (backups keep exact copies of the files they protect).

## Quick Start (5 minutes)

Try it in dry-run mode without installing:

```bash
uvx one-setup-all-agents init --dry-run
```

Or install with `pipx`:

```bash
pipx install one-setup-all-agents
```

If Windows 11 Smart App Control blocks the launcher, see the [Python module workaround](#known-boundaries--limits).

### 1. Import your existing setup

Detect your installed tools and import existing instructions, MCP servers, and skills into the shared config:

```bash
all-agents init
```

Expected output:
```text
Detected tools:
  Claude Code (claude): installed (~/.claude)
  Codex (codex): installed (~/.codex)
Import proposal:
  - Instructions: imported
  - MCP servers (2): imported
  - Skills (1): imported
initialised operation 20261110T024601Z-71bf
the safety snapshot is kept permanently
```

`all-agents init --dry-run` previews the import. Complete `init` to create the `config.toml` required by `sync`, including `sync --dry-run`. If you set `--config-dir`, use the same directory for both commands. See the [MCP guide](docs/mcp.md#where-mcpjsonc-lives) if you already drafted an `mcp.jsonc`.

### 2. Review and apply changes to all agents

Preview the planned changes across all tools, then confirm to apply:

```bash
all-agents sync
```

Expected output:
```text
Plan: 2 change(s), 0 conflict(s)
To run:
  1. edit file ~/.claude/CLAUDE.md: write the shared instructions
  2. edit file ~/.codex/AGENTS.md: write the shared instructions
Apply these changes? [y/N]: y
applied operation 20261110T024601Z-3b2f
```

### 3. Verify that all agents match

Check the status of every tool and kind of configuration:

```bash
all-agents status
```

Expected output:
```text
Claude Code (claude): in sync
  instructions: in sync
  mcp: in sync
  skills: in sync
Codex (codex): in sync
  instructions: in sync
  mcp: in sync
  skills: in sync
Undoable operations: 2
```

When something differs, `status` lists the items below their kind: what `sync` would add, update or remove, what is blocked, and what exists only in that tool. It never writes anything. For example:

```text
Codex (codex): differs
  instructions: in sync
  mcp: differs (items: docs-server, old-server)
    sync would add: docs-server
    sync would remove: old-server
  skills: in sync
    only in this tool: my-own-skill
```

| Option | Effect |
|---|---|
| `--details` | Show every item with its paths, blockers and a masked diff |
| `--tool TOOL` | Show only this tool (repeatable); unfinished operations are always shown |
| `--json` | Machine-readable output; `changes` has one record per item ([ADR 0024](docs/decisions/0024-drift-model-and-status.md)) |
| `--quiet` | Print one warning line at most and do not fail on drift; not with `--json` or `--details` |
| `--versions` | Also ask each tool for its version (slower) |

`status` exits `2` when `sync` would change something, an item is blocked, a tool's file cannot be read, or an operation is unfinished. Items that exist only in one tool and block nothing do not count: with nothing else to report, it exits `0`. It exits `1` on an error.

An installed tool without a `[tools.<id>]` table in `config.toml`, for example one installed after `init`, is shown as `disabled` with a warning, and `sync` skips it. To include it, add the table with `enabled = true`.

### 4. Reverse any change if needed

Undo the last operation with exact byte or CLI inversion from the journal:

```bash
all-agents undo
```

Expected output:
```text
undone operation 20261110T024601Z-3b2f (sync)
1 more can be undone
```

To change a shared MCP server even when it is already in sync, name it explicitly.
The first command inspects the choices. The second asks for a decision in a terminal.

```sh
all-agents resolve --tool codex --item demo-server --preview --json
all-agents resolve --tool codex --item demo-server
```

Choose `disable` here for Codex alone, or globally for the server's targets.
Global disable asks separately about each target without a switch, including inactive tools.
Global `enable` keeps individual exclusions. Check the preview for what changes now,
what stays protected and what a later sync may do.

To keep an MCP server configured but switched off in selected tools, add
`"disabled_for": ["codex", "opencode", "agy"]` to its entry in `mcp.jsonc`, listing only
its targets. Claude Code has no per-server switch. See [disable and withdrawal](docs/mcp.md#disable-a-server-in-selected-tools)
before changing its targets or disabling a server globally.

## When `sync` Leaves an Item Alone

`sync` changes or removes an item only while it is as the last `sync` left it. If you, or the tool, changed it in the tool, `sync` reports a conflict, exits `3` and syncs everything else. `--yes` does not override this.

Run `resolve` in a terminal and name the tool:

```bash
all-agents resolve --tool codex
```

It lists the items that differ. For each MCP server you choose what to do:

| Action | What it does |
|---|---|
| `apply-shared` | Replaces the version in the tool with the shared one. If the shared config does not have the server for this tool, it removes it from the tool. |
| `promote` | Puts the version of the tool into the shared config. What the tool cannot store, such as `description`, keeps its shared value. |
| `install` | Writes a shared server into the tool that does not have it. |
| `import` | Adds a server that only the tool has to the shared config. |
| `delete-local` | Deletes a server that only the tool has, and that `all-agents` did not write, from the tool. |
| `remove-shared` | Removes a server from the shared config. It also leaves this tool if `all-agents` wrote it there. |
| `skip` | Leaves it as it is. |

Before anything is written, `resolve` shows every file and command and every value that changes (secrets masked), and asks once. It writes the tool you named and the shared config. A change of the shared config reaches the other tools with the next `all-agents sync`, and the preview says what that will do.

When another tool can get the chosen items now, `resolve` asks which of your other tools to write in the same run; Enter means none. A tool is offered an item only when a plain `sync` would change it there after this run, so nothing is taken over and no edit is replaced. `delete-local` and the `import` of a skill never reach another tool. Everything in the run is written or nothing is, and one `undo` reverses all of it.

`apply-shared`, `delete-local` and `remove-shared` delete what the tool has; the preview shows every value and comment that goes away. `import` and `promote` are not offered when the shared config would not get the whole version, or when a value looks like a secret, and `resolve` says why.

For the instructions you choose one of these:

| Action | What it does |
|---|---|
| `apply-shared` | Replaces the instructions of the tool with the shared ones, or writes them into a tool that has none. |
| `promote` | Makes the version of the tool the shared `instructions.md`, for all tools. |
| `import` | The same when the shared config has no `instructions.md` yet. |
| `skip` | Leaves them as they are. |

`import` and `promote` copy the file without the part for that tool (`instructions.<tool>.md`), which must be exactly at its end. In the file of the named tool, Windows line endings become LF, a byte order mark is removed and it ends with one line break. They are not offered when the file is not UTF-8 text, when another enabled tool could not hold the result, or when a line looks like a real secret. No action is offered for a file that leads into the shared config folder, or that another tool shares when the two need other instructions. Every other line that is shown with something hidden is listed before you confirm. The check is a heuristic, so read the preview: everything in the file goes to every tool. When the file of the tool is a link, or another tool has the same file, `resolve` says which file really changes and who else reads it. `resolve` does not delete instructions; do that by hand.

`--item` limits the run to one item, by its name or its id (repeatable). `--preview` only shows what was found, and so does a run without a terminal; `--preview --json` prints it as JSON.

For a skill you choose one of these:

| Action | What it does |
|---|---|
| `install` | Links a shared skill into the tool that does not have it. |
| `apply-shared` | Points the entry that `all-agents` made at the shared skill again. |
| `import` | Copies the skill folder of the tool into the shared config, for all tools. The tool keeps its own folder or link. |
| `delete-local` | Removes the link, the unedited copy or the manifest entry from the tool. The folder that a link leads to is not touched. |
| `exclude-skill-group` | Adds the skill to `skills_exclude` for each active tool that shares the folder. Offered when an individual exclusion is ineffective and the shared entry can be safely withdrawn. |
| `skip` | Leaves it as it is. |

`resolve` never deletes or replaces a folder that `all-agents` did not make, or a copy that was edited. It does not put a skill of a tool over a shared one, and it does not remove a skill from the shared config. Do those by hand, then run `all-agents sync`. Codex and OpenCode read one skills folder, so a change there reaches both, and the preview says so.

When you exclude a shared skill for Codex and OpenCode still needs it, `sync` adds a Codex `[[skills.config]]` setting and keeps the shared entry. An existing setting you wrote is preserved, and if it conflicts, `status --details` explains why. OpenCode has no verified per-skill switch for this folder. If another tool still needs the entry, `status --details` reports the OpenCode exclusion as ineffective.

`import` copies the files of the folder, without empty folders, and lists each one before you confirm. It is not offered for a skill with more than 400 files or 400 folders, more than 16 MiB, a file over 4 MiB or folders more than 16 deep, for a skill without a file named exactly `SKILL.md`, with a link, junction or other reparse point (such as a cloud placeholder) inside, with a file or folder name that Windows cannot hold, with a name that the shared config has already (in any upper or lower case), or with a file whose name says that it holds secrets, such as `.env` (not `.env.example`), a private key or `credentials.json`. When you choose it, the files are scanned for secrets as instructions are, and a line that looks like a real secret refuses the whole skill. A file is checked as text when it is UTF-8, or UTF-16 or UTF-32 with a byte order mark. Any other file is checked on its runs of plain ASCII text only, so a UTF-16 file without a byte order mark is in effect not checked. The check is a heuristic, so read the files yourself before you share them.

To keep an MCP server or a skill in one tool only, give it a name there that the shared config never used.

`all-agents status --details` shows both versions side by side, with secrets masked.

**In an MCP server, only the fields that `all-agents` manages count as a change.** These are the fields it writes from `mcp.jsonc`. Another field that you add to such a server in the tool, for example an OAuth setting, stays while `sync` updates the server. It is no conflict either, so it does not protect the server: when the server leaves the shared config, `sync` removes the whole entry, and your field goes with it. `undo` brings both back. Claude Code is an exception for a field that its CLI does not store, for example `oauth` on a stdio server: `sync` then reports a conflict and neither updates nor removes that server (see [MCP servers](docs/mcp.md)).

The same happens after an upgrade from 0.1.2 to an item that already differed from the shared config, because nothing says which side changed. To avoid it, run `all-agents sync` before you upgrade.

## Terminal notices (in development)

Automatic installation is disabled pending live checks on Windows and Linux
([ADR 0044](docs/decisions/0044-terminal-first.md)). Until the first channel passes,
public commands reject `drift_warning`. Leave the key out and use
`all-agents status --details` in a terminal, including when using Desktop.

You can already defer a difference. Use the tool ID and item name shown by
`status`. Repeat `--item` to confirm several deferrals together.

```sh
all-agents resolve --tool codex --item demo --defer --preview
all-agents resolve --tool codex --item demo --defer
```

Only an interactive confirmation records the deferral. The operation stores
fingerprints in the ledger and leaves both configurations alone. The notice
skips the item while both sides and their comparison method still match.
The difference stays in `status`. Use `all-agents undo` to reverse the latest operation.

Once a channel passes verification, set `drift_warning = true` in its existing
`[tools.<id>]` table. Preview with `all-agents sync --only hooks --dry-run`
and confirm with `all-agents sync --only hooks`. Ordinary `sync` includes hooks too.
Use a persistent Python installation. Review the command in Codex before granting
trust. For removal, leave the tool enabled, remove the key and sync again from
the same installation. Edited or unowned definitions are left alone. Both
installation and removal support `undo`.

## Config Locations

Source configuration and engine state locations follow standard platform conventions (see [ADR 0002](docs/decisions/0002-config-and-state-locations.md)):

| OS | Shared Config (`config_dir`) | Engine State (`state_dir`) |
|---|---|---|
| Windows | `%APPDATA%/one-setup-all-agents` | `%LOCALAPPDATA%/one-setup-all-agents` |
| Linux | `$XDG_CONFIG_HOME/one-setup-all-agents` (or `~/.config/...`) | `$XDG_STATE_HOME/one-setup-all-agents` (or `~/.local/state/...`) |
| macOS | `~/.config/one-setup-all-agents` | `~/.local/state/one-setup-all-agents` |

Overrides: Setting `ALL_AGENTS_CONFIG_DIR` or `ALL_AGENTS_STATE_DIR` overrides the default paths on all operating systems. The options `--config-dir DIR` and `--state-dir DIR` override both; they come before the command, for example `all-agents --state-dir DIR undo`. Use a folder dedicated to `all-agents` for the state, because its permissions are replaced with private ones, and pass the same folder to every command: `undo` finds only what is recorded there.

## How Secrets Work

`one-setup-all-agents` operates under a zero-secret-exposure principle:

- **Variable References Only:** Secrets (API keys, tokens, auth headers) are referenced strictly by environment-variable name (e.g. `${GITHUB_TOKEN}` or `Authorization: Bearer ${NAME}`).
- **No Secret Values:** Cleartext secret values are never requested, read from your environment, printed to stdout/stderr, or added by `all-agents` to `mcp.jsonc` or tool configs (servers it does not own, and keys it does not manage, are kept as they are); however, `init` snapshots and operation backups copy existing tool config files byte for byte into the private state directory (`0700` dirs, `0600` files on POSIX; on Windows an ACL for you, SYSTEM and Administrators only), so pre-existing literal secrets in those files stay in the backups (see [Secrets and Variable References](docs/mcp.md#secrets-and-variable-references)).
- **CLI Guard:** If an adapter must run an external CLI (such as `claude mcp add-json`), arguments are scanned to ensure no secret values are passed on the process command line.

For the full `mcp.jsonc` schema, variable reference rules, per-tool translations, and limits, see the [MCP servers guide](docs/mcp.md).

## Supported tools

| Tool | Adapter id | v0.1 (global scope) | Windows | Linux | macOS | Notes |
|---|---|---|---|---|---|---|
| Claude Code | `claude` | partial | [verified (2.1.319, 2026-11-10)](docs/verification/windows.md) | [fixtures only (CI)](docs/verification/linux.md) | [unverified](docs/verification/macos.md) | MCP is written through the tool's own CLI, because running sessions also write its config file. |
| Codex | `codex` | partial | [verified (0.167.0, 2026-11-10)](docs/verification/windows.md) | [fixtures only (CI)](docs/verification/linux.md) | [unverified](docs/verification/macos.md) | Only a managed region of its TOML config is edited. |
| OpenCode | `opencode` | partial | [verified (2.2.6, 2026-11-10)](docs/verification/windows.md) | [fixtures only (CI)](docs/verification/linux.md) | [unverified](docs/verification/macos.md) | First adapter to be ported (simplest). |
| Antigravity (`agy`) | `agy` | partial | [verified (1.5.1, 2026-11-10)](docs/verification/windows.md) | [fixtures only (CI)](docs/verification/linux.md) | [unverified](docs/verification/macos.md) | Does not follow Windows junctions, so each skill is listed in its `skills.json` manifest by the path of the source folder. Has no variable reference for secrets, so an http server with headers is not written. |

Windows verification was conducted live against the installed CLI binaries for each supported tool. Linux verification executed the full test suite in Ubuntu (WSL2), with tool binaries marked fixtures only as they were not installed in the WSL environment per the maintainer gate decision. The macOS report records historical results only. See individual verification reports in [`docs/verification/`](docs/verification/) for details.

CI runs the test suite and CLI smoke tests on Windows and Linux only. macOS testing is discontinued ([ADR 0043](docs/decisions/0043-ci-platforms.md)).

## Safety Model

`one-setup-all-agents` is designed to be the tool you trust with your real developer environment:

- **Dry-run by default:** `sync` shows a detailed change plan before asking for confirmation.
- **Checked before the first write:** After you confirm, `sync` checks the whole plan again. If the shared config, a tool's file, a link or a server changed meanwhile, it stops and writes nothing. Two changes that would meet in one file or folder are refused.
- **Your edits are kept:** An item that somebody changed in the tool since the last `sync` is a conflict and is left alone, also when `all-agents` wrote it. In an MCP server, only the fields that `all-agents` manages count (see [When `sync` Leaves an Item Alone](#when-sync-leaves-an-item-alone)).
- **Atomic file writes:** Config files are written using temporary siblings and atomic replacements; incomplete writes never corrupt your setup.
- **Private permissions:** On POSIX, state directories are `0700` and journal files are created with `0600`. On Windows, the state directory gives access only to you, SYSTEM and Administrators, and inherits nothing from its parent folder; a file system without ACLs (such as exFAT) gives a warning instead. Administrators can still read the backups on every system.
- **Automatic backups:** Every modified file is backed up before any write occurs.
- **Unified journal:** All operations (file edits, links, CLI calls) are recorded with exact inverse actions in an append-only journal.
- **Drift detection:** `undo` checks that file contents match what was written. If you edited a file manually after running `sync`, ordinary `undo` requires `--force` to overwrite your edits. An MCP server that a tool's own CLI manages is checked too: if it changed since `sync`, `undo` stops before it restores anything, and `--force` does not override that. During manual CLI recovery, `--force` acknowledges the reconciled steps and drift checks still apply.
- **State format:** The first command of this version that writes upgrades the state directory. From then on version 0.1.2 and older refuse to use it. Run `all-agents sync` before you upgrade: an item that differs from the shared config at the upgrade becomes a conflict.
- **Unfinished CLI changes:** If a tool command fails or is interrupted, `status` reports the unfinished operation and `sync` refuses to proceed. Run `all-agents undo --recover OP_ID` with the reported operation ID. If recovery reports an uncertain forward or inverse command, ensure the child process has stopped and restore the tool state from just before the original forward step. Then run `all-agents undo --recover OP_ID --force` to acknowledge that step and continue recovery; it checks that the server really is as it was before that step. If an inverse fails during recovery, inspect and reconcile that step before acknowledging it in a separate invocation. Targeted recovery refuses a finished or missing operation ID, so a stale hint leaves completed work in place. If the program of a tool command was not found, nothing ran: install it or put it on PATH, then run the same `undo` again, without `--force`.

## Known Boundaries & Limits

- **Windows 11 Smart App Control:** When set to `On`, Windows can block unsigned console script launchers such as `all-agents.exe` and `one-setup-all-agents.exe` with the error `An Application Control policy has blocked this file`. These launchers are generated by `pip`, including installs managed by `pipx` or made inside a `venv`. Run the module with the digitally signed Python interpreter from the environment where `one-setup-all-agents` is installed. Use `python -m one_setup_all_agents` in place of `all-agents` in every command. For a `pipx` install, replace `python` with `<PIPX_LOCAL_VENVS>\one-setup-all-agents\Scripts\python.exe`. Run `pipx environment --value PIPX_LOCAL_VENVS` to get the value of `<PIPX_LOCAL_VENVS>`.

  ```bash
  python -m one_setup_all_agents init --dry-run
  ```

  `uvx` ran with Smart App Control set to On in the [Windows verification run](docs/verification/host-surfaces.md#smart-app-control-enforcement-2026-12-23), using both a local wheel and PyPI. Smart App Control decisions can vary by machine. If Windows blocks the launcher, use the Python module command above.

- **Antigravity HTTP headers:** Antigravity does not support environment-variable expansion in HTTP headers; remote MCP servers requiring authorization headers are flagged as unsupported and skipped.
- **Windows Junctions:** Antigravity does not follow directory junctions; skills are referenced by direct directory paths in `skills.json`.
- **Codex Overrides:** If a non-empty `AGENTS.override.md` is present in Codex config, `all-agents` flags a conflict rather than silently writing inactive instructions.
- **Claude Code CLI:** Claude Code configuration is maintained through `claude mcp` CLI calls to avoid race conditions with running Claude sessions. Parameters not supported by the CLI (like `cwd`) are flagged as unsupported.

## Roadmap

- **v0.1**: The five public commands (`init`, `sync`, `status`, `resolve`, `undo`), global scope, for instructions, MCP servers, and skills.
- **v0.2**: Project scope, including safety and permissions for shared repositories you do not own.
- **Later**: Hooks, granular tool permissions, memory, and accounts.

## Development

```bash
pip install -e .
python -m unittest discover -s tests
```

Do not install it expecting stability while in pre-alpha.

Decisions are recorded in [docs/decisions](docs/decisions/). To add a tool, see [docs/adding-a-tool.md](docs/adding-a-tool.md) and [CONTRIBUTING.md](CONTRIBUTING.md). Security policy and vulnerability disclosure are in [SECURITY.md](SECURITY.md). Rules for AI tools working in this repository are in [AGENTS.md](AGENTS.md).

## License

MIT. See [LICENSE](LICENSE).
