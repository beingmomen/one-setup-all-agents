# MCP Servers Guide

`one-setup-all-agents` keeps a single tool-neutral list of your MCP servers in `mcp.jsonc` and translates it into the native format of each detected tool on `all-agents sync`. In v0.1, MCP management covers the **global (user) scope** only.

## Where `mcp.jsonc` Lives

`mcp.jsonc` sits in your shared source config directory alongside `config.toml` (see [Config Locations](../README.md#config-locations) and [ADR 0002](decisions/0002-config-and-state-locations.md)):

- **Windows:** `%APPDATA%\one-setup-all-agents\mcp.jsonc` (fallback `~\AppData\Roaming\one-setup-all-agents\mcp.jsonc`)
- **Linux:** `$XDG_CONFIG_HOME/one-setup-all-agents/mcp.jsonc` when `XDG_CONFIG_HOME` is set to an absolute path (a relative value is ignored), else `~/.config/one-setup-all-agents/mcp.jsonc`
- **macOS:** `~/.config/one-setup-all-agents/mcp.jsonc` (same as Linux; uses `$XDG_CONFIG_HOME` when set to an absolute path)

You can override the source directory on any OS with `--config-dir DIR` or the `ALL_AGENTS_CONFIG_DIR` environment variable (`--config-dir` takes precedence over the environment variable).

`all-agents sync`, including `sync --dry-run`, requires `config.toml`. Use `all-agents init --dry-run` to preview the import, then complete `all-agents init` to create the shared config before you preview sync changes. If you pass `--config-dir`, use the same directory for both commands.

If you already drafted an `mcp.jsonc`, keep it outside the shared source directory during `init` so the import can create its own file. After `init`, merge the draft's server definitions into the generated file, keeping the imported entries. If `init` created no `mcp.jsonc`, copy your draft into the source directory.

The file uses UTF-8 JSONC: `//` line comments, `/* */` block comments, and trailing commas are allowed. A UTF-8 BOM is accepted when reading; newly generated source files use LF (`\n`) line endings.

## `mcp.jsonc` Schema

### Top-level keys

| Key | Required | Type | Meaning |
|---|---|---|---|
| `version` | Yes | integer (`1`) | Source format version. Must be the integer `1` (booleans are rejected). |
| `servers` | No | object | Map of server name to server definition (defaults to `{}`). |

Any other top-level key is refused with a `SourceError`.

### Server fields

Every entry under `servers` may use only the following fields:

| Field | Type | Transport | Meaning |
|---|---|---|---|
| `command` | non-empty string | `stdio` only (required) | Executable name or path for a local MCP server. |
| `args` | list of strings | `stdio` only | Command-line arguments passed to `command` (default `[]`). |
| `cwd` | string | `stdio` only | Working directory for the server process. |
| `url` | non-empty string | `http` only (required) | Endpoint URL for a remote HTTP MCP server. |
| `env` | object (`string -> string`) | `stdio` only | Non-secret literal environment variables to set for the server. |
| `env_vars` | list of strings | `stdio` only | Names of environment variables to pass through from the host environment under the same name. Each entry must match `^[A-Za-z_][A-Za-z0-9_]*$`. |
| `headers` | object (`string -> string`) | `http` only | HTTP headers whose values reference an environment variable: `${VAR_NAME}` or `<Scheme> ${VAR_NAME}` (for example `Bearer ${EXAMPLE_TOKEN}`). |
| `startup_timeout_sec` | positive finite number | both | Server startup timeout in seconds (booleans are rejected). Prefer whole seconds: a fractional value is written to Codex as is and rounded to positive integer milliseconds in OpenCode (v2 layout), but reading either config back (for example during `init`) keeps whole seconds only. |
| `auth` | `"oauth"`, `"none"`, or `null` | both | Documentation-only marker. Not written to any tool. |
| `enabled` | boolean | both | Whether the server is enabled (default `true`). |
| `tools` | list of strings | both | Target adapter IDs (`"opencode"`, `"claude"`, `"codex"`, `"agy"`). When omitted, the server targets every enabled tool. |
| `disabled_for` | list of strings | both | Unique registered tool IDs to disable within the targets. Omitted and `[]` mean no per-tool disable. |
| `description` | string or `null` | both | Optional human-readable note kept on the source-side `ServerEntry` and preserved through source round trips (`load_source` -> `render_mcp_source` -> `load_source`). Not stored on the tool-neutral `McpServer` and never written to any tool. Checked against legacy `{{VAR}}` syntax. |

### Transport rules (`stdio` vs `http`)

Transport is inferred from whether `command` or `url` is present (there is no `type` field in `mcp.jsonc`):

- Every server must set **either** `command` (`stdio`) **or** `url` (`http`), never both and never neither.
- A **`http` server** (`url` set) cannot set `command`, `args`, `cwd`, `env`, or `env_vars`.
- A **`stdio` server** (`command` set) cannot set `headers`.

### Complete schema example

<!-- example: mcp.jsonc -->
```jsonc
// Names only: no secrets. Reference environment variables with ${VAR_NAME}.
{
  "version": 1,
  "servers": {
    "demo-local": {
      "description": "Local stdio server example",
      "command": "npx",
      "args": ["-y", "@example/mcp-server"],
      "cwd": "/path/to/workspace",
      "env": {
        "LOG_LEVEL": "info"
      },
      "env_vars": ["EXAMPLE_API_KEY"],
      "startup_timeout_sec": 30,
      "enabled": true,
      "disabled_for": ["agy"]
    },
    "demo-remote": {
      "url": "https://example.test/mcp",
      "headers": {
        "Authorization": "Bearer ${EXAMPLE_TOKEN}"
      },
      "auth": "oauth",
      "tools": ["opencode", "claude", "codex"],
      "disabled_for": ["opencode", "codex"]
    }
  }
}
```

### Disable a server in selected tools

Use `all-agents resolve --tool codex --item demo-server` or edit `mcp.jsonc` by hand.
In the example above, Antigravity stores the local server switched
off. OpenCode and Codex store the remote server switched off, Claude Code gets it active,
and Antigravity is outside its targets. Remove an ID from `disabled_for` to turn the server
back on there when globally enabled. A global `"enabled": false` wins everywhere in scope
and preserves the list for later.

The source stays at version 1. Older readers reject the new field. Every ID must appear
once and belong to `tools` if supplied, so `"tools": []` allows only an empty list.
The loader rejects null, non-arrays, non-string elements, unknown IDs and duplicates even
for inactive tools, global disable and filtered runs.

To withdraw an owned entry, set `tools` to the remaining targets and remove the ID from
`disabled_for`. Omitting `tools` targets all enabled tools. Normal baseline and deletion
checks still apply. A per-tool disable on Claude Code conflicts because it has no switch.
The entry, ownership and baseline stay unchanged, including when the entry is missing.
Foreign literal headers remain protected. Name the server in `resolve` and choose `enable`
here to clear that request in the source alone. A later sync may install the server.

A promotion from a tool correctly switched off can change the shared command while retaining
the global switch and selectors. A switch mismatch blocks promotion. Import never infers a
disable list.

Global disable on Claude Code skips installation, removes safe owned entries and keeps
foreign or unsafe entries. Use `status --details` to see each effect in the MCP capability
gap summary, including pending removals and unverified entries. Absence or foreign inventory
alone exits 0. A blocker or pending removal exits 2. Filter with `--tool`. Quiet status
warns once for conflicts and exits 0. Unfinished operations take priority.

An unsupported per-tool request blocks only a selected, listed, enabled and installed
tool in MCP scope. With a conflict, `sync --dry-run` or a run with no eligible work exits 3.
With independent work, a noninteractive run without `--yes` or `--dry-run` previews and
exits 0, as does declining confirmation. Confirming applies only eligible work and exits 3.
Source or state errors still exit 1.

### What the loader refuses

`load_source` / `load_source_texts` (in `config_source.py`) raises `SourceError` and stops before any planning or writing if `mcp.jsonc` contains any of the following:

- Missing `version`, or a `version` other than the integer `1`.
- Any unknown top-level key or unknown server field.
- Legacy keys from earlier prototypes: `retired`, `unmanaged`, `keep_live_env`, or `vars`.
- Legacy `{{VAR}}` syntax anywhere inside a string value (use `${VAR}` instead).
- Both `url` and `command` on the same server, neither of them, an empty/whitespace-only `command` or `url`, or fields belonging to the other transport.
- Invalid field types (for example non-list `args`, non-boolean `enabled`, non-positive/non-finite or boolean `startup_timeout_sec`, invalid `auth`, or an unknown tool ID in `tools`).
- Invalid variable names in `env_vars` or `headers` (names must start with an ASCII letter or `_`, followed by ASCII letters, digits, or `_`).
- A variable name listed in both `env` and `env_vars` on the same server.
- A literal value or invalid scheme in `headers` (every header value must match `${VAR}` or `<Scheme> ${VAR}`, where `<Scheme>` matches `^[A-Za-z][A-Za-z0-9._-]*$`).
- A value that looks like a secret in `command`, `url`, `cwd`, `args`, or `env`. The detector (`_core/mask.py`) flags known token prefixes (such as `ghp_`, `github_pat_`, `sk-`, `xox...`, `AIza...`, JWTs), `Bearer`/`Basic` followed by a literal, URL userinfo passwords, secret `key=value` assignments, values after secret-looking flags (such as `--token`), opaque 32+ character strings with both letters and digits, the fallback of a reference (`${NAME:-value}`, which may hold a literal secret; only a plain `${NAME}` counts as a reference), and any non-empty `env` literal whose key name suggests a secret (`token`, `secret`, `password`/`passwd`, `api_key`/`apikey`, `credential`, `private_key`, `access_key`).

## Secrets and Variable References

`mcp.jsonc` and every value `all-agents` itself adds to a tool config hold environment-variable names only (servers `all-agents` does not own, and keys it does not manage, are kept as they are; a managed key of a server it owns, such as `env`, is replaced to match `mcp.jsonc`, unless somebody changed the server in the tool since the last `sync`), and plan, status, and command output is masked. However, the safety snapshot taken by `all-agents init` and the per-operation backups keep exact byte-for-byte copies of your existing tool config files, so a credential already written literally in a tool config is also in those copies. Those copies are never printed and are stored in the private state directory (`0700` directories and `0600` files on POSIX, an ACL for you, SYSTEM and Administrators only on Windows; see [Config Locations](../README.md#config-locations) and [ADR 0002](decisions/0002-config-and-state-locations.md)). Every credential in `mcp.jsonc` is referenced by environment-variable name only:

- **HTTP headers (`headers`):** Write `"${VAR_NAME}"` for a raw header value or `"<Scheme> ${VAR_NAME}"` for a prefixed value such as `"Authorization": "Bearer ${EXAMPLE_TOKEN}"`.
- **Secret environment variables (`env_vars`):** List variable names in `env_vars` (for example `["EXAMPLE_API_KEY"]`). Claude Code, OpenCode, and Codex pass that variable from their environment to the MCP server under the **same name**. Antigravity does not write `env_vars` to `mcp_config.json` and reports it as `Unsupported` (relying on `agy` passing its own environment to the server, which is unverified).
- **Non-secret literals (`env`):** Use `env` only for plain configuration such as `"LOG_LEVEL": "info"` or `"MODE": "test"`. Anything that looks like a secret is refused by the loader.

> **Important:** Mapping an environment variable to a different name (for example setting `API_KEY` from `${MY_TOKEN}`) is **not supported today**. `env_vars` always passes the variable under its own name, and putting `${MY_TOKEN}` inside `env` is not portable across tools (Codex does not expand variable syntax inside `env`, Claude Code refuses `${` in literal `env` entries, and OpenCode does not expand `${...}`).

### Shell vs GUI environments

Because credentials come from environment variables at runtime, the tool process must actually see those variables. On macOS (and some desktop launchers), GUI apps do not inherit variables defined only in a shell profile (see [ADR 0002](decisions/0002-config-and-state-locations.md)).

### What `all-agents init` does with existing literal secrets

When `all-agents init` reads your existing tool configs:

- Adapter readers never copy secret-looking `env` literals or literal HTTP headers into the neutral model. Instead, `init` prints a warning naming the field (never the value), adds a `// Note:` comment above that server in `mcp.jsonc`, and leaves that server **unowned** (not adopted) for that tool.
- `all-agents` never edits or removes an unowned entry on `all-agents sync`:
  - If the unowned entry already matches the fields the adapter compares, `sync` plans no change and no conflict, leaving the entry as is.
  - If a change would be needed on the compared fields, `sync` reports a `Conflict` and leaves the entry untouched.
  - Because secret-looking `env` entries are dropped from `mcp.jsonc` while `env`/`environment` is always compared, a dropped `env` secret triggers a `Conflict` in all four tools. Likewise, when an unowned tool entry carries literal HTTP headers that `mcp.jsonc` does not carry (for Antigravity, a header whose value is a `${VAR}` or `<scheme> ${VAR}` reference is not literal), all four tools report a `Conflict` and leave the entry untouched without ever exposing the literal value in the conflict reason, plan, or journal. (For servers already **owned** by `all-agents`, Codex `http_headers` and Antigravity `headers` stay outside the owned keys so user-added headers still survive updates.)
- If a secret-looking literal appears inside `command`, `url`, `cwd`, or `args`, `init` skips importing that server altogether and prints a warning naming the field.

## Per-Tool Translation

Given these two servers in `mcp.jsonc`:

<!-- example: mcp.jsonc -->
```jsonc
{
  "version": 1,
  "servers": {
    "demo-local": {
      "command": "npx",
      "args": ["-y", "@example/mcp-server"],
      "cwd": "/path/to/workspace",
      "env": {
        "LOG_LEVEL": "info"
      },
      "env_vars": ["EXAMPLE_API_KEY"],
      "startup_timeout_sec": 30
    },
    "demo-remote": {
      "url": "https://example.test/mcp",
      "headers": {
        "Authorization": "Bearer ${EXAMPLE_TOKEN}"
      }
    }
  }
}
```

### Summary table

| Feature | Claude Code (`claude`) | OpenCode (`opencode`) | Codex (`codex`) | Antigravity (`agy`) |
|---|---|---|---|---|
| Where it is written | `~/.claude.json` via `claude mcp` CLI (`-s user`) | `~/.config/opencode/opencode.jsonc` (`mcp.servers`) | `~/.codex/config.toml` (managed region) | `~/.gemini/config/mcp_config.json` (`mcpServers`) |
| Path override | `$CLAUDE_CONFIG_DIR` (absolute) | `$XDG_CONFIG_HOME` (absolute) | `$CODEX_HOME` (absolute) | None |
| `env_vars` | `"env": {"VAR": "${VAR}"}` | `"environment": {"VAR": "{env:VAR}"}` | `env_vars = ["VAR"]` | Not written (`Unsupported`) |
| `env` literals | `"env": {"K": "v"}` | `"environment": {"K": "v"}` | `[mcp_servers.<name>.env]` | `"env": {"K": "v"}` |
| `headers` (`Authorization: Bearer ${VAR}`) | `"headers": {"Authorization": "Bearer ${VAR}"}` | `"headers": {"Authorization": "Bearer {env:VAR}"}` | `bearer_token_env_var = "VAR"` | Server not written (`Unsupported`) |
| `headers` (no scheme, e.g. `X-API-Key: ${VAR}`) | `"headers": {"X-API-Key": "${VAR}"}` | `"headers": {"X-API-Key": "{env:VAR}"}` | `[mcp_servers.<name>.env_http_headers]` | Server not written (`Unsupported`) |
| `cwd` | Not stored (`Unsupported`) | `"cwd": "..."` | `cwd = "..."` | `"cwd": "..."` |
| `startup_timeout_sec` | Not stored (`Unsupported`) | `"timeout": {"startup": 30000}` (v2, ms; v1 `Unsupported`) | `startup_timeout_sec = 30` | Not stored (`Unsupported`) |
| `enabled: false` | Not written; removes owned entry (`Unsupported`) | `"disabled": true` (v2) / `"enabled": false` (v1) | `enabled = false` | `"disabled": true` |
| `auth` | Documentation only (not written) | Documentation only (not written) | Documentation only (not written) | Documentation only (not written) |
| Windows `npx`/`npm`/`pnpm`/`yarn` | Plain name (`npx`) | `.cmd` suffix (`npx.cmd`) | `.cmd` suffix (`npx.cmd`) | `.cmd` suffix (`npx.cmd`) |

### Claude Code (`claude`)

Claude Code rewrites `~/.claude.json` from running sessions, so `all-agents` never edits that file directly. Instead, it runs Claude Code's own CLI with `-s user` (leaving project/local servers untouched):

- Add: `claude mcp add-json <name> '<json>' -s user` (inverse: `claude mcp remove <name> -s user`)
- Update an owned server: `remove` followed by `add-json`
- Remove: `claude mcp remove <name> -s user` (inverse: `claude mcp add-json <name> '<old json>' -s user`)

`all-agents` reads the one server right before and right after each command. If it is not as the preview showed, the command does not run. `undo` runs an inverse only while the server is still exactly as `sync` left it and `~/.claude.json` is still in the same place; `--force` does not change that.

The CLI drops or rewrites some fields when it stores an entry, without an error. `all-agents` changes or removes an owned server only if the CLI can store its current entry again unchanged. Otherwise `sync` and `status` report a conflict that names the field, and nothing is written for that server. These fields are kept (checked with Claude Code 2.1.357):

| Server | Fields that stay |
| --- | --- |
| stdio | `type`, `command`, `args`, `env`, `timeout`, `alwaysLoad` |
| http, sse | `type`, `url`, `headers`, `timeout`, `alwaysLoad`, `headersHelper`, `oauth` with only `clientId` and `callbackPort` |

Any other field is a conflict, for example `cwd`, `disabled` or `description`, and so are the type `streamable-http` and a field that only a newer Claude Code knows. Change or remove such a server by hand with `claude mcp remove <name> -s user`. A stdio entry without `args` is a conflict too, because the CLI adds an empty list: add `"args": []` to the entry. A server that needs no change is never a conflict because of its fields.

The JSON payload passed for the two example servers (resulting entries under `"mcpServers"` in `~/.claude.json`, or `$CLAUDE_CONFIG_DIR/.claude.json` when `CLAUDE_CONFIG_DIR` is set to an absolute path):

```json
{
  "demo-local": {
    "type": "stdio",
    "command": "npx",
    "args": ["-y", "@example/mcp-server"],
    "env": {
      "LOG_LEVEL": "info",
      "EXAMPLE_API_KEY": "${EXAMPLE_API_KEY}"
    }
  },
  "demo-remote": {
    "type": "http",
    "url": "https://example.test/mcp",
    "headers": {
      "Authorization": "Bearer ${EXAMPLE_TOKEN}"
    }
  }
}
```

- `type` is always written (`"stdio"` or `"http"`).
- `cwd` and `startup_timeout_sec` are omitted and reported as `Unsupported` (`demo-local: startup_timeout_sec, cwd not stored`).
- `npx`, `npm`, `pnpm`, and `yarn` are written as plain names on every OS (no `.cmd` suffix on Windows).

### OpenCode (`opencode`)

Edited as text inside `~/.config/opencode/opencode.jsonc` (or `$XDG_CONFIG_HOME/opencode/opencode.jsonc` when `XDG_CONFIG_HOME` is an absolute path), preserving comments and unrelated keys. If `opencode.json` exists and `opencode.jsonc` does not, `opencode.json` is edited instead. New entries use the v2 layout under `"mcp": {"servers": {...}}` (an existing v1 file with `"mcp": {"<name>": {...}}` is edited in place, using `"enabled": false` instead of `"disabled": true`).

```jsonc
{
  "mcp": {
    "servers": {
      "demo-local": {
        "type": "local",
        "command": ["npx", "-y", "@example/mcp-server"],
        "environment": {
          "LOG_LEVEL": "info",
          "EXAMPLE_API_KEY": "{env:EXAMPLE_API_KEY}"
        },
        "cwd": "/path/to/workspace",
        "timeout": {
          "startup": 30000
        }
      },
      "demo-remote": {
        "type": "remote",
        "url": "https://example.test/mcp",
        "headers": {
          "Authorization": "Bearer {env:EXAMPLE_TOKEN}"
        }
      }
    }
  }
}
```

- On Windows, `npx`, `npm`, `pnpm`, and `yarn` are written with a `.cmd` suffix (`"npx.cmd"`).
- `startup_timeout_sec` is written as positive integer milliseconds under `"timeout": {"startup": <ms>}` in the v2 layout (`mcp.servers`); a change edits only `startup`, preserving comments and any sibling `catalog` or `execution` keys, and a value too large to store in milliseconds is omitted and reported as `Unsupported`; if `startup_timeout_sec` is omitted in `mcp.jsonc`, any `timeout` you added by hand to an owned OpenCode server is kept (if you set `startup_timeout_sec` later, that server is a conflict until both are equal). In the older v1 layout (`mcp.<name>`), `startup_timeout_sec` is omitted and reported as `Unsupported`.

### Codex (`codex`)

Edited as text inside `~/.codex/config.toml` (or `$CODEX_HOME/config.toml` when `CODEX_HOME` is an absolute path). Added or changed owned `[mcp_servers.<name>]` tables (and their `[mcp_servers.<name>.*]` sub-tables) are written inside a managed region (`# >>> one-setup-all-agents >>>` ... `# <<< one-setup-all-agents <<<`, placed at the end of the file when first created). If an owned `[mcp_servers.<name>]` table currently outside the region is modified or removed, its blocks and immediately preceding `#` comments are removed from their original position—so modified tables move into the managed region and lose their comments (extra keys inside the table are kept). Everything else outside the managed region—other TOML tables, comments, key order, and any unowned or unchanged `[mcp_servers.<name>]` tables—keeps its content (blank lines around the managed region may be normalized).

```toml
# >>> one-setup-all-agents >>>
[mcp_servers.demo-local]
command = "npx"
args = ["-y", "@example/mcp-server"]
startup_timeout_sec = 30
env_vars = ["EXAMPLE_API_KEY"]
cwd = "/path/to/workspace"

[mcp_servers.demo-local.env]
LOG_LEVEL = "info"

[mcp_servers.demo-remote]
url = "https://example.test/mcp"
bearer_token_env_var = "EXAMPLE_TOKEN"
# <<< one-setup-all-agents <<<
```

- On Windows, `npx`, `npm`, `pnpm`, and `yarn` are written with a `.cmd` suffix (`command = "npx.cmd"`).
- If `startup_timeout_sec` is omitted in `mcp.jsonc`, any timeout you added by hand to an owned Codex server is kept. If you set `startup_timeout_sec` later, that server is a conflict until both are equal; [`all-agents resolve`](#settle-differences-with-resolve) settles it.
- **How Codex handles headers:**
  - `Authorization: Bearer ${VAR}` (case-insensitive header name and scheme) becomes `bearer_token_env_var = "VAR"` (Codex prepends `Bearer ` itself).
  - Any header with **no scheme** (for example `"X-API-Key": "${EXAMPLE_API_KEY}"`, or `"Authorization": "${EXAMPLE_RAW_AUTH}"`) becomes an entry in `[mcp_servers.<name>.env_http_headers]`:
    ```toml
    [mcp_servers.demo-custom]
    url = "https://example.test/mcp"

    [mcp_servers.demo-custom.env_http_headers]
    X-API-Key = "EXAMPLE_API_KEY"
    ```
  - Any header with a **scheme other than `Bearer`** (such as `Basic ${VAR}` or `Token ${VAR}`), or **any scheme on a header other than `Authorization`**, cannot be represented in Codex: the entire server is **not written** and is reported as `Unsupported`.

### Antigravity (`agy`)

Edited as text inside `~/.gemini/config/mcp_config.json` under `"mcpServers"`, preserving comments and unrelated entries.

```json
{
  "mcpServers": {
    "demo-local": {
      "command": "npx",
      "args": ["-y", "@example/mcp-server"],
      "env": {
        "LOG_LEVEL": "info"
      },
      "cwd": "/path/to/workspace"
    }
  }
}
```

- On Windows, `npx`, `npm`, `pnpm`, and `yarn` are written with a `.cmd` suffix (`"npx.cmd"`).
- `env_vars` is **not written** and is reported as `Unsupported` on every plan (`env_vars not stored (relies on agy passing its own environment to the server; unverified)`). The server itself is still written.
- `startup_timeout_sec` is omitted and reported as `Unsupported`.
- `demo-remote` is **not written** and is reported as `Unsupported`, because Antigravity has no variable-reference syntax for HTTP headers and `all-agents` never writes literal credentials.
- An HTTP server **without** `headers` is written using `"serverUrl"` (not `"url"`):
  ```json
  {
    "mcpServers": {
      "demo-public": {
        "serverUrl": "https://example.test/mcp"
      }
    }
  }
  ```

### Verification status across platforms

See the individual reports in [`docs/verification/`](verification/) and the [Supported tools](../README.md#supported-tools) table:

- **Windows:** Verified live against installed tool binaries on 2026-11-10 (Claude Code 2.1.319, Codex 0.167.0, OpenCode 2.2.6, Antigravity 1.5.1), including Claude Code `mcp add-json` / `remove` and `CLAUDE_CONFIG_DIR`, and Codex and Antigravity reading generated stdio MCP configs. Two behaviors remain marked **unverified** against live tools in the adapters: Windows `.cmd` suffixing for `npx`/`npm`/`pnpm`/`yarn` launchers, and Antigravity `env_vars` process-environment inheritance.
- **Linux and macOS:** Verified with unit and adapter-contract fixtures only (WSL2 and GitHub Actions CI), not against real tool installations.

## Per-Tool Limits and Reporting

### Summary of per-tool limits

- **Claude Code (`claude`):**
  - `cwd` and `startup_timeout_sec` are not stored (`Unsupported`).
  - `enabled: false` is not stored (`Unsupported`) because user scope has no per-server switch: an owned disabled server is removed, an unowned one is left alone, and a new disabled server is not added.
  - Server names must match `^[A-Za-z0-9_][A-Za-z0-9_-]*$` (letters, digits, hyphens, underscores; cannot start with a hyphen); other names are not written (`Unsupported`).
  - A literal `env` value containing `${` is not written (`Unsupported`), because Claude Code would expand it.
  - Requires the `claude` CLI on `PATH`, in a known install folder (such as `~/.claude/local`), or via `ALL_AGENTS_CLAUDE_BIN`; if missing, any MCP change becomes a `Conflict`.
  - On Windows, if the CLI is a `.cmd` or `.bat` shim and any argument contains `% & | < > ^ !`, MCP changes are refused as a `Conflict` (use `claude.exe` or set `ALL_AGENTS_CLAUDE_BIN`).
  - If an owned entry in `.claude.json` holds a secret-looking literal (including the fallback in `${NAME:-fallback}`) or any literal HTTP header, replacing or removing it is refused as a `Conflict` so the value never reaches a command line or journal.
- **OpenCode (`opencode`):**
  - `startup_timeout_sec` is stored as positive integer milliseconds under `timeout.startup` in the v2 layout (`mcp.servers`), and is not stored (`Unsupported`) in the legacy v1 layout (`mcp.<name>`).
- **Codex (`codex`):**
  - Headers can only be `Authorization: Bearer ${VAR}` or a raw `${VAR}` with no scheme; any other scheme causes the server to be skipped (`Unsupported`), as do duplicate header names differing only in case.
  - Server names must match `^[A-Za-z0-9_:@/.-]+$`; other names are not written (`Unsupported`).
  - Comments inside a modified `[mcp_servers.<name>]` table are lost when the table moves into the managed region.
  - A bare `[mcp_servers]` table, inline server tables, or nested tables deeper than one level under an owned server cannot be edited safely and are reported as `Conflict` (file left alone).
- **Antigravity (`agy`):**
  - Any HTTP server with `headers` is not written (`Unsupported`).
  - `env_vars` is not stored (`Unsupported`; relies on unverified process-environment inheritance).
  - `startup_timeout_sec` is not stored (`Unsupported`).
- **All tools:**
  - `auth` is documentation-only and is not written to any tool.
  - Header schemes share one rule across the source loader and adapters (`^[A-Za-z][A-Za-z0-9._-]*$`: starts with an ASCII letter and continues with ASCII letters, digits, `.`, `_`, or `-`). Invalid schemes are refused by the loader with `SourceError`. (Codex accepts only `Bearer` on `Authorization`.)

### How `Unsupported` and `Conflict` are reported

`all-agents` never drops a field or server silently:

- **`Unsupported` (permanent tool limit):**
  - In `all-agents sync --dry-run` and `all-agents sync`, gaps are counted in the summary line (`Plan: ... N unsupported`) and listed under `Not supported by the tool (shown so the gap is visible):`. `Unsupported` entries do **not** cause `sync` to fail (exit code stays `0` when there are no conflicts or errors).
  - In `all-agents status`, once a tool's `mcp` kind has no reader errors, conflicts, or pending changes, it shows `mcp: unsupported (reasons: ...)`. An `Unsupported` entry is a permanent capability gap rather than drift, so it does not change the tool's overall status: a tool whose other kinds (instructions, skills) are in sync still reports `in sync`, and `status` exits `0` when no tool shows a conflict, a pending change or an unreadable config.
- **`Conflict` (something in the way):**
  - Reported when a server with the same name already exists, was not created or adopted by `all-agents`, and differs from what would be written (an identical unowned entry is left alone with no conflict, unless it carries literal HTTP headers, which is always a conflict), when a tool config file cannot be parsed, or when the `claude` CLI is missing for a pending Claude Code MCP change.
  - Also reported for a server that `all-agents` owns when it is not as the last `sync` left it, or when nothing is recorded about it (it already differed at an upgrade from 0.1.2). Only the fields that `all-agents` manages count. Settle it with [`all-agents resolve`](#settle-differences-with-resolve).
  - Conflicting items are left untouched. They appear under `Conflicts (left alone, not changed):` in `sync` (exit code `3`) and as `mcp: conflict (...)` in `status` (exit code `2`). A tool config that cannot be read or parsed is a `Conflict` in the `sync` plan, but `status` checks the reader first and shows it as `mcp: unreadable (...)` (also exit code `2`). The lines below a kind, `status --details` and the `changes` of `status --json` report each item on its own, so a conflict never hides the other changes of its kind.

`init` enables detected tools in `config.toml`, including tools whose configuration exists without a CLI binary. Leftover Claude Code settings can therefore make Claude a target for servers without a `tools` list. `sync` reports a conflict when a pending Claude MCP change requires the missing CLI. If you use OpenCode only, choose the scope you need.

- For a single MCP preview, run `all-agents sync --dry-run --only mcp --tool opencode`.
- To target OpenCode for a specific server, set `"tools": ["opencode"]` on that server in `mcp.jsonc`.
- To exclude Claude from all sync runs, set `enabled = false` under `[tools.claude]` in `config.toml`.

## Settle Differences with `resolve`

`all-agents resolve --tool TOOL` settles, server by server, where one tool and `mcp.jsonc` differ. The README lists [the actions](../README.md#when-sync-leaves-an-item-alone). This is how they treat `mcp.jsonc` and your secrets:

- **The preview is complete:** It shows the whole stored entry before and after, also the parts that `all-agents` does not manage. A value that may be private is shown as `***`, with a number when several differ. If a tool file or `mcp.jsonc` changes before you confirm in a way that matters, nothing is written and `resolve` exits `4`.
- **Edits in place:** Only the chosen servers change, field by field. Comments, the order and all other servers stay as they are. A comment inside a value that is replaced, or directly above a server that is removed, goes away with it; the preview lists these comments, and also those that the file of the tool loses. If the file holds a chosen server or one of its fields twice, or mixes two kinds of line endings, `resolve` does not edit it and says why.
- **`promote` keeps what the tool cannot store:** `description`, `auth` and `tools` always keep their shared value. So do the fields that this tool does not hold, for example `startup_timeout_sec` with Antigravity. If the tool has a `url` and the shared config a `command`, or the other way round, `promote` works only when no such field would be left without a use.
- **`import` is for all tools:** The new server gets no `tools` list, so the next `all-agents sync` adds it to every enabled tool.
- **No secret moves:** A literal header, a value that looks like a secret, a variable passed under another name, or a server name that looks like a credential blocks `import` and `promote`. So does a literal value whose name ends in a word such as `pass`, `pat`, `auth` or `key`, for example `DB_PASS`, `--key` or `?key=`. For a local server, let it read the value from an environment variable and list that variable in `env_vars`; a reference inside `args` does not work. For a remote server, use a header that refers to the variable. A port written as one word, such as `auth:8080`, and the words `true`, `false`, `none`, `basic`, `bearer`, `oauth` and `oauth2` do not count. If the value is no secret, write it into `mcp.jsonc` by hand. What `resolve`, `status` and `sync` show has `***` for a value under such a name; the files keep the value. A secret with an ordinary name and form is not recognised, so read the preview.
- **No loss without a word:** `import` and `promote` are also blocked when the tool has something that the shared config cannot hold exactly. For Antigravity that includes every header, because it does not expand variables there.
- **Settings that only one tool knows:** `resolve` names them, and says that the shared config does not get them; they stay in the tool. A setting that may limit what the server can do, such as `enabled_tools`, `disabled_tools` or `blocked_hosts`, blocks `import` and `promote`, because the other tools would get the server without the limit. An empty one blocks them too, except an empty list of what is forbidden, such as `disabled_tools: []`: that one forbids nothing. It is only named, as are a setting that gives a right, such as `autoApprove`, and a limit that is `false`, such as `disabled`.
- **References in a command:** `${NAME}`, `{env:NAME}` or `{file:PATH}` in `command`, `args`, `url`, `cwd` or a value of `env` blocks `import` and `promote`, because the other tools would take it as plain text. What `mcp.jsonc` already has there stays as it is.
- **On and off:** Name a server with `--item` to see applicable `enable` or `disable` choices
  even when it is in sync. Changes for one tool never propagate. A server that is off in
  the tool cannot be imported, and `promote` is blocked when only one side is off.
- **Global disable** asks about every target without a switch, including inactive ones.
  Choosing removal everywhere sets `enabled` to false and retains individual exclusions.
  Choosing keep everywhere clears those tools' exclusions and disables all targets with
  switches. The source cannot express mixed answers. Global enable preserves exclusions,
  including unsupported ones.
- **Immediate effects** are listed separately from later sync work. Foreign members stay
  unowned. If ordinary sync would change other native fields too, the policy edit leaves
  the existing member and baseline alone.
- **`remove-shared` checks every enabled tool first:** If one of them cannot be read, or has a server whose name differs only in upper or lower case, it is blocked. A server that you added to a tool yourself stays there.
- **Several versions:** If other tools hold another version of the server, `resolve` shows them and asks which one the shared config gets. The tool you named then gets that version too. A version is offered only if `promote` from that tool would be possible.

## Walkthrough: From OpenCode to All Tools

This walkthrough starts from an existing OpenCode setup with two MCP servers, imports them into `mcp.jsonc`, previews the plan, and syncs them to Claude Code, Codex, and Antigravity.

### 1. Starting OpenCode configuration

Suppose `~/.config/opencode/opencode.jsonc` already defines one local server (with a non-secret literal and an environment-variable reference) and one remote server (with a bearer token header):

```jsonc
{
  "$schema": "https://opencode.ai/config.json",
  "mcp": {
    "servers": {
      "demo-local": {
        "type": "local",
        "command": ["npx", "-y", "@example/mcp-server"],
        "environment": {
          "LOG_LEVEL": "info",
          "EXAMPLE_API_KEY": "{env:EXAMPLE_API_KEY}"
        }
      },
      "demo-remote": {
        "type": "remote",
        "url": "https://example.test/mcp",
        "headers": {
          "Authorization": "Bearer {env:EXAMPLE_TOKEN}"
        }
      }
    }
  }
}
```

### 2. Import into the shared source with `all-agents init`

Run:

```bash
all-agents init
```

`init` detects all installed tools, prints an import proposal listing `demo-local` and `demo-remote` (and adopting both entries for OpenCode), asks for confirmation (`Proceed with initialisation? [y/N]:`), takes a permanent safety snapshot of every detected tool's existing config files, and creates `config.toml` and `mcp.jsonc` in your config directory.

When other tools (Claude Code, Codex, Antigravity) are also installed but do not have those servers yet, `init` scopes each imported server to `"tools": ["opencode"]` so nothing is pushed to the other tools until you choose to share it:

<!-- example: mcp.jsonc -->
```jsonc
// Names only: no secrets. Reference environment variables with ${VAR_NAME}.
{
  "version": 1,
  "servers": {
    "demo-local": {
      "command": "npx",
      "args": [
        "-y",
        "@example/mcp-server"
      ],
      "env": {
        "LOG_LEVEL": "info"
      },
      "env_vars": [
        "EXAMPLE_API_KEY"
      ],
      "tools": [
        "opencode"
      ]
    },
    "demo-remote": {
      "url": "https://example.test/mcp",
      "headers": {
        "Authorization": "Bearer ${EXAMPLE_TOKEN}"
      },
      "tools": [
        "opencode"
      ]
    }
  }
}
```

To share both servers across all enabled tools, remove the `"tools": ["opencode"]` key from both entries in `mcp.jsonc`.

### 3. Preview with `all-agents sync --only mcp --dry-run`

Run a dry run focused on MCP servers (you can also run `all-agents sync --dry-run`, which additionally plans instructions and skills and lists `Unsupported` entries for future kinds `hooks`, `permissions`, and `memory`):

```bash
all-agents sync --only mcp --dry-run
```

With OpenCode already in sync and Claude Code, Codex, and Antigravity detected, the plan looks like this (`all-agents` prints your home directory as `~`; `claude` appears by its bare name when it is found on `PATH`, or by its full path when it comes from `ALL_AGENTS_CLAUDE_BIN` or a known install folder; path separators match your OS):

```text
Plan: 4 change(s), 0 conflict(s), 1 unsupported
To run:
  1. run claude mcp add-json demo-local '{"args": ["-y", "@example/mcp-server"], "command": "npx", "env": {"EXAMPLE_API_KEY": "${EXAMPLE_API_KEY}", "LOG_LEVEL": "info"}, "type": "stdio"}' -s user: add MCP server demo-local to Claude Code
     inverse: claude mcp remove demo-local -s user
  2. run claude mcp add-json demo-remote '{"headers": {"Authorization": "Bearer ${EXAMPLE_TOKEN}"}, "type": "http", "url": "https://example.test/mcp"}' -s user: add MCP server demo-remote to Claude Code
     inverse: claude mcp remove demo-remote -s user
  3. create file ~/.gemini/config/mcp_config.json [sensitive]: update the MCP servers: add demo-local
  4. create file ~/.codex/config.toml [sensitive]: update the MCP servers: add demo-local, demo-remote
Not supported by the tool (shown so the gap is visible):
  - agy mcp: demo-local: env_vars not stored (relies on agy passing its own environment to the server; unverified); demo-remote: not written, agy has no way to reference an environment variable in a header, and a header value must never be written as a literal
Dry run: nothing was written.
```

Notice that:

- OpenCode needs no changes because `init` adopted its existing matching entries.
- Tool commands come first, then shared source files, then the files and links of the tools. A command that fails therefore leaves every file as it was.
- Claude Code plans two `claude mcp add-json ... -s user` commands, each with its exact `remove` inverse.
- Codex and Antigravity each plan one atomic file edit marked `[sensitive]`.
- Antigravity's limits (`env_vars` on `demo-local` and `headers` on `demo-remote`) are shown upfront under `Not supported by the tool`.

### 4. Apply with `all-agents sync --only mcp`

When the plan looks right, apply it:

```bash
all-agents sync --only mcp
```

`all-agents` prints the same plan, asks `Apply 4 change(s)? [y/N]:`, applies the changes atomically with pre-write backups and journal entries, prints `applied operation <op-id>`, and re-plans to verify no pending changes remain.

Afterward, provided instructions and skills are also in sync, running `all-agents status` exits `0`: OpenCode, Claude Code, and Codex report `mcp: in sync`, while Antigravity reports overall `in sync` with `mcp: unsupported` repeating the two documented gaps. If you want to roll everything back (including removing the Claude Code servers via `claude mcp remove`), run `all-agents undo`.
