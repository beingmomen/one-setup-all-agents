# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added
- The command `all-agents resolve --tool TOOL` settles, item by item, where one tool and the shared config differ. For MCP servers you can write the shared version into the tool, take the version of the tool into the shared config, add or remove a server on either side, or skip it. It shows every file and command first, asks once, and `undo` reverses the whole run. Skills are listed and cannot be changed by it yet (#17).
- `resolve` settles instructions too: `import` or `promote` makes the version of a tool the shared `instructions.md`, and `apply-shared` writes the shared one into the tool. The part for one tool (`instructions.<tool>.md`) is not copied; the end of the tool's file must be exactly that part. A version that another tool could not hold, such as more than 24,000 bytes for Antigravity, is refused. The file of the tool you named gets LF line endings, one final line break and no byte order mark when its version is taken, and the preview says so. `resolve` never deletes instructions (#17).
- Before a version of a tool goes into `instructions.md`, its text is scanned for secrets. A key or token of a known form (also a Slack webhook address, a Stripe live key and an npm token), a private key, a password in a web address, and a value behind a name such as `password` or `token` that has a random part of 16 characters or more block it. Every other line that is shown with something hidden is listed before you confirm, and copied as it is. This is a heuristic with known limits. A password made of words or shorter than 16 characters does not block, and neither does a key whose parts between `/ : . ~ _ + = -` are all shorter, such as a UUID and a few base64 keys. A number of up to 6 digits or one small word of up to 8 letters is not even listed, except behind the name of a password: one that holds `password`, `passwd`, `passphrase`, `passcode` or `pwd`, has `pass`, `pin` or `secret` as a part (`db_pass_prod`, `pinCode`), or ends in `pass` or `secret`. Backticks, `*` and a two-column row of a table around a name and its value are read through. A name of two words such as "API key" does not block. `passwd` with no `=` or `:`, a short `pw:`, a sentence such as "Use password X" and any secret with no name and no known form are not recognised at all. So read the preview (#17).
- `resolve` changes no instructions file that leads into the shared config folder, and none that another tool shares when the two need other instructions (`instructions.<tool>.md`) (#17).
- When the instructions file of a tool is a link, is in a linked folder, or is also the file of another tool, `resolve` says which file really changes and which tools read it; `--preview --json` has it as `linked_file` (#17).
- Adapters: the optional method `instructions_refusal` (#17).
- `resolve --item ID|NAME` (repeatable) limits it to some items. `resolve --preview` and a run without a terminal only show what was found; `--preview --json` prints one JSON document. The exit codes are 0 to 5, see ADR 0026 (#17).
- `resolve` edits `mcp.jsonc` in place: comments, order and all other servers stay as they are. It does not offer `import` or `promote` when the shared config could not hold the whole version, or when a value looks like a secret by its form or by its name (`DB_PASS`, `--pat`, `?key=`). A secret with an ordinary name and form is not recognised, so read the preview (#17).
- `resolve` shows the whole stored entry before and after, with private values masked (also a value whose name says secret, such as `DB_PASS`), and names the settings that the shared config does not get and the comments that go away, in `mcp.jsonc` and in the file of the tool. It writes nothing when something changed since it was shown (#17).
- Adapters: the optional methods `mcp_stored_fields`, `mcp_left_out` and `planned_member` (#17).
- `status` reports every item on its own: what `sync` would add, update or remove, what is blocked and why, and what exists only in one tool. A conflict no longer hides the other changes of its kind (#15).
- `status --details` shows the paths, blockers, recommendation and a masked diff of each item, also with `--json`. `status --tool TOOL` (repeatable) limits the output to some tools; unfinished operations are always shown (#15).
- `status --json` adds `changes`, with one record per item (`id`, `tool`, `kind`, `name`, `state`, `owned`, `origin`, `sync_action`, `recommendation`, `blockers`, `details`). It is always present; the schema number and the existing fields stay as they were (#15).
- `status` also lists stored entries that all-agents cannot import: an MCP entry without a command or URL, a skill link whose target is missing, and an Antigravity skills manifest entry whose folder is missing (#15).
- `status` warns about an installed tool that `config.toml` does not list, and says how to include it (#15).
- Adapters: the optional methods `raw_member`, `raw_keys` and `owned_view`. An adapter without `raw_member` is still reported per kind (#15).
- The global option `--state-dir DIR`, before the command, chooses the directory for the journal and the backups. It beats `ALL_AGENTS_STATE_DIR` and gets the same private permissions. Every `undo` command that a message prints now names the directory when it is not the default one, or when `ALL_AGENTS_STATE_DIR` would send the command to another one (#16).
- `status --json` fills `origin` with `local`, `shared` or `both`: which side changed since the tool and the shared config last agreed. It stays `unknown` when that is not recorded, or when it was recorded by another comparison rule, for example before a timeout was added to the shared config (#16).
- `status` says what an unfinished operation affects also when that is only the shared config (`source/mcp`) or only what all-agents recorded (#16).
- Adapters: the optional method `local_view`, for a tool whose managed fields depend on the wanted value, and `affected` on `EditFile` and `Link` ops (#16).

### Changed
- `status` recommends `resolve` instead of `inspect` for an MCP server or instructions that `resolve` can settle, and the conflict message of `sync` names the command. Where `resolve` would refuse every action for instructions, `status` says `inspect` (#17).
- In a diff of instructions, `status` and `resolve` also hide the values that the secret scan above blocks (#17).
- `--config-dir` expands `~`, as `--state-dir` does (#17).
- What `status` and `sync` show has `***` for a value whose name says secret (`DB_PASS`, `--pat`, `?key=`). The files are written as before (#17).
- More values count as secrets: `glpat-` tokens and `AKIA` and `ASIA` key ids. They are masked, and `mcp.jsonc` is refused when it holds one (#17).
- A long random value in the query or fragment of a URL is masked. `mcp.jsonc` may hold it, but `import` and `promote` do not copy it from a tool (#17).
- `sync` no longer overwrites or removes an item that somebody changed in the tool, also when all-agents wrote it before, and also with `--yes`. It reports a conflict, exits 3, and syncs the other items. For this it records a hash of each item when the tool and the shared config agree. The README says how to settle such a conflict (#16).
- Only the fields that all-agents manages count for that. A field that you add in the tool to an MCP server is no conflict: it stays while `sync` updates the server, and it is removed with the server when that leaves the shared config (#16).
- **Before you upgrade, run `all-agents sync` with the old version.** An item that differs from the shared config when this version first runs has no such record, so nobody can tell which side changed, and it becomes a conflict. Items that are equal are recorded by the first `sync`: its preview lists them as "no change in the tool" (#16).
- `sync` can now have work that changes only its own records, and it can be undone like any other run. `undo` and `undo --list` say when no tool was changed (#16).
- `undo` compares what all-agents recorded since with what the operation left, and stops when they do not fit, as it does for a changed file. `--force` overrides it (#16).
- Adapters: an adapter must override `raw_member` and `owned_view` before `sync` changes or removes an item it owns. Without them it only adds items. `Link.transfer` is gone (#16).
- The state directory has a new format, 2. The first `init`, `sync` or `undo` of this version that writes an operation upgrades it. From then on 0.1.2 and older refuse `status`, `sync` and `undo` there, and change nothing. Run `all-agents sync` before you upgrade. Commands that only read or preview, and a cancelled or refused run, never upgrade; while an operation of the older version is unfinished, `sync` refuses and names the `undo --recover` command that finishes it (#16).
- A state directory that a newer version wrote is refused with a message that says so, instead of the advice to reinitialise (#16).
- `sync` runs the commands of the tools first, then writes shared source files, then files and links of the tools. When the first command fails, no file has changed (#16).
- `init` writes nothing and takes nothing over when an item that it would take over changed since `init` read it, also while its first questions were open. Run it again then (#16).
- `sync` checks everything again after the confirmation and before it opens an operation: the shared config, the ownership record, every file, link and MCP server it is about to change, and where each path leads. If one of them changed, it writes nothing. Before, a changed file was noticed half way and the run was reverted (#16).
- `sync` refuses two changes that meet in one file or folder, also through a link, for example two tools whose instructions files are links to one file. `status` shows them as blocked (#16).
- Claude Code: `sync` reads each MCP server right before and after the command that changes it. A server that changed after the preview is left alone. A command that exits with 0 but does not leave the wanted server needs manual recovery (#16).
- Claude Code: `sync` reports a conflict, and writes nothing for that server, when it would replace or remove an entry with a field that the Claude CLI drops or rewrites, for example `cwd` or a missing `args`. Before, such an entry could not be put back as it was (#16).
- When the program of a tool command is not found, nothing ran: `sync` puts back what it changed, and `undo` works again as soon as the program is back, without `--force` (#16).
- `undo` stops before it restores anything when an MCP server that a tool command wrote has changed since, cannot be read, or is kept in another place now. `--force` does not override this. It only confirms that you put the server back by hand, and `undo` checks that you did (#16).
- `undo` of an operation of 0.1.2 or older works as before, with a warning when it has tool commands, because their result cannot be checked (#16).
- Adapters: a `RunCli` op must say which item it changes (`subject`, `storage`, `before`, `wanted`, and `keeps` for fields to carry over), and its adapter must override `raw_member` and `owned_view` (#16).
- `status` exits 2 only when `sync` would change an item's content, an item is blocked, a file cannot be read, or an operation is unfinished. A change of only the ownership record no longer causes exit 2 (#15).
- `status` treats an installed tool that `config.toml` does not list as disabled, as `sync` already did (#15).
- When one tool withdraws a skill link that another tool still wants, the preview says who releases and who keeps it, or takes it over, and that nothing changes on disk (#16).
- `sync` reports a conflict, and writes nothing at that path, when tools want different folders for one skill link (before, the first tool won), when a tool withdraws a shared link that is not as another tool needs it, when the link or copy cannot be read, and when `undo` could not make a link again (a Windows symlink without the right to create symlinks) (#16).
- `sync` stops before it writes anything if a shared link, or the set of tools that want it, changed after the preview (#16).
- `status --quiet` names `sync` only when `sync` can fix the drift; for a file that cannot be read, a conflict or a missing CLI it points to `status --details`. It cannot be combined with `--json` or `--details` (#15).
- `sync` names the items (masked) and the direction in the description of an MCP or skills manifest edit for OpenCode, Antigravity and Codex (#15).
- Document the Python module workaround for Windows 11 Smart App Control blocking the CLI launchers (#21).

### Fixed
- `undo --recover` of an `undo` that was killed at its very start records it as an undo. Before, the next `undo` could offer to undo that undo (#16).
- `undo`: when the process was killed just before the record of the undone operation was updated, the next `undo` finishes it. Before, every later `undo` failed with "there is nothing to revert" (#16).
- `init` takes one snapshot of a file that two tools share through a link (#16).
- `sync --tool` no longer removes a skill link that another enabled tool still uses, for example the folder that Codex and OpenCode share. This also holds when the skills folder of one tool is itself a link to the folder of another (#16).
- A shared skill that was copied instead of linked is no longer replaced by a link when one tool withdraws it, and a copy that is out of date no longer counts as what the other tool wants (#16).
- `undo` of an ownership change of a shared skill link leaves the link alone. Before, it was refused when the link had changed since, and `--force` rewrote it (#16).
- `undo` restores a copied skill that was replaced by a copy of another folder with the same content. Before, the copy kept the name of the new folder as its source (#16).
- macOS: a skill that is renamed only in upper or lower case keeps its link, as on Windows (#16).
- Windows: `undo` restores a skill link (junction) whose target folder no longer exists, also for folder names with `&`, `%` or `^` and for link paths longer than 260 characters (#27).
- `undo`: if an entry cannot be restored, for example because its backup is damaged or missing, the entry that is there now is kept or put back. If the process is killed half way, the next `undo` continues (#27).
- Linux and macOS: `undo` can restore a skill link whose target folder no longer exists (#27).

### Security
- Windows: the state directory, which holds backups of the tools' config files, gives access only to the current user, SYSTEM and Administrators, and no longer inherits permissions from its parent folder. The next `sync` or `undo` that is not a dry run corrects an existing directory and the backups in it, even when it has nothing to change, also one chosen with `ALL_AGENTS_STATE_DIR` (use a dedicated folder). A file system without ACLs gives a warning; if the ACL cannot be set while other accounts may have access, the command stops before it writes a backup (#28).

## [0.1.2] - 2026-12-02

### Fixed
- Claude Code: a missing CLI is reported as a conflict when a pending MCP change requires it. Tool detection still reports invalid path overrides (#12).
- `sync`, including `sync --dry-run`, now names the missing `config.toml` and directs users to `all-agents init` (#12).

### Changed
- Document initialization, how to merge hand-written MCP entries after import, and how to target OpenCode in `sync` (#12).
- Run the engine's file symlink backup and undo tests on Windows when the environment permits symlink creation (#13).

## [0.1.1] - 2026-12-01

### Added
- Docs: MCP servers guide (`docs/mcp.md`): source schema, variable references, per-tool translation, and limits (#1).
- OpenCode: map `startup_timeout_sec` to per-server `timeout.startup` (milliseconds) in the v2 layout while preserving sibling `catalog` and `execution` timeout keys (#3).
- ADR 0021 recording MCP source validation rules, literal-secret import behavior, and adapter alignment (#3).
- `undo --recover OP_ID` recovers only that unfinished operation; if it has finished or is missing, the command exits with an error without undoing completed work. `--recover` works with `--force` and cannot be combined with `--list` (#7).
- `status --json` adds `unfinished_operations` (each with `id`, `state` `needs_inspection`, `affected` tool/kind pairs and `unknown_scope`); an affected tool or kind shows `needs_inspection` and keeps its detected state in `previous_state` (#7).
- ADR 0022 recording how unfinished operations are reported and how unverified CLI steps are recovered (#7).
- ADR 0023 recording that secret detection and masking derive from the same analysis (#5).

### Changed
- Source loader and adapters share one HTTP header scheme rule (`^[A-Za-z][A-Za-z0-9._-]*$`) (#3).
- Preserve `description` on `ServerEntry` through `mcp.jsonc` load/render round trips without writing it to any tool (#3).
- Update Claude Code `CLAUDE_CONFIG_DIR` notes: relocation of `.claude.json` is verified on Windows; relocation of `CLAUDE.md` and skills, and Linux/macOS, are unverified (#3).
- `status` reports every unfinished operation (its ID, the affected tool/kind pairs or `global/unknown`, and the `all-agents undo --recover OP_ID` command) even when the tools match the source; it exits 2, and `status --quiet` prints one warning and exits 0 (#7).
- `sync` checks for unfinished operations before reading the source, planning or reporting nothing to do, and stops with exit 1 and a hint naming `all-agents undo --recover OP_ID` (#7).
- `undo`: an invocation that recovers an unfinished operation ends after the recovery; the preceding completed operation stays on the undo stack (#7).
- Secret masking: a quote-, escape- and line-aware scanner (`_core/_masklex.py`) replaces the regular expressions that guessed value boundaries, and detection (`has_secret_argv`, `has_secret_text`) uses the same analysis as masking; the source checks, Claude Code's owned-entry check and the engine plan use it instead of comparing masked output with the input (#5).
- `mask_args` keeps a clean JSON argument byte for byte; a rendered plan still sorts the keys of a standalone JSON argument, and clean JSON attached to a flag keeps its format (#5).

### Fixed
- OpenCode: always own `headers` so removing the last header of an owned server removes `headers` from `opencode.jsonc` (#3).
- All adapters: report a `Conflict` (without exposing secret values) when an unowned server carries literal HTTP headers not in `mcp.jsonc`, while keeping owned-server header preservation in Codex and Antigravity (#3).
- `scripts/hooks/pre-commit`: probe `python3`, `python`, and `py -3` by executing a Python 3 check instead of stopping on Windows Store stubs or a Python 2 (#3).
- OpenCode: a new value for a key that holds its default (`"headers": {}`, `"disabled": false`) replaces it instead of adding the key a second time (#3).
- OpenCode: a timeout change edits only `timeout.startup`, keeping comments and other keys in that object, and corrects a non-integer `startup` (#3).
- OpenCode: a `startup_timeout_sec` too large for milliseconds is reported as `Unsupported` instead of crashing; an integer too large for a float is a source error (#3).
- OpenCode: when a key written twice in the user's file would defeat an edit, the edit fails and the file is left unchanged instead of the change being reported as applied; later runs report the same failure until the duplicate key is removed (#3).
- `init`: an OpenCode v1 entry is adopted when only the timeout (which v1 cannot store) differs; `ToolAdapter.normalize_mcp` takes an optional `env` for this (#3).
- Antigravity: a `<scheme> ${VAR}` header is treated alike by `init` and `sync` (not literal), and in all four adapters a literal header on an unowned server is a `Conflict` even when the source server is disabled or cannot be written (#3).
- `init`: a startup timeout that a tool's file holds out of range (not positive, above what OpenCode accepts, or above a 64-bit TOML integer in Codex) is not imported, so it no longer makes the whole proposed source invalid; a non-string header value counts as literal for `init` and `sync` alike (#3).
- Header values: a line break in an `mcp.jsonc` header value is a source error, and a variable reference with a line break is literal in Claude Code, OpenCode and Antigravity (not adopted by `init`); variable names in the source must not end in a line break; in Codex a server, header or variable name ending in a line break is reported as `Unsupported` instead of breaking the whole Codex plan (#3).
- OpenCode: a v1 file whose `mcp` entries only switch servers on or off (`{"enabled": false}`) is recognised as the v1 layout (also when the v1 server is named `servers`), so a same-name source server is a `Conflict` instead of a second entry (#3).
- Codex: a `startup_timeout_sec` above a 64-bit TOML integer is reported as `Unsupported` and not written, since reading it back would drop it (#3).
- Claude Code: an owned server whose entry holds any literal header (also a short value under a custom header name) is not removed or replaced through `claude mcp`, since its old JSON would reach the inverse command line and the journal; it is a `Conflict` whose reason masks a key name that looks like a secret (#3).
- Codex: a boolean `startup_timeout_sec` in the user's file is no longer taken as equal to `1` second (#3).
- OpenCode: removing the last v1 server no longer fails when its name matches a top-level key such as `mcp` or `$schema` (#3).
- Secret detection: the fallback of a reference (`${NAME:-fallback}`, `{env:NAME:...}`) is masked as a whole wherever it appears and is treated as a possible secret (so it is refused in `mcp.jsonc` `env` and refused on owned Claude Code entries); these forms no longer count as plain variable references, so a literal fallback is masked in plans, in `Bearer`, `name=value` and URL credentials and after a secret flag (`--token`), and refused on owned Claude Code entries; `init` masks a field name that looks like a credential in its warnings and `// Note:` comments (#3).
- OpenCode: the post-edit check looks in the object it edited, so removing the last v1 server cannot hide a duplicate key that survives the edit (#3).
- `init` (Claude Code, OpenCode): every `env`/`environment` entry the reader does not import (a fallback such as `${NAME:-x}`, a reference to a variable of another name, or a key under OpenCode's legacy `env` alias) gets a note, so the server is not adopted and a later `sync` cannot silently drop that entry (#3).
- Masking: only a plain `%NAME%` counts as a Windows-style reference (a percent-encoded value is masked). A credential after `Bearer`, in URL userinfo, in `name=value` or in an `Authorization`-style header is kept only when the WHOLE value is a plain reference (a compound value such as `${PREFIX};suffix` is masked), and a nested fallback is masked up to its matching closing brace (an escaped brace never closes it; printed text and plans mask fallbacks before splitting into lines) (#3).
- Codex `init`: an `env` literal that overrides a name in `env_vars` gets a note, so the server is not adopted and `sync` cannot drop the override (#3).
- Claude Code: a key name that is itself a credential (for example a token-shaped header name) makes an owned entry a `Conflict`, with the name masked (#3).
- `init` (all four tools): a non-string `env` value that the reader drops gets a note too, so the server is not adopted (#3).
- OpenCode and Antigravity: a number in a boolean switch (`"disabled": 1`) is no longer taken as equal to `true`, so it is corrected instead of being reported in sync or rewritten unchanged on every run (#3).
- OpenCode: an empty `"environment"` or `"env"` object counts as absent (no change planned right after `init`), and a non-object `env`/`environment` gets an import note (#3).
- Secrets in names: an `env` name that is itself a credential is treated as secret (dropped on import, refused in `mcp.jsonc`), and every `ImportNote` masks its field name when it is created (#3).
- All adapters: a `headers` (Codex `http_headers`) value that is not an object counts as literal: `init` notes it and leaves the server unowned, and `sync` reports a `Conflict` for an unowned entry instead of removing it (#3).
- `env` that is not an object: `init` notes it in all four tools (so the server is not adopted), and an owned Claude Code entry with a non-object `env` or `headers` is a `Conflict`; in OpenCode a `null` `headers`/`environment`/`env` counts as absent (#3).
- A bad `env`/`headers` value (a list, string, number or `false`) is never taken for an empty one when comparing (Claude Code, Codex, Antigravity), so it is a `Conflict` or a correction instead of "in sync"; an owned Claude Code entry with a non-string `env` value is a `Conflict` (#3).
- A header name that is itself a credential is refused in `mcp.jsonc`, dropped and noted on import (Claude Code, OpenCode, Codex `env_http_headers`), and literal for the unowned-entry check; error messages mask such names (#3).
- A VARIABLE name that is itself a credential (in `env_vars`, a same-name `env` reference, a header reference, Codex `bearer_token_env_var` or `env_http_headers`) is refused in `mcp.jsonc` and never imported: `init` notes it, and the unowned-entry check treats such a header as literal (#3).
- A header SCHEME that is itself a credential (`<token> ${NAME}`) is refused in `mcp.jsonc` and literal on import (Claude Code, OpenCode, Antigravity); Antigravity also treats credential-shaped header or variable names as literal, and corrects a non-boolean `disabled` (#3).
- A plain reference whose variable name is itself a credential (`${<token>}`) is not a reference: it is masked, refused on owned Claude Code entries and in `mcp.jsonc`; `server_secret_problems` applies the same name checks to every header shape (#3).
- Codex: an invalid `env_vars` entry, a non-table `env_http_headers`, a header variable that is not a valid name, or a non-string `bearer_token_env_var` is never imported and gets a note; a non-boolean `enabled` and non-list `args`/`env_vars` are compared as they are (Claude Code and Antigravity also keep bad `args`) (#3).
- Masking: a reference whose variable name is itself a credential (`${<token>}`, `{env:<token>}`, `$<token>`, `%<token>%`) has that name masked anywhere in a text, so it is refused in the source and never shown in a plan; an import note never carries a rejected value (Codex names a rejected `env_vars` entry by position) (#3).
- Codex: an `env_vars` item the reader skips (a `source = "remote"` entry, a malformed item) gets a note, and an owned server that holds one is a `Conflict` on change, so the item is never lost; Antigravity: an edit that a key written twice would defeat fails and leaves the file unchanged, as in OpenCode (#3).
- Masking: a credential-shaped name padded with spaces, a bare `$<token>` right after a word, and a fallback whose quoted part holds a brace are all masked; an owned Codex server whose `env_vars` hold an item all-agents cannot keep (a remote variable) is a `Conflict` on change instead of losing it; a position-named import note (`env_vars[2]`) asks to check that entry (#3).
- Names that are credentials (padded too) are shown as `***` everywhere: Conflict reasons, error messages, import notes and JSON keys in a rendered plan (`mask_name`) (#3).
- A server NAME that is itself a credential is refused in `mcp.jsonc` (without showing it) and never imported by `init`; Codex treats an `env_vars` name that is not valid as an item it cannot keep (a `Conflict` on change); a quoted part of a fallback never closes it (a `\"` inside double quotes does not end the quote), and may span lines only when the fallback then closes, so a stray apostrophe never hides the lines after it (#3).
- Codex: an unowned server whose `env_vars` hold a name that was not imported is a `Conflict`; a rendered plan masks `Authorization`/`Cookie` values and numbers under secret names in JSON arguments; `McpServer` errors mask credential-shaped names (#3).
- Claude Code: a number or a structure under a credential key (`access_token`, `cookie`, ...) makes an owned entry a `Conflict`; a rendered plan masks such values and a server name that is itself a credential; Codex: an unowned server with a local `env_vars` table whose name was not imported is a `Conflict` (#3).
- Plans: a JSON argument is masked and checked field by field (a URL inside it no longer causes a false secret refusal, and a broken pattern match can no longer expose its fields); a number after a secret flag (`--api-key 12345`) is masked and refused on owned Claude Code entries; each plan entry is masked on its own, so a stray quote never hides the entries after it (#3).
- A JSON document passed as one argument (`{"api_key": "..."}`) is masked field by field everywhere (`mask_args`, source checks, Claude Code's owned-entry check, plans); when one Claude Code command of a plan holds a secret, every command of that tool and kind is held back (a replacement is a remove plus an add), and a new Claude Code entry with a secret-looking value is a `Conflict` before anything is removed (#3).
- Masking JSON: `<scheme> <reference>` counts as a reference only inside `headers` (one space, a valid non-credential scheme, no line break), so `literal ${VAR}` under a secret key is masked and refused; anything right after a secret flag in any list (a string, number or structure) is masked; an empty value under a secret key is not taken for a secret (#3).
- Masking: a JSON argument with a key written twice is masked whole and refused (`loads_strict`); a value starting with `-` right after a secret flag (`--token -123456`) is masked unless it looks like a flag; an `env` value that is a JSON document holding a secret looks secret, so all four adapters drop and note it on import (#3).
- A parsed JSON document is judged only field by field (text patterns no longer run across its delimiters, so a URL next to an `@` is not a false secret); `authorization` and `cookie` names hold secrets for every check (env values included); a held-back Claude Code replacement is one conflict keyed by its server, with the direct reason kept over the "not run" one (#3).
- Masking: `--cookie`/`--authorization` flags and `cookie=` assignments hold secrets; only exactly `-x` or `--name` after a secret flag counts as a flag; a JSON argument the parser cannot inspect (a huge number, deep nesting) is masked whole; `status --json` and an engine refusal mask credential-shaped item names, and held-back commands are de-duplicated by the real item, not its masked name (#3).
- Masking: a value inside a string opened before its name (`"token=${T}" "next"`, `{"a": "Bearer ${T}", ...}`) ends at that string's closing quote, and the text after it is searched again, so a clean JSON line or shell line is never swallowed; a plain `{env:NAME}`/`{{NAME}}` reference after `name=` or a secret `--flag=` is kept; the refusal messages of Codex, OpenCode and Claude Code show variable, header and scheme names through `mask_name` (#3).
- Masking: the flag name of `--flag=<json>` is masked too when it is a misfiled token; a quoted part of a bare value that has its own closing quote is masked whole, also when it starts with a space (`abc" tail"`); a JSON `pwd` field is a secret field (the shell's `PWD` under `env` is not) (#3).
- Masking: JSON attached to a flag (`--config={...}`) is judged field by field like a JSON argument, and masked whole after a secret flag; a quoted part inside a bare value (`abc"my secret"`) is masked to its closing quote; `X-Auth-Key:`/`Auth-Key:` are credential headers; masking an unclosed value that ends in a backslash keeps a CRLF line end (#3).
- OpenCode reads a `timeout.startup` written as a whole-number float (`45000.0`) as its seconds, like Codex, and keeps it as written (it is the same integer to OpenCode's schema, so an adopted server shows no drift); the post-edit checks of OpenCode, Codex and Antigravity (and the Claude Code variable-name message) show a server or variable name through `mask_name` (#3).
- Masking: a closing quote ends a value only when the value really ends there (a space, punctuation or the end of the line); text glued right after it (`token="${T}"tail`, `-H 'X-Api-Key: 'tail`) keeps the whole value masked, and a quote inside a bare value (`token=abc"def`) no longer ends it (#3).
- `status --json` masks every string before serialising, so masking can never cut into the JSON (a name such as `demo-cookie:` produced invalid JSON); `auth.key`/`auth_key`/`auth-key` are secret names for flags, JSON keys and env keys; an unclosed quoted value that ends in a backslash is still masked (#3).
- Masking: a credential header written as text is masked whole to the end of its line (or to the quote that encloses the argument, as in `-H 'Cookie: ...'`) unless the whole value is a reference, so text after a quoted part never stays visible; a quoted value after `Bearer`/`Basic` or a secret-sounding `name=` is judged inside its quotes; dotted secret flags (`--api.key`, `--auth.token`) are secret flags (#3).
- Masking: a quoted credential header value (`Authorization: "<literal>"`) is masked inside its quotes, so it is refused in the source and never reaches a command or the journal; an import note marks a hidden (credential-shaped) server from its raw name, so a server really named `***` keeps its notes and is not adopted (#3).
- Masking: a credential header written as text (`Authorization:`, `Proxy-Authorization:`, `Cookie:`, API-key headers) is masked whole, to the end of the line or quote, unless it is a plain reference alone or after a scheme (`Token ${NAME}`), so `Authorization: Token <literal>` and `Cookie: sid=<literal>` are masked and refused; a `--name_with_underscore` flag after a secret flag stays a flag, so the value after it is masked; `status` shows a pending item's name through `mask_name`, one item per original name; a Claude Code entry nested too deep to inspect is refused instead of crashing the plan; Claude Code command descriptions never carry a credential-shaped server name (#3).
- An import note never carries a credential-shaped server name raw (masked like the field name); `status --json` keeps one conflict item per conflict, so two names that mask alike stay two items; a held-back command's direct secret reason replaces the conflict of its own server only, not an earlier one with the same masked name (#3).
- Claude Code: a clean JSON value in `env` or `args` is no longer refused by text patterns that ran across its delimiters (the owned-entry check judges JSON field by field, like every other check) (#3).
- JSONC editor: removing a member keeps a `/* ... */` comment that starts on the previous member's line and spans lines whole (#3).
- A CLI step that exited non-zero, raised, or was left planned is no longer taken as having changed nothing: recovery stops and asks to stop the child process, inspect the tool and restore its state, then `all-agents undo --recover OP_ID --force` marks the step handled without running its inverse (#7).
- Manual CLI recovery records in the journal that an inverse has started before running it; if the inverse fails or the process stops, recovery stops with that inverse pending inspection instead of rerunning it (#7).
- Secret detection: a value that already reads `***` (`--token ***`, `${NAME:-***}`) still counts as a secret (#5).
- Masking: escaped or glued value parts and a credential header with a space inside one argument are masked to the end of the value, and the arguments next to it stay visible (#5).

## [0.1.0] - 2026-11-10

### Added
- Core CLI commands: `init`, `sync`, `status`, and `undo`.
- Tool adapters for Claude Code, Codex, OpenCode, and Antigravity.
- Unified reversible engine with atomic writes, pre-write backups, and unified journal.
- Real tool verification reports in `docs/verification/` for Windows, Linux (WSL), and macOS CI.
- Automated documentation integrity tests (`test_docs_readme.py`, `test_docs_support_table.py`, `test_docs_security.py`, `test_docs_github_metadata.py`).
- Security policy and vulnerability disclosure process in `SECURITY.md`.
- Automated GitHub Actions release workflow with PyPI Trusted Publishing (OIDC).
