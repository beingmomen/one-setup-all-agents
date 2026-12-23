# Session-start host surface verification

Current CLI verdicts are in [Guest CLI results (2026-12-22)](#guest-cli-results-2026-12-22). Desktop verdicts (H1.5–H1.8) are in [Guest Desktop results (2026-12-22)](#guest-desktop-results-2026-12-22): the startup notice failed in Claude Desktop and was verified in Codex, OpenCode, and Antigravity Desktop. Smart App Control was tested in its On state (H5.4) in [Smart App Control enforcement (2026-12-23)](#smart-app-control-enforcement-2026-12-23). A possible Claude Desktop notice was tried in the [`UserPromptSubmit` spike (2026-12-23)](#claude-desktop-userpromptsubmit-spike-2026-12-23), and H5.1 and H8.3 have [follow-up checks (2026-12-23)](#follow-up-host-checks-2026-12-23). Earlier sections are kept as the record of each run.

Tested on Windows build 10.0.26300 with Python 3.14.10 on 2026-12-04.
CLI versions are listed in H1. H1.6 lists the Codex Desktop Appx package `OpenAI.Codex` (26.1123.13983.0). The inventory also reported the separate primary runtime package `OpenAI.CodexPrimaryRuntime.v26-1201-1055-0` (26.1201.1055.0).
Smart App Control (SAC) was Off (`VerifiedAndReputablePolicyState=0`).
Safety level — L2 disposable-home probes attempted; strict isolation verification failed. L3 manual Desktop GUI checks were pending on that date.

The app venv used a wheel built from a temporary copy of the checkout. The separate tools venv installed uv 0.13.12 and pipx 1.19.2. Both venvs used the scrubbed child environment and `<root>/work` as working directory. The default system temp directory was under `<home>`, so the disposable temp base was moved outside the profile and checkout. All created roots were removed. Both temp bases had zero `osaa-m0-*` leftovers after each run.

The metadata-only sentinel compared path, nanosecond mtime, and size and skipped traversal through reparse points. The main run recorded 19 changed, 1 added, and 0 removed entries. The Claude/Codex follow-up recorded 5 changed, 0 added, and 1 removed entry. The Codex skills retry recorded 5 changed, 0 added, and 1 removed entry under the Claude and Codex roots. The runtime-only rerun, with no host CLI launches, recorded 7 changed, 0 added, and 0 removed entries under those same roots. These diffs cannot attribute writes to a specific process or rule out reads. The required zero-diff assertion failed; do not use these observations as host isolation sign-off.

## Summary matrix

| Id | Check | Tool / Surface | Version | Mode | Command / Setup (masked) | Expected | Observed | Verdict | Date |
|---|---|---|---|---|---|---|---|---|---|
| H1.1 | User-only startup notice | Claude Code | 2.1.336 | Terminal | Isolated `--version`, then help where guard passed | TTY notice with nonce absent from model context | `--help` lists hook diagnostics and `-p`. The [hook reference](https://code.claude.com/docs/en/hooks#sessionstart) documents `SessionStart`. The first version check had zero diff. A repeat changed one sentinel entry, so the hook fixture was withheld. | unverified (isolation guard changed; needs auth for model context); superseded, see [2026-12-22](#guest-cli-results-2026-12-22) | 2026-12-04 |
| H1.2 | User-only startup notice | Codex | 0.174.0 | Terminal | Isolated `--version`, then help where guard passed | TTY notice with nonce absent from model context | `--help` lists hook trust and `exec`. The [hook reference](https://learn.chatgpt.com/docs/hooks) documents `SessionStart`. The version guard had zero diff. A later read-only app-server run had a nonzero sentinel diff. | unverified (isolation not established; needs auth for model context); superseded, see [2026-12-22](#guest-cli-results-2026-12-22) | 2026-12-04 |
| H1.3 | User-only startup notice | OpenCode | 2.2.7 | Terminal | Isolated `--version`, then help where guard passed | TTY notice with nonce absent from model context | The [plugin reference](https://opencode.ai/docs/plugins/) documents local plugin loading. The version check changed two sentinel entries. The plugin and shim were skipped. | unverified (version guard failed; cause unconfirmed); superseded, see [2026-12-22](#guest-cli-results-2026-12-22) | 2026-12-04 |
| H1.4 | User-only startup notice | Antigravity CLI | 1.5.22 | Terminal | Isolated `--version`, then help where guard passed | TTY notice with nonce absent from model context | The [hook reference](https://antigravity.google/docs/hooks?tab=cli) documents `SessionStart`. The version check changed one sentinel entry. No hook or model run followed. | unverified (version guard failed; cause unconfirmed); superseded, see [2026-12-22](#guest-cli-results-2026-12-22) | 2026-12-04 |
| H1.5 | User-only startup notice | Claude Desktop | — | Desktop | Read-only Appx and uninstall inventory | GUI notice with nonce absent from model context | Absent from Appx and uninstall inventory | unverified (not installed); superseded, failed on [2026-12-22](#guest-desktop-results-2026-12-22) | 2026-12-04 |
| H1.6 | User-only startup notice | Codex Desktop | 26.1123.13983.0 | Desktop | Read-only Appx and uninstall inventory | GUI notice with nonce absent from model context | `OpenAI.Codex` Appx package present. The separate primary runtime package is noted above. Known-folder redirection was not established. | unverified (manual GUI pending); superseded, see [2026-12-22](#guest-desktop-results-2026-12-22) | 2026-12-04 |
| H1.7 | User-only startup notice | OpenCode Desktop | 2.0.29 | Desktop | Read-only Appx and uninstall inventory | GUI notice with nonce absent from model context | Uninstall entry present. Known-folder redirection was not established. | unverified (manual GUI pending); superseded, see [2026-12-22](#guest-desktop-results-2026-12-22) | 2026-12-04 |
| H1.8 | User-only startup notice | Antigravity Desktop | — | Desktop | Read-only Appx and uninstall inventory | GUI notice with nonce absent from model context | No matching Appx or uninstall entry. Exact binary version and known-folder redirection were not established. | unverified (not installed); superseded, see [2026-12-22](#guest-desktop-results-2026-12-22) | 2026-12-04 |
| H2.1 | Headless and subagent silence | Claude Code | 2.1.336 | CLI | Headless and subagent session hooks | No notice for either session type | No model session or transcript sampled. The matching API-key environment variable was absent. | unverified (needs auth); superseded, see [2026-12-22](#guest-cli-results-2026-12-22) | 2026-12-04 |
| H2.2 | Headless and subagent silence | Codex | 0.174.0 | CLI | Headless and subagent session hooks | No notice for either session type | No model session or transcript sampled. The matching API-key environment variable was absent. | unverified (needs auth); superseded, see [2026-12-22](#guest-cli-results-2026-12-22) | 2026-12-04 |
| H2.3 | Headless and subagent silence | OpenCode | 2.2.7 | CLI | Headless and subagent session hooks | No notice for either session type | Skipped after nonzero version-guard diff. No transcript sampled. | unverified (isolation guard failed); superseded, see [2026-12-22](#guest-cli-results-2026-12-22) | 2026-12-04 |
| H2.4 | Headless and subagent silence | Antigravity CLI | 1.5.22 | CLI | Headless and subagent session hooks | No notice for either session type | Skipped after nonzero version-guard diff. No transcript sampled. | unverified (isolation guard failed); superseded, see [2026-12-22](#guest-cli-results-2026-12-22) | 2026-12-04 |
| H3.1 | Exit-0 empty output | All four hosts | See H1 | CLI | Startup hook exits 0 with empty streams | Host reports zero hook errors | No eligible host hook run after isolation checks. | unverified (host hook execution not isolated); superseded, see [2026-12-22](#guest-cli-results-2026-12-22) | 2026-12-04 |
| H3.2 | Timeout enforcement | All four hosts | See H1 | CLI | 5 s hook with `timeout=2` and `timeout=2000` | Determine unit and verify enforcement | No host timing comparison ran. | unverified (host hook execution not isolated); superseded, see [2026-12-22](#guest-cli-results-2026-12-22) | 2026-12-04 |
| H3.3 | Post-start watchdog | Python | 3.14.10 | Isolated process | `threading.Timer(1, os._exit, args=(0,))` and 5 s main thread sleep | Exit 0 near 1 s with empty streams | Exit 0 in 1,038 ms; both streams empty. | verified | 2026-12-04 |
| H3.4 | Single-adapter read latency | Claude Code adapter | 0.1.2 | Isolated process | `<root>/app-venv/Scripts/python.exe -I -B` | Warm p95 ≤300 ms; cold p95 ≤1,000 ms | Warm p95 348.6 ms (N=30); fresh-home p95 206.4 ms (N=20, OS file caches unflushed). | failed (warm p95 exceeded target; cold unverified, OS cache unflushed) | 2026-12-04 |
| H4.1 | Baked overrides and shell inheritance | Claude Code | 2.1.336 | CLI | Scrub `M0_SHELL`; pass baked `--config-dir`, `--state-dir`, `--env` | Hook records intact arguments without inherited sentinel | No hook argument capture. | unverified (host hook execution not isolated); superseded, see [2026-12-22](#guest-cli-results-2026-12-22) | 2026-12-04 |
| H4.2 | Baked overrides and shell inheritance | Codex | 0.174.0 | CLI | Scrub `M0_SHELL`; pass baked `--config-dir`, `--state-dir`, `--env` | Hook records intact arguments without inherited sentinel | No hook argument capture. | unverified (host hook execution not isolated); superseded, see [2026-12-22](#guest-cli-results-2026-12-22) | 2026-12-04 |
| H4.3 | Baked overrides and shell inheritance | OpenCode | 2.2.7 | CLI | Scrub `M0_SHELL`; pass baked `--config-dir`, `--state-dir`, `--env` | Hook records intact arguments without inherited sentinel | No hook argument capture. OpenCode launcher quoting was not exercised. | unverified (host hook execution not isolated); superseded, see [2026-12-22](#guest-cli-results-2026-12-22) | 2026-12-04 |
| H4.4 | Baked overrides and shell inheritance | Antigravity CLI | 1.5.22 | CLI | Scrub `M0_SHELL`; pass baked `--config-dir`, `--state-dir`, `--env` | Hook records intact arguments without inherited sentinel | No hook argument capture. | unverified (host hook execution not isolated); superseded, see [2026-12-22](#guest-cli-results-2026-12-22) | 2026-12-04 |
| H5.1 | NTFS state DACL | `fsops.ensure_private_dir` | 0.1.2 | Non-profile NTFS | Create `<state_dir>` under `<root>/osaa`; compare `Get-Acl` and `icacls` | ACEs limited to `<owner-sid>`, `SYSTEM`, `Administrators` | Three inherited Allow/FullControl ACEs for `SYSTEM`, `Administrators`, and `<other-sid>`; all propagate to files and folders. `<other-sid>` differs from `<owner-sid>`. Both tools reported three entries. | failed (extra inherited full-control ACE); also seen at the default location, see [2026-12-23](#follow-up-host-checks-2026-12-23) | 2026-12-04 |
| H5.2 | Authenticode inventory | Python / all-agents / uvx | 3.14.10 / 0.1.2 / 0.13.12 | Read-only | `Get-AuthenticodeSignature` | Record status and signer | `<python>` Valid (Python Software Foundation); sandbox `all-agents.exe` NotSigned; sandbox `uvx.exe` Valid (OpenAI OpCo, LLC). | verified | 2026-12-04 |
| H5.3 | Code Integrity query | Windows Code Integrity | 10.0.26300 | Read-only | Query Operational log for 3077 or 3033 | Determine query feasibility | Query exited 0 and returned a matching entry. The entry was not attributed to the sandbox probes. | verified | 2026-12-04 |
| H5.4 | Live SAC enforcement | Python / all-agents / interactive uvx | See H5.2 | SAC On | Run launcher test under SAC On | Observe allow or block | Registry `VerifiedAndReputablePolicyState=0` (Off). | unverified (SAC off); superseded, see [2026-12-23](#smart-app-control-enforcement-2026-12-23) | 2026-12-04 |
| H6.1 | Import isolation | venv | Python 3.14.10 | Isolated process | Import `json` and `one_setup_all_agents` with raising `<root>/work/json.py` present | At least one flag set imports package and bypasses planted module | `-I -B` exit 0; `-B -E -P` exit 0. The planted module did not execute. | verified | 2026-12-04 |
| H6.2 | Import isolation | pipx | Python 3.14.10 | Isolated process | Import `json` and `one_setup_all_agents` with raising `<root>/work/json.py` present | At least one flag set imports package and bypasses planted module | `-I -B` exit 0; `-B -E -P` exit 0. The planted module did not execute. | verified | 2026-12-04 |
| H6.3 | Import isolation | pip --user regular | Python 3.14.10 | Isolated process | Import `json` and `one_setup_all_agents` with raising `<root>/work/json.py` present | At least one flag set imports package and bypasses planted module | `-I -B` exit 1, package absent from import path; `-B -E -P` exit 0. The planted module did not execute. | verified | 2026-12-04 |
| H6.4 | Import isolation | pip --user editable | Python 3.14.10 | Isolated process | Import `json` and `one_setup_all_agents` with raising `<root>/work/json.py` present | At least one flag set imports package and bypasses planted module | `-I -B` exit 1, package absent from import path; `-B -E -P` exit 0. The planted module did not execute. | verified | 2026-12-04 |
| H6.5 | Ephemeral interpreter refusal fixture | uvx | 0.13.12 | Local wheel | Run a resolved-path cache/temp check via `uvx --from <wheel> python` | Reject ephemeral and accept permanent control | `<root>/uv/cache/archive-v0/<id>/Scripts/python.exe` returned refusal code 42; app venv control returned 0. A local fixture implemented the check. | verified | 2026-12-04 |
| H6.6 | Registry-sourced ephemeral layout | uvx | 0.13.12 | PyPI | Resolve the package from the index | Observe published install layout | The ephemeral probe used the local checkout wheel. | unverified (index package launch not run); superseded, see [2026-12-22](#guest-cli-results-2026-12-22) | 2026-12-04 |
| H7.1 | Shared-skill disable switch | Codex | 0.174.0 | Local app server | `skills/list` before and after `[[skills.config]]` with `enabled = false` for `<root>/home/.agents/skills/demo-skill/SKILL.md` | Discover fixture in baseline and suppress it after disabling | Both RPCs succeeded and listed 37 skills from outside `<root>`. The only skill under `<root>` was `demo-skill`, which was absent from both responses. The probe recorded only the skill count (37) and the absence of `demo-skill`. The individual skill paths and path categories were unrecorded, leaving the source outside `<root>` unknown. Baseline discovery could not be established. A clean check requires a disposable Windows account or VM. | unverified (baseline fixture absent; needs auth for model confirmation); superseded, see [2026-12-22](#guest-cli-results-2026-12-22) | 2026-12-04 |
| H7.2 | Shared-skill discovery | OpenCode | 2.2.7 | CLI | Same shared fixture | Still discovers `demo-skill` | Skipped after nonzero version-guard diff. | unverified (isolation guard failed); superseded, see [2026-12-22](#guest-cli-results-2026-12-22) | 2026-12-04 |
| H8.1 | Startup consent dialog | Four Desktop hosts | See H1 | Docs/schema audit | Inspect startup output and approval contracts | Documented host-owned modal callable from session-start hook | No startup modal found in the references linked below. Tool-call approval is a distinct documented event in some hosts. | failed (no documented surface) | 2026-12-04 |
| H8.2 | Dangling junction description | `backup.describe` | 0.1.2 | NTFS | Create junction, delete `<root>/work/target`, then `os.lstat` and `backup.describe` | Preserve directory bit, reparse tag, and target | Directory bit set; tag `0xA0000003`; `dir_link` / `junction` points to `<root>/work/target`; target absent. | verified | 2026-12-04 |
| H8.3 | Dangling junction recreation | `_winapi.CreateJunction` | Python 3.14.10 | NTFS | Remove junction and recreate while target remains absent | Restore same tag and target | `_winapi.CreateJunction` returned Windows error 2 (`The system cannot find the file specified`) in both the main probe run and the runtime-only rerun while `<root>/work/target` was absent; no recreated tag or target to compare. | failed (creation requires an existing target in this probe); another method worked outside the product, see [2026-12-23](#follow-up-host-checks-2026-12-23) | 2026-12-04 |

The non-profile NTFS test setup supplied the sandbox root with a protected DACL containing explicit Allow/FullControl entries for `<other-sid>`, `SYSTEM`, and `Administrators`. Because `fsops.ensure_private_dir` does not set a Windows ACL, `<state_dir>` inherited all three entries, including FullControl for `<other-sid>`. Inheritance was enabled on `<state_dir>`, and each ACE carried container and object inheritance with no propagation restrictions.

The `--user` tests unset `PYTHONNOUSERSITE` and confirmed `python -B -E -P -m site --user-site` resolved under the sandbox's roaming app data before installation. `PYTHONUSERBASE` was absent. The editable source lived under `<root>`.

The startup consent audit checked the [Claude hook event and output reference](https://code.claude.com/docs/en/hooks), the [Codex hook output contract](https://learn.chatgpt.com/docs/hooks), the [OpenCode plugin surface](https://opencode.ai/docs/plugins/), and the [Antigravity hook decision contract](https://antigravity.google/docs/hooks?tab=ide). Antigravity documents `force_ask` as a `PreToolUse` approval mechanism. The cited startup output contracts lack a modal trigger.

## Latency and timeout measurements

| Probe | N | p50 (ms) | p95 (ms) | Max (ms) | Timeout unit / criterion | Verdict |
|---|---:|---:|---:|---:|---|---|
| Warm adapter read | 30 | 213.8 | 348.6 | 406.3 | p95 ≤300 ms | failed |
| Cold adapter read | 20 | 157.6 | 206.4 | 214.2 | p95 ≤1,000 ms | unverified (OS cache unflushed; fresh-home p95 206.4 ms) |
| Python watchdog | 1 | 1,038 | 1,038 | 1,038 | 1,000 ms timer; exit 0, empty stdout and stderr | verified |
| Claude Code, Codex, OpenCode, Antigravity host hook | 0 | — | — | — | Runtime units and enforcement undetermined for 2 vs. 2000 | unverified (host hook execution not isolated); superseded, see [2026-12-22](#guest-cli-results-2026-12-22) |

Each sample times a new process from launch through exit. It imports the Claude Code adapter and reads a populated `CLAUDE.md` and an empty MCP object through `read_instructions` and `read_mcp`. The warm batch reused one home and ran first (p50 213.8 ms, p95 348.6 ms, max 406.3 ms, N=30). The subsequent batch created a fresh home for each sample (p50 157.6 ms, p95 206.4 ms, max 214.2 ms, N=20). The sandbox venv started with zero `.pyc` files, and `-B` blocked bytecode writes, so the warm runs had no bytecode advantage. The probe had no administrative cache-flush step. Launch, antivirus, and OS scheduling outliers affected the warm batch, and the fresh-home batch benefited from OS and antivirus caches warmed by the earlier runs. These conditions make the batches unsuitable for a cold-versus-warm comparison. Existing base Python caches were outside the venv and were not changed. For sorted 1-indexed samples, the nearest-rank percentile is at `ceil(N × p)`. The maximum is the last sample. Timing includes process-launch overhead.

## Manual Desktop GUI verification steps

No Desktop row is pending. All four apps were checked in the guest on [2026-12-22](#guest-desktop-results-2026-12-22). Use these steps to repeat a check, for example on a newer app version, and record the version first. Change the steps as follows:

- **Isolation (steps 1 and 3):** the guest verdicts do not rest on the zero-diff condition. With redirected directories, OpenCode Desktop 2.4.5 still wrote to its folder under `%APPDATA%`, its updater cache, and `<home>/.local/state/opencode/service.json`, because it ignored `XDG_STATE_HOME`. Codex Desktop honored `CODEX_HOME` but also wrote to its package folder under `%LOCALAPPDATA%/Packages`. Use a disposable guest as the boundary instead.
- **Shell sentinel (steps 2 and 3):** launch the app through Explorer. An app started from a shell passes that shell's environment to its hooks, so a sentinel seen after a shell launch is not a failure.
- **Claude Desktop (step 2):** use the Code tab with the Local environment and send a prompt. If you open a folder, answer "Trust this workspace?" first. The hook does not run on the empty new-session screen or in the Chat tab.
- **Codex Desktop (step 2):** trust the hook in Settings > Hooks, send a prompt, and look for the notice after the turn ends. If it is missing, open "Hook stats" in the reply's "..." menu to check for a failed hook, and try a second chat.
- **OpenCode Desktop (step 2):** look for the notice at startup, before sending a prompt. On 2.6.7, choose Enable in the plugin prompt first.
- **Antigravity Desktop (step 2):** send a prompt and look for a line labelled "Error" above the reply.

Start the scrubbed sandbox environment from an empty environment. Copy only `SystemRoot`, `WINDIR`, `COMSPEC`, `PATHEXT`, `PATH` (strip real-profile entries), `SystemDrive`, `ProgramData`, `ProgramFiles`, `ProgramFiles(x86)`, `ProgramW6432`, `CommonProgramFiles`, `CommonProgramFiles(x86)`, `OS`, `PROCESSOR_ARCHITECTURE`, `NUMBER_OF_PROCESSORS`, `PUBLIC`, and `ALLUSERSPROFILE`. Then apply `<root>` overrides for `USERPROFILE`, `HOME`, `HOMEDRIVE`, `HOMEPATH`, `APPDATA`, `LOCALAPPDATA`, `XDG_CONFIG_HOME`, `XDG_STATE_HOME`, `XDG_DATA_HOME`, `XDG_CACHE_HOME`, `TEMP`, `TMP`, `CLAUDE_CONFIG_DIR`, `CODEX_HOME`, `OPENCODE_CONFIG_DIR`, `GEMINI_CLI_HOME`, `ALL_AGENTS_CONFIG_DIR`, and `ALL_AGENTS_STATE_DIR`. Assert that no non-auth variable value contains the real profile path.

For the metadata-only profile sentinel, compare paths, nanosecond mtimes, and sizes without traversing reparse points. Before applying any sandbox overrides, resolve and save the absolute paths from the original account environment: `USERPROFILE` as `<orig-home>`, `APPDATA` as `<orig-appdata>`, and `LOCALAPPDATA` as `<orig-localappdata>`. Cover `<orig-home>/.claude*`, `<orig-home>/.codex`, `<orig-home>/.agents`, `<orig-home>/.config/opencode`, `<orig-home>/.gemini`, `<orig-appdata>/one-setup-all-agents`, and `<orig-localappdata>/one-setup-all-agents`. Also cover the tested Desktop app's own data directories under `<orig-appdata>` and `<orig-localappdata>` (for example, OpenCode, Claude, or Antigravity app-data folders), and its package data root at `<orig-localappdata>/Packages/<package-family>` for MSIX/Appx packages (such as `OpenAI.Codex_*`). Always use the saved paths for these roots. Never expand `%APPDATA%` or `%LOCALAPPDATA%` after overriding them.

1. In a disposable Windows account or VM, first resolve and save the original absolute profile and app-data paths and capture the sentinel baseline. Then set the scrubbed sandbox environment and launch the exact app binary with `<root>/work` as cwd. After launch and before registering any hook, inspect the config and state directories under `<root>` and check the app's settings or diagnostics path, or its open file handles, to verify that config writes land under `<root>`. Re-check the profile sentinel against the baseline using the saved original absolute paths. If the sentinel changed or the binary bypassed overrides, stop before registering any hook and record the observed path category.
2. Add the startup hook only in the sandbox. Open a new session, record whether the nonce is visible, inspect sandbox transcripts for model-context injection, and check the hook log for baked arguments with the shell sentinel absent.
3. Close the app, compare the final profile sentinel against the baseline using the saved original absolute paths, and remove the sandbox. Mark a Desktop row verified only when all required checks pass: zero final sentinel diffs, a visible GUI notice, sandbox transcripts confirming the nonce stayed absent from model context, and intact baked arguments with the shell sentinel absent in the hook log. Record any sentinel diff as an isolation failure, mark a hidden or model-injected notice or a hook-log argument/sentinel mismatch as failed, and leave the row unverified if transcripts or logs cannot be inspected.

## Downstream decision gates

- **#21 — tested with SAC On, block not reproduced.** Enforcement was real in the guest, and neither the unsigned launchers nor `uvx` were blocked ([2026-12-23](#smart-app-control-enforcement-2026-12-23)). SAC decisions vary, so this does not prove that the launchers are always allowed. Keep `python -m one_setup_all_agents` as the documented fallback and as the hook command. A `uvx` note can say that it ran in this test, not that SAC always allows it. Authenticode facts for the first host are in H5.2. Closing #21 is a maintainer decision.
- **#16 — failed M0 assumptions.** Harden the Windows `<state_dir>` DACL in `fsops.ensure_private_dir` ([fsops.py](../../src/one_setup_all_agents/engine/fsops.py)) to restrict access to `<owner-sid>`, `SYSTEM`, and `Administrators` (H5.1). The extra access also exists at the default location on a PC with Codex installed ([2026-12-23](#follow-up-host-checks-2026-12-23)). Before #16 closes, prove absent-target junction restoration in `backup.restore` ([backup.py](../../src/one_setup_all_agents/engine/backup.py)) (for example via `FSCTL_SET_REPARSE_POINT`) so every destructive junction operation (removal or replacement, owned or unowned) stays reversible even if a live target disappears before `undo`, because `backup.restore` calls `_winapi.CreateJunction`, which returns Windows error 2 when the target is absent (H8.2, H8.3). A test outside the product recreated dangling junctions with `FSCTL_SET_REPARSE_POINT` ([2026-12-23](#follow-up-host-checks-2026-12-23)), but `backup.restore` does not use it, so H8.3 stays failed. Until absent-target restoration is proven in `backup.restore`, block destructive junction operations (dangling, unowned, and owned) in #16 rather than shipping a non-reversible `undo` exception. Use terminal handoff for startup consent because H8.1 found no documented host-owned startup consent modal.
- **#18 — Codex gate met (local evidence).** In the guest, Codex 0.174.0 honored `[[skills.config]]` with `enabled = false` for a skill in the shared home-level `~/.agents/skills`, and OpenCode 2.2.7 still listed that skill ([2026-12-22](#guest-cli-results-2026-12-22)). This meets the #14 condition for the Codex integration in #18. Keep the `"ineffective: folder shared with <tools>"` fallback for tools without a verified per-skill switch; this report tested only the Codex one.
- **#19 — Claude Desktop failed, so M5 is held for a maintainer decision.** All four Terminal surfaces passed in the guest ([2026-12-22](#guest-cli-results-2026-12-22)). On Desktop, Codex (H1.6), OpenCode (H1.7), and Antigravity (H1.8) passed, and Claude (H1.5) showed no startup notice ([2026-12-22](#guest-desktop-results-2026-12-22)). The app hides the notice: its bundled Claude Code shows it in a terminal. Ticket #14 says that if any required host pair fails, the cross-tool hook release (M5) is held for a maintainer decision instead of shipping for some tools only. Claude Desktop does show a notice sent from `UserPromptSubmit`, as a collapsed row, but the once-per-session rule that was tested live failed ([2026-12-23](#claude-desktop-userpromptsubmit-spike-2026-12-23)). `UserPromptSubmit` is therefore an unproven candidate, neither accepted nor rejected.

| Tool | Terminal | Desktop | Release disposition |
|---|---|---|---|
| Claude Code | verified (live, at startup) | failed (H1.5, live; hook runs but no startup notice is shown) | Pair failed; M5 held for maintainer decision |
| Codex | verified (live and mock, after the first prompt) | verified (live, after the first turn, trusted hook only) | Pair passed; held with M5 |
| OpenCode | verified (live and mock, at startup) | verified (live, at startup; `.cjs` plugin on 2.4.5, enabled `plugin.toml` plugin on 2.6.7) | Pair passed; held with M5 |
| Antigravity | verified (live, after the first prompt) | verified (live, after the first prompt, labelled "Error") | Pair passed; held with M5 |

## Disposable Hyper-V guest follow-up (2026-12-07)

The CLI hook and skill verdicts in this section are superseded by [Guest CLI results (2026-12-22)](#guest-cli-results-2026-12-22), and its Desktop status by [Guest Desktop results (2026-12-22)](#guest-desktop-results-2026-12-22). The latency results still stand. The guest was in Evaluation mode for this follow-up, and SAC On was tested on [2026-12-23](#smart-app-control-enforcement-2026-12-23).

The guest ran Windows 10.0.26300 with Python 3.14.10. The `M0-Clean-OOBE` checkpoint followed DVD removal, and `M0-Authed` preceded the probes. The signed portable Claude Code 2.1.337, Codex 0.174.0, and OpenCode 2.2.7 binaries matched the hashes recorded on the host. Antigravity CLI 1.5.25 was installed in the guest. The guest inventory found no matching Desktop packages for the four tools, so H1.5–H1.8 remained pending in this follow-up.

All four scrubbed `--version` checks exited 0. The original guest profile sentinel recorded 0 added, 0 removed, and 0 changed entries before the live phase. The first OAuth attempt stopped before live probes because PowerShell Direct supplied `TEMP` and `TMP` outside the guest profile. Redirecting both variables to guest local app data for that process allowed the retry to exit 0 with the same zero-diff pre-live sentinel. The separate post-OAuth sentinel reported 3,489 added, 5 removed, and 49 changed entries across eight monitored roots. The harness byte-verified restoration of the temporary hook configurations and removed its recovery manifest.

| Check | Claude Code | Codex | OpenCode | Antigravity CLI |
|---|---|---|---|---|
| H1.1–H1.4 Terminal notice | Unverified, no scoped TTY reply. | Unverified, no scoped TTY reply. | Unverified, no scoped TTY reply. | Unverified. TTY reply persisted with no nonce in the scoped transcript, but the notice was not visible. |
| H2.1–H2.4 Headless silence | Verified. Hook completed, with no nonce in captured output or the scoped reply transcript. | Unverified. Reply transcript captured, but hook completion was not observed. | Unverified. Model-visible fields in the V2 transcript were not established. | Verified. Hook completed, with no nonce in captured output or the scoped reply transcript. |
| H2.1–H2.4 Subagent silence | Unverified. Subagent hook ran, but the child transcript could not be attributed to the probe. | Unverified. | Unverified. | Unverified. |
| H3.1 Empty hook output | Observed. Hook completed and the CLI exited 0. | Unverified, no hook execution observed. | Unverified, no hook invocation observed. | Observed. Hook completed and the CLI exited 0. |
| H3.2 Five-second hook timeout | At `2` the hook started but did not finish. At `2000` it finished. Both CLI processes exited 0. | Unverified, no hook execution observed. | Unverified. The plugin has no host command timeout field. | Both hooks finished. Timeout units and enforcement remain unverified. |
| H4.1–H4.4 Baked arguments and shell inheritance | Verified. Baked arguments matched and the hook did not receive the seeded parent shell sentinel. | Unverified, no hook invocation observed. | Unverified, no hook invocation observed. | Verified. Baked arguments matched and the hook did not receive the seeded parent shell sentinel. |

For H7.1, the Codex baseline and disabled requests each returned six sandbox system skill entries. The shared fixture was absent from both, so disable behavior remains unverified. For H7.2, the OpenCode skill debug command exited 1 and the fixture was not observed. Shared-skill discovery remains unverified.

### Guest latency and Smart App Control

H3.4 used wheel 0.1.2 from commit `9455cf1ba610` with SHA-256 `4fadccaa47469d07eb97fc74c8bb03d117e32b369adee9fea3c0fd5dd61645ab`. The standby purge reported success for all 20 cold samples. Remoting disconnected during the benchmark, and the saved results were retrieved afterward. The latency probe recorded zero sentinel entries added, removed, or changed.

| Batch | N | p50 (ms) | p95 (ms) | Max (ms) | Result |
|---|---:|---:|---:|---:|---|
| Cold | 20 | 10,510.81 | 20,097.96 | 32,708.73 | Failed the 1,000 ms p95 threshold |
| Warm | 30 | 156.36 | 183.54 | 396.98 | Met the 300 ms p95 threshold |

These timings apply to this guest run. Smart App Control reported `VerifiedAndReputablePolicyState=2` (Evaluation), so this run did not test SAC On enforcement (H5.4). That test ran on [2026-12-23](#smart-app-control-enforcement-2026-12-23).

### Release gates after the guest run

- **#19 — M5 held for a maintainer decision.** The Terminal side of all four pairs was verified on [2026-12-22](#guest-cli-results-2026-12-22). On [2026-12-22](#guest-desktop-results-2026-12-22) the Desktop side was verified for Codex, OpenCode, and Antigravity, and failed for Claude.
- **#18 — Codex gate met on [2026-12-22](#guest-cli-results-2026-12-22).** Codex discovery and disable, and OpenCode discovery, were observed for both a repository skill and a shared home-level skill.
- **#21 — Not tested in this run.** The guest was in Evaluation mode. The SAC On test ran on [2026-12-23](#smart-app-control-enforcement-2026-12-23).
- **#16 and the other host checks outside this follow-up** were not revalidated in the guest.

## Guest CLI results (2026-12-22)

The same guest (Windows 10.0.26300) was cold-booted with 6 GB of memory. Versions: Claude Code 2.1.337, Codex 0.174.0, OpenCode 2.2.7, Antigravity CLI 1.6.2, and uvx 0.13.13. Antigravity updated itself from 1.5.25 that day, before the runs that produced its verdicts.

Evidence labels:

- **Live:** a real model reply through the guest's own sign-in.
- **Mock:** the real CLI in a signed-out sandbox, talking to a mock model on loopback.
- **Local:** no model reply involved.

### Verdicts

| Check | Claude Code | Codex | OpenCode | Antigravity CLI |
|---|---|---|---|---|
| H1.1–H1.4 Terminal notice | Verified, live. Shown at startup, before any prompt. | Verified, live and mock. Shown only after the first prompt. | Verified, live and mock. Shown at startup as a toast from a V2 TUI plugin. | Verified, live. Shown only after the first prompt, through `errorMessage`. |
| H2.1–H2.4 Headless silence | Verified, live. | Verified, live and mock. | Verified, live and mock. | Verified, live. |
| H2.1–H2.4 Subagent silence | Verified, live. | Verified, live. | Verified, live and mock. | Verified, live. |
| H3.1 Empty hook output | Verified, live. | Verified, mock. | Verified, mock. | Verified, live. |
| H3.2 Timeout unit | Seconds, live. | Seconds, mock. | No host timeout found. | Seconds, live, from the CLI log. The hook process was not stopped. |
| H4.1–H4.4 Baked arguments and shell inheritance | Verified, live. | Verified, live and mock. | Verified, live and mock. | Verified, live. |

"Silence" means that the nonce was absent from captured output and from the model-visible part of the transcript. For subagents, the child transcript was also found, linked to its parent, and checked the same way.

| Check | Result |
|---|---|
| H6.6 Registry-sourced ephemeral layout | Verified, local |
| H7.1 Codex skill disable, repository scope | Verified, local |
| H7.2 OpenCode skill discovery, repository scope | Verified, local |
| Shared home-level skill disabled in Codex, still listed by OpenCode | Verified, local |

### Startup notice

- **Codex:** opening the TUI without sending a prompt ran no hook and sent no model request (mock). In the live run the notice also appeared only after the prompt.
- **OpenCode:** the toast comes from the TUI part of the plugin, which showed it with no prompt and no model request (mock). The separate session hook ran only once a session existed.
- **Antigravity:** opening the TUI without sending a prompt ran no hook (live).
- **Antigravity transcripts:** the notice is stored in both parent and child transcripts as a display-only step. To test whether the model sees it, a hook injected a code through each step type and the prompt asked for that code. The model returned it from `systemMessage` and `userMessage` (one run each) and did not return it from `errorMessage` (two of two runs). Two earlier recall attempts are not counted, because a probe fault overwrote their control step.
- **Antigravity exit code:** the [hook reference](https://antigravity.google/docs/hooks?tab=cli) says `errorMessage` marks the turn as errored with a non-zero exit code in `-p` mode. The headless and subagent runs that injected it exited 0 on 1.6.2.
- **Antigravity subagents:** `SessionStart` also runs for subagents. A product hook should compare `rootConversationId` with `conversationId` and stay silent when they differ.

### Hook timeout (H3.2)

Each trial ran a five-second hook with `timeout` set to 2 and to 2000.

- **Claude Code (live):** at 2 the host recorded `timeoutMs` 2000 and `timedOut` true, and the hook did not finish. At 2000 it recorded no timeout and the hook finished. In an earlier run at 2, the hook process still ran to completion in 5.2 s.
- **Codex (mock):** at 2 the hook did not finish and Codex reported `SessionStart Failed`. At 2000 it finished.
- **Antigravity (live):** the CLI log recorded `command timed out after 2s` twice, but the hook process ran its full five seconds in every trial.
- **OpenCode (mock):** no host timeout was found in the V2 documentation. The probe plugin limited its own child process, which stopped at 2 and finished at 2000. This shows a plugin-side limit only.

A host timeout therefore does not guarantee that the hook process ends. A product hook needs its own watchdog; H3.3 covers one.

### Codex hook trust (mock)

Without trust, `codex exec` skipped the hook, printed no hook message, and exited 0. The TUI showed a "Hooks need review" screen that offers to review the hooks, trust them all, or continue without trusting them. The hook probes used `--dangerously-bypass-hook-trust`, so a product hook will not run in Codex until the user trusts it.

### Skills (H7, local)

- **Codex, repository scope:** the fixture was listed as enabled at baseline and as disabled after `[[skills.config]]` set `enabled = false`.
- **OpenCode, repository scope:** the fixture was discovered. An earlier run the same day missed it because the skill server had not finished discovery.
- **Shared home-level folder:** a skill in `~/.agents/skills` was absent from both tools before it was created and listed by both afterwards. Disabling it through `[[skills.config]]` turned it off in Codex, and OpenCode still listed it.

### Ephemeral interpreter (H6.6, local)

The PyPI package 0.1.2 launched through uvx ran from `<localappdata>/uv/cache/archive-v0/<id>/Scripts/python.exe`. The probe's check identified that path as ephemeral and did not flag the permanent interpreter. `sys._base_executable` pointed to the permanent Python, so a check must use `sys.executable` or `sys.prefix`. The check lived in the probe. `src/` has no such code yet.

### Why earlier rows were unverified

- **Claude Code:** the first-run and folder-trust screens blocked the TUI.
- **Codex:** hooks were untrusted, and for H7.1 the probe wrote invalid TOML.
- **OpenCode:** the probe used a V1 plugin, which V2 does not run. Skill discovery also needed more time.
- **Antigravity:** the probe used `systemMessage` metadata, which the CLI does not display.

### Limits of these runs

- Two Antigravity runs (11:15 and 11:39 guest time) showed the sign-in screen and ran no hook, while runs between and after them worked. The cause is not established.
- The harness changed between runs. The Claude Code, OpenCode, and most Codex rows were not rerun on the final build.
- Each run's sentinel recorded zero changes before its live phase. Afterwards, live runs recorded changes only under the tested tool's own roots.
- All hook configurations were restored and byte-verified. In one case Claude's first-run screen had rewritten `settings.json`, so the original bytes were written back by hand before recovery verified them.

## Guest Desktop results (2026-12-22)

These runs used the same guest as the CLI results, after a new checkpoint. They started on 2026-12-22, and the last checks finished early on 2026-12-23. The notice checks used live model replies. Smart App Control was in Evaluation mode during these runs and the CLI runs.

Versions: Claude Desktop 19.39161.7.0 with its own Claude Code 2.1.354, Codex Desktop 26.1215.2850.0, OpenCode Desktop 2.4.5 and then 2.6.7, and Antigravity Desktop 2.42.0.

### Desktop verdicts

The OpenCode column describes 2.4.5 unless it names 2.6.7.

| Check | Claude Desktop (H1.5) | Codex Desktop (H1.6) | OpenCode Desktop (H1.7) | Antigravity Desktop (H1.8) |
|---|---|---|---|---|
| User-only startup notice | Failed. The hook runs after the first prompt, but the app does not show its message. | Verified. Banner above the composer after the first turn, not at app start. | Verified on 2.4.5 and 2.6.7. Toast at startup. | Verified. Line above the reply after the first prompt, labelled "Error". |
| Nonce absent from model context | Verified. | Verified. | Verified on 2.4.5 and 2.6.7. | Verified. |
| Subagent | Verified. The child fired `SubagentStart`, not `SessionStart`. | Verified. The child fired `SubagentStart`, not `SessionStart`. | Verified. No extra toast for the child session. | Verified as distinguishable, not silent. `SessionStart` fires again for the child. |
| Empty hook output | Verified. No notice and no error. | Verified. No banner, and the session replied. | Verified. The session replied. | Verified. No notice and no error. |
| Timeout | Seconds, enforced by the host. | Seconds, enforced by the host. | No host timeout. Only the plugin's own timer applies. | Seconds, but the hook process is not stopped. |
| Baked arguments | Verified, intact. | Verified, intact. | Verified, intact. | Verified, intact. |
| Shell inheritance | `M0_SHELL` reached the hook only when the app was started from a shell. | `M0_SHELL` reached the hook only when the app was started from a shell. | `M0_SHELL` reached the hook only when the app was started from a shell. | `M0_SHELL` reached the hook only when the app was started from a shell. |
| Trust gate | Folder sessions: "Trust this workspace?" blocks all hooks until answered. Sessions without a folder: no prompt. | Yes. Untrusted hooks are skipped silently. | None in 2.4.5. Enable prompt in 2.6.7. | None seen, with or without a project folder. |
| Action button in the notice | None. | Not recorded. | Yes, on 2.4.5 and 2.6.7. | None. |

How the nonce was checked:

- **Claude Desktop:** it was only in the hook attachment rows of the parent and child transcripts, not in the user, assistant, or API request rows.
- **Codex Desktop:** it was absent from rollouts and databases, where the reply was found. The child session was found and linked to its parent. Lock files, cache files, and the app's webview profile could not be read.
- **OpenCode Desktop:** it was absent from the session and app databases, where the probe marker was found. On 2.4.5 the child session was found and linked to its parent. On 2.6.7 the model also answered that it saw no code.
- **Antigravity Desktop:** it was only in `ERROR_MESSAGE` transcript rows and the conversation database. Asked for the code, the model answered that there was none. In a control run with `userMessage`, the model repeated the code.

### Claude Desktop startup notice (failed)

- **What happens:** nothing runs at app start or on the empty new-session screen. After the first prompt the app shows a "Running your SessionStart hook" status, and the transcript records the hook's `systemMessage`. The app shows no notice, in either the Thinking or the Verbose view.
- **Cause:** the Desktop app hides the message, not the Claude Code version. The bundled 2.1.354, run in a guest terminal, showed `SessionStart:startup says: <nonce>` before any prompt.
- **By source:** the message is not shown for `startup` or `resume`. It is shown for `compact`. After `/clear`, the next prompt starts a new session with source `startup`, not `clear`.
- **`UserPromptSubmit`:** the same `systemMessage` is shown above the reply as a collapsed "Claude Code notice" row. The text is visible only after the user opens the row. The `compact` message looks the same. The nonce stayed in the hook attachment rows. For a once-per-session rule, see the spike of [2026-12-23](#claude-desktop-userpromptsubmit-spike-2026-12-23).
- **Standard error:** this is not an alternative channel. A hook that exits 1 produces an "A SessionStart hook failed" row, and opening it shows a fixed sentence without the hook's text.
- **Where hooks run:** in the Code tab with the Local environment. The Chat tab ran no hooks. Other environments were not tested.
- **Telling the surfaces apart:** the hook environment in a Desktop session had `CLAUDE_CODE_ENTRYPOINT=claude-desktop`. A `claude -p` started by a shell command of a Desktop session inherits this value, so it does not identify the surface on its own ([2026-12-23](#claude-desktop-userpromptsubmit-spike-2026-12-23)). Desktop's own terminal panel was not tested.
- **Double run:** in the first two launches whose first session had no folder, the startup hook ran twice in that session, about 1.2 s apart. In the second of these launches the two runs had different session ids, and only one id left a transcript. In the one launch whose first session was in a folder, it ran once. In two later launches on 2026-12-23, also with no folder, it ran once. These are too few launches to state a rule, and the cause is unknown.

### When the Desktop notice appears

- **Codex Desktop:** the hook's `systemMessage` appears as a dismissable banner once the first turn ends. In the verified run it was visible within 6 s of sending the prompt.
- **Codex Desktop, second run of the hook:** `SessionStart` ran again with source `fork` about 4 s after the reply. A next-prompt suggestion appeared in the composer at the same time, so a hidden side session is the likely cause, but that link is an inference.
- **OpenCode Desktop 2.4.5:** the toast comes from the GUI part of the plugin (`./gui-experimental`, a `.cjs` file), which runs once per window, not once per session. The separate server part ran the hook once per session.
- **OpenCode Desktop 2.6.7:** the toast comes from a `plugin.toml` GUI plugin. Once the plugin is enabled, the toast appears without a prompt and stays visible across sessions and tabs. The server part still ran next to it. The app ignored the legacy `.cjs` GUI plugin and logged a warning.
- **OpenCode Desktop action button:** the toast can carry a button defined by the plugin, and clicking it ran the plugin's callback on both versions. The plugin supplies the content, so this is not a host-owned consent dialog and H8.1 is unchanged.
- **Antigravity Desktop:** nothing runs at app start or on the empty new-conversation screen. After the first prompt, the hook's `errorMessage` appears above the reply with the label "Error".
- **Antigravity Desktop, subagents:** the hook input for a child differs only in that `rootConversationId` and `conversationId` are not equal. The main view showed the notice once, and the child conversation got its own copy.
- **Antigravity Desktop, resumed conversations:** the hook input has no `source` field. Opening an old conversation after a restart and sending a message ran no `SessionStart`.

### Desktop trust and timeout

- **Claude Desktop trust:** new and edited user hooks ran at once, with no trust or review prompt, in sessions without a folder. Opening a project folder showed "Trust this workspace?", and neither user nor project hooks ran before the answer. When the folder had a project hook, the prompt listed `.claude/settings.json` under "What can run code". After trust, both hooks ran at the first prompt with no separate hook review, and the startup notice was still hidden.
- **Claude Desktop timeout:** at 2 the app stopped the five-second hook, the transcript recorded `timedOut` after 2,102 ms, and the app showed "A SessionStart hook timed out". At 2000 the hook finished.
- **Codex Desktop trust:** a new hook ran zero times until it was trusted. The chat showed no review prompt. Settings > Hooks listed the hooks as needing review, and trusting them there wrote `trusted_hash` entries to `config.toml`. Trust survived an app restart. Changing only the timeout made the hooks need review again. For hooks that come from plugins, the [hook reference](https://learn.chatgpt.com/docs/hooks) also mentions a "Review hooks" option in the composer (docs only, not run).
- **Codex Desktop timeout:** a five-second hook did not finish at 2, and "Hook stats" reported `hook timed out after 2s`. At 2000 it finished. The session replied in both cases.
- **Codex Desktop lost notice:** in one cold run a hook with a 10 s limit timed out and no banner appeared. Only "Hook stats" showed the failure. The same happened later in the first chat after a launch: "Hook stats" reported a failed `SessionStart`, and the second chat worked. The failure reason was not opened that time, so a cold-start timeout is likely but not confirmed.
- **OpenCode Desktop 2.6.7 enable prompt:** a prompt blocks the GUI plugin's first run. It shows the plugin's name, version, source path, and capabilities, with "Not now" and "Enable". After a plugin file changed, the app asked again, and the new text appeared only after Enable.
- **OpenCode Desktop 2.4.5 timeout:** the plugin's own timer stopped its child process at 2 and let it finish at 2000. The session replied in both cases.
- **Antigravity Desktop trust:** new and edited user hooks ran at once, with no trust or review prompt, in sessions without a project. A project folder showed no trust prompt either: the user hook and the project's `.agents/hooks.json` both ran at the first prompt, and both notices appeared. The [hook reference](https://antigravity.google/docs/hooks?tab=ide) says that workspace hooks are blocked in Restricted Mode until the folders are trusted (docs only, not run).
- **Antigravity Desktop timeout:** at 2 the app's log recorded `command timed out after 2s`. The notice was dropped with nothing shown to the user, and the hook process still ran its full five seconds. At 2000 the hook finished and its notice appeared.

### Shared with the CLI

- **Claude Desktop:** uses the hooks in `~/.claude/settings.json` and stores transcripts in `~/.claude/projects`, as the CLI does. Workspace trust is stored in `~/.claude.json`, a file that the CLI also uses. Sign-in is separate, and the app keeps its own session list.
- **Codex Desktop:** uses the CLI's `~/.codex` folder, including configuration, hook trust entries, sessions, and sign-in. It also rewrote `config.toml`, adding bundled plugins, an MCP server, and a `notify` entry. Hook trust works in both directions. After trusting in Desktop, the CLI ran the hook with no review, and after trusting in the CLI, Desktop did the same. Both wrote the same keys and hashes to `config.toml`. For an untrusted hook, the interactive CLI shows "Hooks need review", while Desktop skips it silently.
- **OpenCode Desktop 2.4.5:** uses the CLI's configuration, plugin folder, session database, and provider sign-in.
- **Antigravity Desktop:** uses the CLI's hooks in `~/.gemini/config/hooks.json` and its sign-in. Conversations are separate.

### Consequences for the product

- **Claude:** a `SessionStart` notice does not reach Claude Desktop users at startup. `UserPromptSubmit` is an unproven candidate, neither accepted nor rejected. The user would have to open the row to read it, and no rule that limits it to one notice per session has passed live ([2026-12-23](#claude-desktop-userpromptsubmit-spike-2026-12-23)).
- **Claude, repeated runs:** the product hook must be safe to run twice at startup. The session id alone does not identify a duplicate, because the two runs can have different ids.
- **Codex:** ignore `SessionStart` when the source is `fork`. Tell the user to trust the hook, either in Settings > Hooks in Desktop or in the CLI review. One approval covers both, and the Desktop chat gives no sign that an untrusted hook was skipped. Keep the hook definition stable across updates, and allow enough time for a cold start.
- **Codex configuration:** `config.toml` can change between `sync` and `undo` without the user editing it.
- **OpenCode:** newer versions need a `plugin.toml` GUI plugin, tested on 2.6.7. The `.cjs` format is only for 2.4.5. The version where the format changed was not established. The [GUI plugin reference](https://opencode.ai/docs/build/plugins/gui/) says that there is no dual-host mode (docs only).
- **OpenCode setup:** on 2.6.7 the user must enable the GUI plugin before any notice appears, and again after an update changes its files. The GUI part is needed besides the TUI part that the CLI uses, and the plugin must limit its own child process.
- **Antigravity:** stay silent when `rootConversationId` and `conversationId` differ. Word the notice so that it reads correctly under an "Error" label. The hook needs its own watchdog, because the host does not stop it.

### Limits of the Desktop runs

- The terminal run of Claude Code 2.1.354 checked only that the startup notice is shown. No prompt was sent.
- On OpenCode 2.6.7 only the notice, nonce absence, enable prompt, changed-file prompt, legacy plugin, server part, and action button were checked. Subagent, empty output, timeout, baked arguments, and shell inheritance were checked on 2.4.5 only. One earlier click on the 2.6.7 action button had no visible effect.
- The Codex verdicts come from the real guest profile. Its run with a redirected `CODEX_HOME` did not reach a usable window. The OpenCode 2.4.5 checks ran with redirected XDG directories, and the notice and arguments were confirmed again in the real guest profile. The verdicts do not rest on the zero-diff condition in the [manual steps](#manual-desktop-gui-verification-steps).
- The first OpenCode Desktop launch ended on a "Failed to fetch" error and gave no notice evidence. The next run worked.
- An earlier Codex run is not counted, because the hook had timed out.
- Codex Desktop merges identical messages, and the probe sent the same text for both hook events. Subagent silence therefore rests on the missing `SessionStart` for the child, not on the single banner.
- OpenCode Desktop 2.4.5 downloaded and unpacked version 2.6.7 even though `OPENCODE_DISABLE_AUTOUPDATE=1` was set, but did not apply it. Version 2.6.7 was installed later from the official installer.
- After the runs, the temporary hooks were removed and the configuration hashes matched the backups.

## Smart App Control enforcement (2026-12-23)

The maintainer switched Smart App Control (SAC) from Evaluation to On in the same guest. `VerifiedAndReputablePolicyState` was 1, and CiTool listed `VerifiedAndReputableDesktop` as enforced. The package was version 0.1.2.

| Launch | Signature | Result with SAC On |
|---|---|---|
| `python -m one_setup_all_agents` | Valid (Python Software Foundation) | Ran, exit 0 |
| `all-agents.exe`, made by pip | NotSigned | Ran, exit 0 |
| `uvx --from <local wheel>` | `uvx.exe` Valid (OpenAI OpCo, LLC) | Ran, exit 0 |
| `uvx --from one-setup-all-agents` (PyPI) | `uvx.exe` Valid (OpenAI OpCo, LLC) | Ran, exit 0 |
| Control: a small unsigned program compiled on the spot | NotSigned | Blocked in one launch series and in two of three later rounds |

- **Repeat test:** three rounds used fresh paths. `all-agents.exe` and `one-setup-all-agents.exe` from three separate virtual environments (one file hash per environment), the module, and `uvx` with a fresh cache all exited 0. No 3077 or 3033 event named them.
- **Control:** each build had unique content. Blocked launches failed with "An Application Control policy has blocked this file" (Windows error 4551) and matching 3077 and 3033 events. In the first of the three rounds the control ran, after 10.2 s. A reputation lookup that did not finish in time is the likely reason, but that is an inference.
- **Signed CLIs:** Claude Code 2.1.337, Codex 0.174.0, OpenCode 2.2.7, and Antigravity CLI 1.6.2 started and printed their versions.

### What the SAC result means

The unsigned launchers and `uvx` were not blocked here, while enforcement was real. The block described in #21 was not reproduced. SAC decisions vary, even for the control, so this does not prove that the launchers are always allowed. Keep `python -m one_setup_all_agents` as the documented fallback and as the hook command.

### Limits of the SAC runs

- Every package launch ran only `--help`. In the `UserPromptSubmit` spike of [2026-12-23](#claude-desktop-userpromptsubmit-spike-2026-12-23), Claude Desktop and its Python hooks also ran with SAC On. Not tested with SAC On: the other Desktop apps and live hooks in the other tools, other Python versions or uv builds, launchers from pipx, and a file downloaded through a browser.
- The profile sentinel recorded zero changes in the clean run. An earlier run had the same launch results but failed the sentinel check, because other tools were running at the same time.
- In both of those runs the harness's own event query exited 1 with no output. That is consistent with no matching event but does not prove it. The event findings above come from the repeat and control tests.

## Claude Desktop UserPromptSubmit spike (2026-12-23)

This spike tested whether a `UserPromptSubmit` hook can show the notice once per session in Claude Desktop 19.39161.7.0. It ran in the same guest, with SAC On. The log holds 25 hook runs in Desktop sessions, with 12 session ids. The rule chose to show the notice 13 times.

| Rule | How it was checked | Result |
|---|---|---|
| Show when the entry point is `claude-desktop` and the transcript has no assistant row | Live | Failed. One session showed the notice twice. |
| Show when the entry point is `claude-desktop` and the transcript has no user row | Computed from the same log, never run live | Would have shown once for each session id, 12 of 12. Unproven. |

`UserPromptSubmit` is an unproven candidate, neither accepted nor rejected.

- **The failure:** a second prompt was sent with Enter about 1 s after the first, while the first turn was still running. The hook ran at once, the transcript had no assistant row yet, and a second notice row appeared. A prompt queued with Ctrl+Enter ran the hook only after the first turn ended and stayed silent.
- **Silent as wanted:** later prompts, a session resumed after an app restart, and a prompt sent after stopping a reply that had started streaming.
- **Background subagents:** the hook ran one extra time in the parent for each subagent that reported back, and stayed silent. The children ran no `UserPromptSubmit` of their own.
- **New session ids:** `/clear` starts a new session, so the notice shows again. Stopping before any reply also gives a new session id, so the rule fires again, although only one notice row was visible afterwards.
- **Entry point values:** the hook saw `cli` in the interactive CLI and `sdk-cli` in `claude -p` from a normal shell, and stayed silent in both.
- **Entry point inheritance:** a `claude -p` started by a shell command of a Desktop session inherited `CLAUDE_CODE_ENTRYPOINT=claude-desktop`, and the rule fired there. The command's output held only the reply, not the notice.
- **Long transcript path:** the transcript path in a session without a folder was 263 characters. With Windows long paths off, a plain open reports that file as missing. A rule that treats a missing file as a new session would have repeated the notice in 8 of the 12 sessions. The spike used the `\\?\` path prefix.

Cost of one hook process in the guest, started as `python -I -B`:

| Case | N | Median (ms) | p95 (ms) |
|---|---:|---:|---:|
| Python alone | 40 | 22 | 23 |
| Early exit, entry point `cli` | 40 | 32 | 36 |
| Desktop, silent | 40 | 33 | 35 |
| Desktop, notice shown | 40 | 33 | 36 |
| 5 MB of transcript before the first assistant row | 20 | 39 | 41 |

In real sessions the rule once took 136 ms, and one `SessionStart` hook took 10.9 s while the app was starting.

Not tested: `UserPromptSubmit` during a double startup run (the double run did not occur in this spike), Desktop's terminal panel, scheduled tasks, messages from other sessions, and the `UserPromptSubmit` timeout.

## Follow-up host checks (2026-12-23)

### State directory access at the default location (H5.1)

A read-only check on a second Windows PC with Codex installed looked at the default state directory, `%LOCALAPPDATA%/one-setup-all-agents`. It inherits `ReadAndExecute` for the local group `CodexSandboxUsers`. The exposure therefore exists at the default location, not only under the artificial parent folder of the 2026-12-04 test. No exploitation was tested.

### Dangling junction recreation (H8.3)

The test ran in a temporary folder on Windows, without administrator rights. `_winapi.CreateJunction` failed again with Windows error 2 for an absent target. Two other methods were tried on six folder names. "Works" means that the state recorded by `backup.describe` matched the original and the link worked once the target returned.

| Folder name | `FSCTL_SET_REPARSE_POINT` through `ctypes` | `create_junction_mklink` |
|---|---|---|
| Plain | Works | Works |
| With a space | Works | Works |
| `a&b` | Works | Failed, `mklink` exit code 1 |
| `p_%VAR%` | Works | Failed, wrong path |
| `x^y!z` | Works | Failed, wrong path |
| Arabic with an accented letter | Works | Works |

`create_junction_mklink` in [fsops.py](../../src/one_setup_all_agents/engine/fsops.py) is the existing fallback for a Python without `_winapi.CreateJunction`. This shows that recreation is feasible. The product code is unchanged, so H8.3 stays failed.

## Still open

- **#19:** the maintainer decision on M5 after the Claude Desktop failure (H1.5). `UserPromptSubmit` is an unproven candidate: the rule tested live failed, and the "no user row" rule has not been run live.
- **H5.4 coverage:** only Claude Desktop has run live hooks with Smart App Control On. The other Desktop apps, and live hooks in the other tools, have not been tested that way.
- **H3.4:** the cold latency failure from 2026-12-07 stands.
- **H5.1 and H8.3:** the state directory ACL and dangling junction failures from 2026-12-04 stand. The product code is unchanged after the follow-up checks of [2026-12-23](#follow-up-host-checks-2026-12-23).
