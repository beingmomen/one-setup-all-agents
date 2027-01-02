"""Codex adapter: global scope, instructions + MCP servers + skills.

Adapters detect, read and plan; they never write (docs/decisions/0008). Everything here returns
`Op` objects; the engine runs them. Settled by docs/decisions/0009 (interface), 0010 (engine) and
0012 (this adapter, and the shared skill links).

Where Codex keeps things (global scope)
---------------------------------------

    <codex home>/AGENTS.md        instructions (owned as one item, `INSTRUCTIONS_KEY`)
    <codex home>/config.toml      MCP servers: `[mcp_servers.<name>]` tables
    <home>/.agents/skills/<name>  skills (one link per skill, docs/decisions/0007)

`<codex home>` is `$CODEX_HOME` when it is set to an absolute path (read from `env.environ`, never
from the OS), else `<home>/.codex`. [docs: Codex's `find_codex_home` reads `CODEX_HOME`, ignores an
empty value, and refuses to start when the folder does not exist; an adapter cannot resolve a
relative value against Codex's working directory, so a relative one is ignored and `detect` warns.]
Skills are NOT under the Codex home: Codex reads `<home>/.agents/skills` (the folder OpenCode reads
too, so a skill is linked once for both tools) and the deprecated `$CODEX_HOME/skills`, which this
adapter does not manage. [docs: `ext/skills/src/host_roots.rs` in the Codex repository.]
`AGENTS.override.md` in the Codex home, when it is not empty, is read INSTEAD of `AGENTS.md`
[docs]; that makes the instructions this adapter writes ineffective, so `plan_instructions` adds a
`Conflict` for it (the override file is never touched).

MCP: `config.toml` is edited as text (`_core/toml_edit.py`)
------------------------------------------------------------

Only `[mcp_servers.<name>]` tables are touched. A table that is new or must change is written
inside a managed region (`# >>> one-setup-all-agents >>>` ... `# <<< ... <<<`) at the end of the
file; everything else (other tables, comments, key order, the BOM and CRLF line endings) stays as
it was. A table that changes loses the comments that sat inside it. Before an op is returned, the
edit is tried on the bytes it will receive and the result is parsed back and compared (`tomllib`):
if the file cannot be edited safely (it does not parse, a bare `[mcp_servers]` table, a server
defined as an inline table, nested tables below the server) each affected server is reported as a
`Conflict` and nothing is written.

Entry format (all keys verified in the Codex configuration source, `mcp_types.rs`):

    [mcp_servers.<name>]                       stdio
    command = "npx"   args = ["-y", "pkg"]   cwd = "..."
    enabled = false                             (only when disabled)
    startup_timeout_sec = 60
    env_vars = ["TOKEN"]                        names of variables Codex passes on
    [mcp_servers.<name>.env]                    literal NON-secret values
    MODE = "test"

    [mcp_servers.<name>]                       http
    url = "https://..."
    bearer_token_env_var = "TOKEN"              Authorization: Bearer <value of TOKEN>
    [mcp_servers.<name>.env_http_headers]       header name -> variable name, whole value
    X-Demo = "DEMO_VAR"

A secret is referenced by variable NAME only, in Codex's own way: `env_vars`, `bearer_token_env_var`
and `env_http_headers`. Codex expands nothing inside `env` or `args`, so a literal is only a
literal. A header can be written only as the whole value of a variable or as `Authorization:
Bearer <variable>`; any other header form makes the server "not written" (reported, never faked).
A literal `http_headers` of the user's is not part of the neutral model and is left alone.

Ownership of an entry's keys: `command`, `args`, `url`, `env`, `env_vars`, `cwd`, `enabled`,
`bearer_token_env_var`, `env_http_headers`, and `startup_timeout_sec` only when the source sets one
(a timeout the user added by hand to an owned server survives; the source saying nothing is "no
opinion"). Every other key of the user's entry (`tool_timeout_sec`, `required`, `http_headers`,
...) is kept. "Equal" means equal on those keys with Codex's defaults filled in, so an equal entry
of the user's is left alone. An entry all-agents did not create that holds a literal
`http_headers` is a `Conflict` instead (left alone; the value is never shown).

What Codex cannot store is reported as `Unsupported` (never dropped silently): for an http server
`command`, `args`, `env`, `env_vars`, `cwd`; for a stdio server `headers`. `auth` is documentation
only and is not written. `enabled` and `startup_timeout_sec` ARE stored natively.

Windows launchers (`npx`, `npm`, `pnpm`, `yarn`) are written with the `.cmd` suffix (plan
decision, same as OpenCode); reading strips it again, so the neutral view is the same on every
platform. Codex resolves the program through `PATHEXT` itself [docs: `program_resolver`], so the
plain name would also work; the suffix is kept for a consistent global config. [UNVERIFIED with a
live tool in this repository.]

Not verified: that Codex follows skill symlinks on Linux and macOS (0007 open point), `CODEX_HOME`
on Linux and macOS with a live tool, and anything on macOS at all (CI only).
"""

from __future__ import annotations

import json
import os
import re
import tomllib
from collections.abc import Mapping, Sequence
from copy import deepcopy
from dataclasses import dataclass, replace
from functools import lru_cache
from pathlib import Path
from typing import ClassVar

from .._core import toml_edit
from .._core.mask import env_value_looks_secret, looks_like_credential, mask_name
from ..engine.fsops import entry_key, resolved, same_target
from ..model import (
    INSTRUCTIONS_KEY,
    UNKNOWN,
    Conflict,
    Detection,
    EditFile,
    Env,
    HeaderRef,
    ImportNote,
    Instructions,
    ItemRef,
    Kind,
    LeftOut,
    McpServer,
    Op,
    Owned,
    OwnedView,
    Paths,
    Scope,
    SkillRef,
    Unknown,
    Unsupported,
    VersionProbe,
)
from ._common import (
    decode_text,
    describe_items,
    encode_text,
    entry_view,
    find_binary,
    is_absolute,
    left_out,
    linked_skill_view,
    parse_version,
    plan_skill_links,
    plan_whole_file_instructions,
    planned_in_file,
    read_skill_dir,
    sha256_hex,
    stored_item,
    stored_keys,
    switch_change,
)
from ._common import native_equal as _native_equal
from .base import ConfigUnreadable, ToolAdapter

CONFIG_HOME_ENV = "CODEX_HOME"
BINARY = "codex"
#: What `--version` prints, as measured: `codex-cli 0.146.0`.
VERSION_BANNER = r"\bcodex-cli\s+v?(\d\S*)"
DEFAULT_DIR = ".codex"
CONFIG_FILE = "config.toml"
INSTRUCTIONS_FILE = "AGENTS.md"
OVERRIDE_FILE = "AGENTS.override.md"

#: Launchers that Windows resolves only with a `.cmd` suffix (same set as OpenCode).
WIN_SHIMS = frozenset({"npx", "npm", "pnpm", "yarn"})

#: The comparison rules of `owned_view`; the timeout counts only when the source sets one.
_BASIS, _WITH_TIMEOUT = "codex/mcp/1", "+timeout"

#: Keys of an MCP table that this adapter writes. Any other key of the user's table is kept.
#: `startup_timeout_sec` is owned only when the source sets one (see `_patched`).
_OWNED_KEYS = frozenset(
    {
        "command",
        "args",
        "url",
        "env",
        "env_vars",
        "cwd",
        "enabled",
        "bearer_token_env_var",
        "env_http_headers",
        "startup_timeout_sec",
    }
)

_VAR = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*\Z")
_HEADER_NAME = re.compile(r"^[A-Za-z0-9!#$%&'*+.^_`|~-]+\Z")
#: What `codex mcp add` accepts as a server name [docs: `validate_server_name`].
_SERVER_NAME = re.compile(r"^[A-Za-z0-9_:@/.-]+\Z")


# -- paths -------------------------------------------------------------------------------------


def codex_home_warning(env: Env) -> str | None:
    """Why `CODEX_HOME` is ignored (None when it is unset, empty or usable)."""
    value = env.environ.get(CONFIG_HOME_ENV)
    if value and not is_absolute(value, env.platform):
        return (
            f"{CONFIG_HOME_ENV} is not an absolute path; it is ignored here, "
            "because Codex would resolve it against its own working directory"
        )
    return None


def codex_home(env: Env) -> Path:
    """`$CODEX_HOME` (absolute only) or `<home>/.codex`, on every platform."""
    value = env.environ.get(CONFIG_HOME_ENV)
    if value and is_absolute(value, env.platform):
        return Path(value)
    return Path(env.home) / DEFAULT_DIR


def config_file(env: Env) -> Path:
    return codex_home(env) / CONFIG_FILE


def skills_dir(env: Env) -> Path:
    return Path(env.home) / ".agents" / "skills"


# -- reading the config file -------------------------------------------------------------------


@dataclass(frozen=True)
class _Config:
    path: Path
    raw: bytes | None  # None: the file does not exist
    doc: dict  # the whole parsed document ({} when there is none)
    servers: dict  # every member of `mcp_servers`, by name

    @property
    def blank(self) -> bool:
        return self.raw is None or not self.raw.strip()


@lru_cache(maxsize=2)  # pure: `status` asks for one server at a time; never change the result
def _parse(raw: bytes, name: str) -> dict:
    try:
        text, _bom, _crlf = decode_text(raw)
        doc = tomllib.loads(text)
    except (UnicodeDecodeError, ValueError) as exc:  # TOMLDecodeError is a ValueError
        raise ConfigUnreadable(f"cannot parse {name} as TOML ({exc})") from exc
    except RecursionError as exc:
        raise ConfigUnreadable(f"cannot parse {name} as TOML (it is nested too deep)") from exc
    return doc


def load_config(path: Path) -> _Config:
    """Parse the file (read-only). Raises `ConfigUnreadable` with a reason that has no content."""
    path = Path(path)
    return parse_config(path, path.read_bytes() if path.is_file() else None)


def parse_config(path: Path, raw: bytes | None) -> _Config:
    """What `raw` holds, as the content of the file at `path`; None: there is no such file."""
    if raw is None:
        return _Config(path, None, {}, {})
    if not raw.strip():
        return _Config(path, raw, {}, {})
    doc = _parse(raw, path.name)
    return _Config(path, raw, doc, dict(_servers(doc)))


def _servers(doc: dict) -> dict:
    servers = doc.get("mcp_servers", {})
    if not isinstance(servers, dict):
        raise ConfigUnreadable('"mcp_servers" is not a table')
    return servers


# -- neutral model <-> Codex table ---------------------------------------------------------------


def _canon_command(command: object) -> object:
    """A command with the Windows `.cmd` suffix removed from a launcher shim."""
    if isinstance(command, str) and command.lower().endswith(".cmd"):
        if command[:-4].lower() in WIN_SHIMS:
            return command[:-4]
    return command


def _bearer(scheme: str | None) -> bool:
    return scheme is not None and scheme.lower() == "bearer"


def _canon_headers(headers: Sequence[HeaderRef]) -> tuple[HeaderRef, ...]:
    """Headers as Codex stores them: one spelling of `Authorization: Bearer`, sorted by name."""
    out = []
    for h in headers:
        if h.name.lower() == "authorization" and _bearer(h.scheme):
            h = HeaderRef("Authorization", h.env_var, "Bearer")
        out.append(h)
    return tuple(sorted(out, key=lambda h: (h.name, h.env_var)))


def _canon_server(server: McpServer) -> McpServer:
    server = replace(server, headers=_canon_headers(server.headers))
    if server.command:
        server = replace(server, command=_canon_command(server.command))
    return server


def _fatal(name: str, server: McpServer) -> str | None:
    """Why this server cannot be written to Codex at all (None: it can)."""
    if not _SERVER_NAME.match(name):
        return f"{mask_name(name)!r} is not a server name Codex accepts"
    if not server.url and not server.command:
        return "it has neither a command nor a url"
    for var in server.env_vars:
        if not _VAR.match(var):
            return f"variable name {mask_name(var)!r} is not a valid environment variable name"
    seen: set[str] = set()
    for header in server.headers:
        if not _HEADER_NAME.match(header.name):
            return f"header name {mask_name(header.name)!r} is not a valid HTTP header name"
        if not _VAR.match(header.env_var):
            return (
                f"variable name {mask_name(header.env_var)!r} is not a valid environment "
                "variable name"
            )
        if header.name.lower() in seen:
            return f"header {mask_name(header.name)} appears twice"
        seen.add(header.name.lower())
        authorization = header.name.lower() == "authorization"
        if header.scheme is not None and not (authorization and _bearer(header.scheme)):
            return (
                "Codex reads a header from a variable only as the whole value or as "
                f"`Authorization: Bearer ${{NAME}}` (header {mask_name(header.name)})"
            )
    return None


def _timeout_fits(seconds: int | float) -> bool:
    """Whether Codex can hold the timeout (read back as at most a signed 64-bit integer)."""
    return seconds <= _MAX_SECONDS


def _lost_fields(server: McpServer) -> list[str]:
    """Fields of a writable server that the Codex format has no place for."""
    lost = _lost_by_transport(server)
    timeout = server.startup_timeout_sec
    if timeout is not None and not _timeout_fits(timeout):
        lost.append("startup_timeout_sec (too large)")
    return lost


def _lost_by_transport(server: McpServer) -> list[str]:
    if server.url:
        return [
            f
            for f, present in (
                ("command", server.command),
                ("args", server.args),
                ("env", server.env),
                ("env_vars", server.env_vars),
                ("cwd", server.cwd),
            )
            if present
        ]
    return ["headers"] if server.headers else []


def encode_server(server: McpServer, *, windows: bool) -> dict:
    """The Codex table for `server`. Holds variable NAMES only, never a secret value."""
    entry: dict = {}
    if server.url:
        entry["url"] = server.url
        for header in server.headers:
            if header.name.lower() == "authorization" and _bearer(header.scheme):
                entry["bearer_token_env_var"] = header.env_var
            else:
                entry.setdefault("env_http_headers", {})[header.name] = header.env_var
    else:
        command = server.command or ""
        if windows and command in WIN_SHIMS:
            command += ".cmd"
        entry["command"] = command
        entry["args"] = list(server.args)
        if server.cwd:
            entry["cwd"] = server.cwd
        if server.env_vars:
            entry["env_vars"] = list(server.env_vars)
        if server.env:
            entry["env"] = dict(server.env)
    if not server.enabled:
        entry["enabled"] = False
    if server.startup_timeout_sec is not None and _timeout_fits(server.startup_timeout_sec):
        entry["startup_timeout_sec"] = server.startup_timeout_sec
    return entry


#: The largest TOML integer (a signed 64-bit value); a larger one is not imported.
_MAX_SECONDS = 2**63 - 1


def _seconds(value: object) -> int | None:
    """A timeout as the neutral model holds it: whole seconds (Codex also takes fractions)."""
    if isinstance(value, bool):
        return None
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    if isinstance(value, int) and 0 < value <= _MAX_SECONDS:
        return value
    return None  # not positive whole seconds in range: not imported, so `init` is not blocked


def _names(value: object) -> list[str]:
    """Variable names of an `env_vars` list: plain names and `{name, source = "local"}` tables."""
    out = []
    for item in value if isinstance(value, list) else ():
        if isinstance(item, str):
            out.append(item)
        elif isinstance(item, dict) and isinstance(item.get("name"), str):
            if item.get("source") in (None, "local"):
                out.append(item["name"])
    return out


def _strings(value: object) -> list[str]:
    return [v for v in value if isinstance(v, str)] if isinstance(value, list) else []


def decode_server(name: str, entry: Mapping) -> McpServer:
    """The neutral view of a Codex table (the user's included).

    Lossy on purpose where the model cannot carry a value: a literal `http_headers`, a secret-
    looking literal in `env`, an `env_vars` entry for the remote side. Those are skipped here;
    they are never copied into the neutral model.
    """
    enabled = entry.get("enabled") is not False
    timeout = _seconds(entry.get("startup_timeout_sec"))
    url = entry.get("url")
    if isinstance(url, str) and url:
        headers = []
        bearer = entry.get("bearer_token_env_var")
        if _valid_var(bearer):
            headers.append(HeaderRef("Authorization", bearer, "Bearer"))
        refs = entry.get("env_http_headers")
        for key, var in refs.items() if isinstance(refs, dict) else ():
            if not _credential_ref(key, var):
                headers.append(HeaderRef(str(key), var, None))
        return McpServer(
            name=name,
            url=url,
            headers=_canon_headers(headers),
            enabled=enabled,
            startup_timeout_sec=timeout,
        )
    passed = [n for n in _names(entry.get("env_vars")) if _valid_var(n)]
    literals: list[tuple[str, str]] = []
    env = entry.get("env")
    for key, value in env.items() if isinstance(env, dict) else ():
        if not isinstance(value, str) or key in passed:
            continue
        if env_value_looks_secret(str(key), value):
            continue
        literals.append((str(key), value))
    command = entry.get("command")
    return McpServer(
        name=name,
        command=_canon_command(command) if isinstance(command, str) and command else None,
        args=tuple(_strings(entry.get("args"))),
        env_vars=tuple(passed),
        env=tuple(literals),
        cwd=entry.get("cwd") if isinstance(entry.get("cwd"), str) else None,
        enabled=enabled,
        startup_timeout_sec=timeout,
    )


def _entry_shaped(value: object) -> bool:
    return isinstance(value, dict) and ("command" in value or "url" in value)


# -- comparing and patching a table ------------------------------------------------------------


def _canon_entry(entry: Mapping, *, timeout: bool) -> dict:
    """The owned keys of a table with Codex's defaults filled in: what 'equal' is measured on."""

    def text(key: str) -> object:
        value = entry.get(key)
        return value if isinstance(value, str) and value else None

    def table(key: str) -> object:
        value = entry.get(key)
        if value is None:
            return {}
        return dict(value) if isinstance(value, dict) else value  # a bad value stays visible

    out = {
        "command": _canon_command(text("command")),
        "args": _strings(entry.get("args")) if _list_or_none(entry.get("args")) else entry["args"],
        "url": text("url"),
        "cwd": text("cwd"),
        "env": table("env"),
        "env_vars": _env_vars_view(entry.get("env_vars")),
        "enabled": _switch(entry.get("enabled")),
        "bearer_token_env_var": text("bearer_token_env_var"),
        "env_http_headers": table("env_http_headers"),
    }
    if timeout:
        raw = entry.get("startup_timeout_sec")
        # a boolean is no timeout (`true == 1` in Python must not make it equal)
        out["startup_timeout_sec"] = None if isinstance(raw, bool) else raw
    return out


def _read_view(entry: Mapping) -> dict:
    """The owned keys for `mcp_left_out`: also what `_canon_entry` does not compare counts."""
    return {
        **_canon_entry(entry, timeout=False),
        "args": entry.get("args"),
        "startup_timeout_sec": entry.get("startup_timeout_sec"),
    }


def _list_or_none(value: object) -> bool:
    return value is None or isinstance(value, list)


def _env_vars_view(value: object) -> object:
    """`env_vars` as compared: the names read (an item the reader skips, such as a remote one, is
    not compared; `plan_mcp` refuses to change an owned server that holds one, so it is never
    lost); a value that is not a list stays as it is."""
    if value is None:
        return []
    return [n for n in _names(value) if _valid_var(n)] if isinstance(value, list) else value


def _read_item(item: object) -> bool:
    """Whether `decode_server` reads this `env_vars` item (a local, valid, non-credential name)."""
    names = _names([item])
    return bool(names) and _valid_var(names[0])


def _local_name(item: object) -> bool:
    """Whether an `env_vars` item names a local variable (a string, or a table whose source is
    local), as opposed to a remote-source table."""
    if isinstance(item, str):
        return True
    return (
        isinstance(item, dict)
        and isinstance(item.get("name"), str)
        and item.get("source") in (None, "local")
    )


def _skipped_env_vars(value: object) -> list:
    """The `env_vars` items the reader does not read (a remote source, a malformed item, a name
    that is not valid or is itself a credential)."""
    return [i for i in value if not _read_item(i)] if isinstance(value, list) else []


def _switch(value: object) -> object:
    """`enabled` as compared: missing is True; a non-boolean stays distinct from both booleans."""
    if value is None:
        return True
    return value if isinstance(value, bool) else ("not a boolean", value)


def _same(old: Mapping, fresh: Mapping) -> bool:
    timeout = "startup_timeout_sec" in fresh
    return _canon_entry(old, timeout=timeout) == _canon_entry(fresh, timeout=timeout)


def _valid_var(value: object) -> bool:
    """A variable name Codex can read and the source can hold (not itself a credential)."""
    return isinstance(value, str) and bool(_VAR.match(value)) and not looks_like_credential(value)


def _credential_ref(header: object, var: object) -> bool:
    """A header reference that is never read: a credential-shaped header name, or a variable that
    is not a valid, non-credential name."""
    return looks_like_credential(header) or not _valid_var(var)


def _has_literal_headers(entry: Mapping) -> bool:
    refs = entry.get("env_http_headers")
    bearer = entry.get("bearer_token_env_var")
    if refs is not None and not isinstance(refs, Mapping):
        return True
    if isinstance(refs, Mapping) and any(_credential_ref(k, v) for k, v in refs.items()):
        return True
    if bearer is not None and not _valid_var(bearer):
        return True
    headers = entry.get("http_headers")
    if headers is None:
        return False
    return not isinstance(headers, Mapping) or bool(headers)


def _patched(old: Mapping, fresh: Mapping) -> dict:
    """`old` with the keys this adapter owns replaced by `fresh`; the user's other keys stay."""
    owned = _OWNED_KEYS - (set() if "startup_timeout_sec" in fresh else {"startup_timeout_sec"})
    new = {k: v for k, v in old.items() if k not in owned}
    new.update(fresh)
    return new


# -- the edit of the config file ---------------------------------------------------------------


@dataclass(frozen=True)
class _McpEdit:
    """Everything the transform needs; computed at plan time from the bytes it will receive."""

    upserts: tuple[tuple[str, dict], ...] = ()  # new tables and replaced tables, whole
    removes: tuple[str, ...] = ()

    @property
    def empty(self) -> bool:
        return not (self.upserts or self.removes)

    @property
    def names(self) -> list[str]:
        return [*(n for n, _ in self.upserts), *self.removes]


def _apply_edit(current: bytes | None, spec: _McpEdit) -> bytes:
    """The pure transform of the config file. Raises `ValueError` if the result is not as meant."""
    if current is None or not current.strip():
        text, bom, crlf, old_doc = "", False, False, {}
    else:
        text, bom, crlf = decode_text(current)
        old_doc = _parse(current, "the file")
    try:
        new_text = toml_edit.edit(text, list(spec.removes), [(n, e, None) for n, e in spec.upserts])
    except toml_edit.TomlEditError as exc:
        raise ValueError(f"cannot edit the Codex config ({exc})") from exc
    _check_result(old_doc, new_text, spec)
    return encode_text(new_text, bom, crlf)


def _without(doc: dict, names: Sequence[str]) -> dict:
    out = dict(doc)
    servers = {k: v for k, v in _servers(doc).items() if k not in names}
    if servers:
        out["mcp_servers"] = servers
    else:
        out.pop("mcp_servers", None)
    return out




def _holds(doc: dict, spec: _McpEdit) -> bool:
    servers = _servers(doc)
    return all(_native_equal(servers.get(n), table) for n, table in spec.upserts) and all(
        n not in servers for n in spec.removes
    )


def _postcondition(raw: bytes, spec: _McpEdit) -> bool:
    try:
        return _holds(_parse(raw, "the file"), spec)
    except ConfigUnreadable:
        return False


def _check_result(old_doc: dict, new_text: str, spec: _McpEdit) -> None:
    """Fail (so nothing is written) if the edited text is not what the plan meant."""
    try:
        new_doc = tomllib.loads(new_text)
    except ValueError as exc:
        raise ValueError(f"the edited Codex config does not parse ({exc})") from exc
    if not _native_equal(_without(new_doc, spec.names), _without(old_doc, spec.names)):
        raise ValueError("the edit would change something other than the planned servers")
    if not _holds(new_doc, spec):
        raise ValueError("the edited Codex config does not hold the planned servers")


_SKILL_BASIS = "codex/skill-switch/1"


def _skill_settings(doc: dict) -> list[dict]:
    skills = doc.get("skills", {})
    settings = skills.get("config", []) if isinstance(skills, dict) else None
    if not isinstance(settings, list) or any(
        not isinstance(row, dict) or not isinstance(row.get("path"), str) for row in settings
    ):
        raise ConfigUnreadable("the skill settings in config.toml cannot be read")
    return settings


def _skill_setting(
    settings: Sequence[dict], path: Path, planned_entries: Mapping[str, Path] | None = None
) -> dict | None:
    """Codex recognizes the link, its target, and aliases of its containing folder."""
    if not settings:
        return None
    key = entry_key(path.parent)
    # Resolve both sides against the same plan. A user setting may name a
    # different link that does not exist yet or is about to change targets.
    entries = planned_entries or {}
    effective = entries.get(key, path.parent) / path.name
    matches = []
    for row in settings:
        other = Path(row["path"])
        if os.path.normcase(other.name) != os.path.normcase(path.name):
            continue
        if not other.is_absolute():
            if other.parent.name == path.parent.name or other.parent == Path("."):
                raise ConfigUnreadable(
                    "a relative skill setting makes the effective switch ambiguous"
                )
            continue
        try:
            other_key = entry_key(other.parent)
            target = entries.get(other_key, other.parent) / other.name
            same = other_key == key or same_target(target, effective)
        except ValueError:
            raise ConfigUnreadable("a skill setting has an invalid path") from None
        if same:
            matches.append(row)
    if len(matches) > 1 or (matches and type(matches[0].get("enabled")) is not bool):
        raise ConfigUnreadable("the effective skill switch is ambiguous in config.toml")
    return matches[0] if matches else None


def _skill_member(row: dict | None) -> bytes | None:
    if row is None:
        return None
    # Only the exact shape that the adapter writes can agree with its owned view.
    if row.keys() != {"path", "enabled"}:
        return b"extended skill setting"
    return json.dumps(row, sort_keys=True).encode("ascii")


def _without_skill_settings(doc: dict, paths: frozenset[str]) -> dict:
    copy = dict(doc)
    skills = dict(copy.pop("skills", {}))
    rest = [row for row in skills.pop("config", []) if row["path"] not in paths]
    if rest:
        skills["config"] = rest
    if skills:
        copy["skills"] = skills
    return copy


@dataclass(frozen=True)
class _SkillEdit:
    adds: tuple[str, ...]
    removes: tuple[str, ...]

    def holds(self, doc: dict) -> bool:
        paths = set(self.adds) | set(self.removes)
        return [row for row in _skill_settings(doc) if row["path"] in paths] == [
            {"path": path, "enabled": False} for path in self.adds
        ]

    def postcondition(self, raw: bytes) -> bool:
        try:
            return self.holds(_parse(raw, CONFIG_FILE))
        except ConfigUnreadable:
            return False

    def transform(self, raw: bytes | None) -> bytes:
        text, bom, crlf = decode_text(raw or b"")
        if encode_text(text, bom, crlf) != (raw or b""):
            raise ValueError("config.toml mixes line endings")
        before = _parse(raw or b"", CONFIG_FILE)
        _skill_settings(before)
        try:
            text = toml_edit.edit(
                text, (), (), skill_disable=self.adds, remove_skill_disable=self.removes
            )
        except toml_edit.TomlEditError as exc:
            raise ValueError(str(exc)) from exc
        after = encode_text(text, bom, crlf)
        doc = _parse(after, CONFIG_FILE)
        paths = frozenset((*self.adds, *self.removes))
        if not self.holds(doc) or not _native_equal(
            _without_skill_settings(before, paths), _without_skill_settings(doc, paths)
        ):
            raise ValueError("the edit would change settings outside the planned skills")
        return after


# -- the adapter ---------------------------------------------------------------------------------


def parse_version_output(output: str) -> str | None:
    return parse_version(output, prefer=VERSION_BANNER)


class CodexAdapter(ToolAdapter):
    mcp_atomic_replace: ClassVar[bool] = True
    mcp_disable_supported: ClassVar[bool] = True
    skill_disable_supported: ClassVar[bool] = True
    id: ClassVar[str] = "codex"
    label: ClassVar[str] = "Codex"
    capabilities: ClassVar[frozenset[Kind]] = frozenset({Kind.INSTRUCTIONS, Kind.MCP, Kind.SKILLS})

    # -- discovery ---------------------------------------------------------------------------

    override_env_names = (CONFIG_HOME_ENV,)

    def plan_hooks(self, env, scope, desired, owned):
        from ._hooks import plan

        return plan(
            self, env, scope, desired, owned, codex_home(env) / "hooks.json",
            hint=" (review hook trust in the CLI)",
        )

    def session_context(self, event, environ):
        return (
            event.get("hook_event_name") == "SessionStart"
            and event.get("source") in ("startup", "resume")
            and "agent_id" not in event
        )

    def render_notice(self, message):
        return json.dumps({"systemMessage": message})

    def detect(self, env: Env) -> Detection:
        root = codex_home(env)
        found = find_binary(env, BINARY)
        binary = found.path if found else None
        warnings = []
        bad = codex_home_warning(env)
        if bad:
            warnings.append(bad)
        elif env.environ.get(CONFIG_HOME_ENV) and not root.is_dir():
            warnings.append(
                f"{CONFIG_HOME_ENV} points to a folder that does not exist; "
                "Codex refuses to start until it does"
            )
        if self._override_active(env):
            warnings.append(
                f"{OVERRIDE_FILE} exists in the Codex home and is read instead of "
                f"{INSTRUCTIONS_FILE}"
            )
        return Detection(
            installed=binary is not None or root.is_dir(),
            binary=binary,
            binary_source=found.source if found else None,
            version=None,  # reading it would start the program; detect() must stay read-only
            config_roots=(root,),
            warnings=tuple(warnings),
        )

    def version_probe(self, env: Env, binary: Path) -> VersionProbe | None:
        return VersionProbe((str(binary), "--version"), parse_version_output)

    def paths(self, env: Env, scope: Scope) -> Paths:
        if scope is not Scope.GLOBAL:
            return Paths()
        return Paths(
            instructions=codex_home(env) / INSTRUCTIONS_FILE,
            mcp=config_file(env),
            skills_dir=skills_dir(env),
        )

    # -- reading -----------------------------------------------------------------------------

    def read_instructions(self, env: Env, scope: Scope) -> Instructions | None:
        path = self.paths(env, scope).instructions
        if path is None or not path.is_file():
            return None
        return Instructions(path=path, text=path.read_bytes().decode("utf-8", errors="replace"))

    def read_mcp(self, env: Env, scope: Scope) -> dict[str, McpServer]:
        """The servers in `config.toml`. Raises `ConfigUnreadable` if it cannot be parsed."""
        path = self.paths(env, scope).mcp
        if path is None:
            return {}
        config = load_config(path)
        return {
            name: decode_server(name, entry)
            for name, entry in config.servers.items()
            if _entry_shaped(entry)
        }

    def import_notes(self, env: Env, scope: Scope = Scope.GLOBAL) -> list[ImportNote]:
        path = self.paths(env, scope).mcp
        if path is None or not path.is_file():
            return []
        try:
            config = load_config(path)
        except ConfigUnreadable:
            return []
        notes: list[ImportNote] = []
        for name, entry in sorted(config.servers.items()):
            if not isinstance(entry, Mapping):
                continue
            http_headers = entry.get("http_headers")
            if http_headers is not None and not isinstance(http_headers, Mapping):
                notes.append(
                    ImportNote(tool=self.id, server=name, field="header", name="http_headers")
                )
            if isinstance(http_headers, Mapping):
                for key in sorted(http_headers.keys()):
                    notes.append(
                        ImportNote(
                            tool=self.id,
                            server=name,
                            field="header",
                            name=str(key),
                        )
                    )
            refs = entry.get("env_http_headers")
            if refs is not None and not isinstance(refs, Mapping):
                notes.append(
                    ImportNote(tool=self.id, server=name, field="header", name="env_http_headers")
                )
            for key in sorted(refs) if isinstance(refs, Mapping) else ():
                if _credential_ref(key, refs[key]):  # never read: a name is a credential
                    notes.append(ImportNote(tool=self.id, server=name, field="header", name=key))
            bearer = entry.get("bearer_token_env_var")
            if bearer is not None and not _valid_var(bearer):
                notes.append(
                    ImportNote(tool=self.id, server=name, field="header", name="Authorization")
                )
            raw_vars = entry.get("env_vars")
            if raw_vars is not None and not isinstance(raw_vars, list):
                notes.append(ImportNote(tool=self.id, server=name, field="env", name="env_vars"))
            passed = [n for n in _names(raw_vars) if _valid_var(n)]  # as decode_server
            for i, item in enumerate(raw_vars if isinstance(raw_vars, list) else (), 1):
                # what `decode_server` keeps of this item (a remote one: nothing); a note names it
                # by position, since its text may be a secret
                if not _read_item(item):
                    notes.append(
                        ImportNote(tool=self.id, server=name, field="env", name=f"env_vars[{i}]")
                    )
            env_map = entry.get("env")
            if env_map is not None and not isinstance(env_map, Mapping):
                notes.append(ImportNote(tool=self.id, server=name, field="env", name="env"))
            if isinstance(env_map, Mapping):
                for key, value in sorted(env_map.items()):
                    # what `decode_server` drops gets a note: a non-string or secret-looking
                    # value, and a literal that overrides a passed `env_vars` name (Codex applies
                    # `env` after the inherited variables, so `sync` would lose that override)
                    if (
                        key in passed
                        or not isinstance(value, str)
                        or env_value_looks_secret(str(key), value)
                    ):
                        notes.append(
                            ImportNote(tool=self.id, server=name, field="env", name=str(key))
                        )
        return notes

    def read_skills(self, env: Env, scope: Scope) -> list[SkillRef]:
        return read_skill_dir(self.paths(env, scope).skills_dir)

    # -- one item, for `status` (docs/decisions/0024) ----------------------------------------------

    def raw_member(
        self, env: Env, scope: Scope, kind: Kind, key: str
    ) -> bytes | None | Unknown:
        paths = self.paths(env, scope)
        if kind is Kind.SKILL_SWITCHES and scope is Scope.GLOBAL:
            try:
                raw = paths.mcp.read_bytes() if paths.mcp.is_file() else b""
                doc = _parse(raw, CONFIG_FILE)
                file = paths.skills_dir / key / "SKILL.md"
                return _skill_member(_skill_setting(_skill_settings(doc), file))
            except (ConfigUnreadable, OSError):
                return UNKNOWN
        return stored_item(paths, kind, key, lambda path: load_config(path).servers)

    def switch_only(self, env, before, after, enabled):
        key = "enabled"
        return switch_change(before, after, enabled, key)

    def planned_member(
        self, env: Env, scope: Scope, name: str, ops: Sequence[Op]
    ) -> bytes | None | Unknown:
        path = self.paths(env, scope).mcp
        ref = ItemRef(self.id, Kind.MCP, name)
        return planned_in_file(path, ref, ops, lambda path, raw: parse_config(path, raw).servers)

    def raw_keys(self, env: Env, scope: Scope, kind: Kind) -> frozenset[str] | Unknown:
        paths = self.paths(env, scope)
        return stored_keys(paths, kind, lambda path: load_config(path).servers)

    def owned_view(self, env, scope, kind, key, *, member, desired) -> OwnedView:
        if kind is Kind.MCP:
            fresh = None
            if desired is not None and not _fatal(key, desired):
                fresh = encode_server(desired, windows=env.platform == "windows")
            timeout = fresh is not None and "startup_timeout_sec" in fresh  # see `_same`
            basis = _BASIS + _WITH_TIMEOUT if timeout else _BASIS
            return entry_view(basis, member, fresh, lambda e: _canon_entry(e, timeout=timeout))
        if kind is Kind.SKILLS and scope is Scope.GLOBAL:
            return linked_skill_view(member, desired, skills_dir(env) / key)
        if kind is Kind.SKILL_SWITCHES and scope is Scope.GLOBAL:
            wanted = None if desired is None else _skill_member(
                {"path": str(skills_dir(env) / key / "SKILL.md"), "enabled": False}
            )
            return OwnedView(_SKILL_BASIS, member, wanted)
        return super().owned_view(env, scope, kind, key, member=member, desired=desired)

    def local_view(self, env, scope, kind, key, *, member, basis) -> bytes | None | Unknown:
        if kind is Kind.MCP and isinstance(member, bytes) and basis == _BASIS:
            entry = json.loads(member)  # the shared config sets a timeout now, for the first time
            if isinstance(entry, dict) and entry.get("startup_timeout_sec") is not None:
                return UNKNOWN
        if kind is Kind.MCP and basis in (_BASIS, _BASIS + _WITH_TIMEOUT):
            timeout = basis != _BASIS
            return entry_view(
                basis, member, None, lambda e: _canon_entry(e, timeout=timeout)
            ).local
        return super().local_view(env, scope, kind, key, member=member, basis=basis)

    # -- planning ----------------------------------------------------------------------------

    def plan_instructions(self, env: Env, scope: Scope, desired: str, owned: Owned) -> list[Op]:
        if scope is not Scope.GLOBAL:
            return [self._project_unsupported(Kind.INSTRUCTIONS)]
        path = self.paths(env, scope).instructions
        ops = plan_whole_file_instructions(self.id, path, desired, owned)
        if self._override_active(env):
            reason = (
                f"{OVERRIDE_FILE} exists and is read instead of {INSTRUCTIONS_FILE}, so these "
                "instructions are not in effect; the override file is left alone"
            )
            ops.append(
                Conflict(
                    self.id,
                    Kind.INSTRUCTIONS,
                    INSTRUCTIONS_KEY,
                    reason,
                    codex_home(env) / OVERRIDE_FILE,
                )
            )
        return ops

    def plan_mcp(
        self, env: Env, scope: Scope, desired: Mapping[str, McpServer], owned: Owned
    ) -> list[Op]:
        if scope is not Scope.GLOBAL:
            return [self._project_unsupported(Kind.MCP)]
        path = self.paths(env, scope).mcp
        try:
            config = load_config(path)
        except ConfigUnreadable as exc:
            return self._refuse(path, desired, owned, str(exc))
        windows = env.platform == "windows"
        ops: list[Op] = []
        gaps: list[str] = []
        upserts: list[tuple[str, dict]] = []
        claimed: list[str] = []
        for name, server in desired.items():
            old = config.servers.get(name)
            if name not in owned and isinstance(old, dict) and _has_literal_headers(old):
                reason = (
                    "an MCP server with this name exists with literal http_headers and was not "
                    "created by all-agents; left alone"
                )
                ops.append(Conflict(self.id, Kind.MCP, name, reason, path))
                continue
            fatal = _fatal(name, server)
            if fatal:
                gaps.append(f"{name}: not written, {fatal}")
                continue
            lost = _lost_fields(server)
            if lost:
                gaps.append(f"{name}: {', '.join(lost)} not stored")
            fresh = encode_server(server, windows=windows)
            if name not in config.servers:
                upserts.append((name, fresh))
                claimed.append(name)
                continue
            if (
                name not in owned
                and isinstance(old, dict)
                and any(_local_name(i) for i in _skipped_env_vars(old.get("env_vars")))
            ):
                reason = (
                    "an MCP server with this name exists with an env_vars name that was not "
                    "imported and was not created by all-agents; left alone"
                )
                ops.append(Conflict(self.id, Kind.MCP, name, reason, path))
                continue
            if isinstance(old, dict) and _same(old, fresh):
                continue  # already as wanted (an identical entry of the user's is left alone too)
            if name not in owned:
                reason = "an MCP server with this name exists and was not created by all-agents"
                ops.append(Conflict(self.id, Kind.MCP, name, reason, path))
                continue
            if isinstance(old, dict) and _skipped_env_vars(old.get("env_vars")):
                reason = (
                    "this server's env_vars hold entries all-agents cannot keep (for example a "
                    "remote variable); change it by hand; left alone"
                )
                ops.append(Conflict(self.id, Kind.MCP, name, reason, path))
                continue
            upserts.append((name, _patched(old, fresh) if isinstance(old, dict) else fresh))
            claimed.append(name)
        removals = tuple(n for n in sorted(owned - desired.keys()) if n in config.servers)
        # Native extensions can include mutable tables and arrays from the cached parse.
        spec = _McpEdit(tuple(deepcopy(upserts)), removals)
        if not spec.empty:
            try:
                _apply_edit(config.raw, spec)  # a dry run on the very bytes the engine will pass
            except ValueError as exc:
                ops.extend(self._refuse(path, spec.names, (), str(exc), keep=False))
            else:
                ops.append(
                    EditFile(
                        path=path,
                        transform=lambda current, spec=spec: _apply_edit(current, spec),
                        expect_sha256=None if config.raw is None else sha256_hex(config.raw),
                        description=describe_items(
                            "update the MCP servers",
                            add=[n for n in claimed if n not in config.servers],
                            update=[n for n in claimed if n in config.servers],
                            remove=removals,
                        ),
                        sensitive=True,
                        claims=tuple(ItemRef(self.id, Kind.MCP, n) for n in claimed),
                        releases=tuple(ItemRef(self.id, Kind.MCP, n) for n in removals),
                        postcondition=lambda raw, spec=spec: _postcondition(raw, spec),
                    )
                )
        if gaps:
            ops.append(Unsupported(self.id, Kind.MCP, "; ".join(gaps)))
        return ops

    def plan_skills(
        self, env: Env, scope: Scope, desired: Sequence[SkillRef], owned: Owned
    ) -> list[Op]:
        if scope is not Scope.GLOBAL:
            return [self._project_unsupported(Kind.SKILLS)]
        directory = self.paths(env, scope).skills_dir
        return plan_skill_links(self.id, directory, desired, owned)

    def plan_skill_switches(
        self, env: Env, scope: Scope, disabled: Sequence[SkillRef], active: Sequence[SkillRef],
        owned: Owned, *, planned_targets: Mapping[str, Path], visibility: Mapping[str, bool],
    ) -> list[Op]:
        if scope is not Scope.GLOBAL:
            return []
        off = {skill.name for skill in disabled}
        on = {skill.name for skill in active}
        keys = sorted(off | on | owned)
        if not keys:
            return []
        paths = self.paths(env, scope)

        def conflict(key: str, reason: str) -> Conflict:
            return Conflict(self.id, Kind.SKILLS, key, reason, paths.mcp)

        try:
            raw = paths.mcp.read_bytes() if paths.mcp.is_file() else None
            settings = _skill_settings(_parse(raw or b"", CONFIG_FILE))
        except (ConfigUnreadable, OSError):
            reason = "the skill settings in config.toml cannot be read"
            return [conflict(key, reason) for key in keys]
        adds, removes = {}, {}
        added_targets: set[str] = set()
        still_disabled: dict[str, str] = {}
        intended: dict[str, set[bool]] = {}
        destinations = {
            key: resolved((planned_targets.get(key) or paths.skills_dir / key) / "SKILL.md")
            for key in {*keys, *visibility}
        }
        planned_entries = {
            entry_key(paths.skills_dir / name): target for name, target in planned_targets.items()
        }
        for key, enabled in visibility.items():
            intended.setdefault(destinations[key], set()).add(enabled)
        ops: list[Op] = []
        for key in keys:
            file = paths.skills_dir / key / "SKILL.md"
            destination = destinations[key]
            states = intended.get(destination, set())
            try:
                row = _skill_setting(settings, file, planned_entries)
            except ConfigUnreadable as exc:
                ops.append(conflict(key, str(exc)))
                continue
            if key in off:
                if True in states:
                    ops.append(conflict(
                        key, "another skill kept active in Codex resolves to the same SKILL.md"
                    ))
                elif row is None and destination not in added_targets:
                    adds[key] = str(file)
                    added_targets.add(destination)
                elif row is not None and row["enabled"]:
                    ops.append(conflict(key, "a skill setting in config.toml keeps it enabled"))
            elif row is not None and not row["enabled"]:
                if False in states:
                    if key in on:
                        ops.append(conflict(
                            key, "another skill excluded from Codex resolves to the same SKILL.md"
                        ))
                elif key in owned:
                    # Confirm the marked table can be isolated before batching it with any others.
                    spec = _SkillEdit((), (row["path"],))
                    try:
                        spec.transform(raw)
                    except ValueError as exc:
                        ops.append(conflict(key, str(exc)))
                    else:
                        removes[key] = row["path"]
                elif key in on:
                    still_disabled[key] = row["path"]
            elif row is not None and key in owned:
                ops.append(conflict(key, "the managed skill setting changed; left alone"))
        for key, path in still_disabled.items():
            if path not in removes.values():
                ops.append(conflict(key, "a skill setting in config.toml keeps it disabled"))
        if not (adds or removes):
            return ops
        spec = _SkillEdit(tuple(adds.values()), tuple(removes.values()))
        try:
            spec.transform(raw)
        except ValueError as exc:
            return [*ops, *(conflict(key, str(exc)) for key in (*adds, *removes))]
        ops.append(
            EditFile(
                path=paths.mcp,
                transform=spec.transform,
                expect_sha256=None if raw is None else sha256_hex(raw),
                description=describe_items(
                    "update shared skill switches", add=adds, remove=removes
                ),
                sensitive=True,
                claims=tuple(ItemRef(self.id, Kind.SKILL_SWITCHES, key) for key in adds),
                releases=tuple(ItemRef(self.id, Kind.SKILL_SWITCHES, key) for key in removes),
                postcondition=spec.postcondition,
            )
        )
        return ops

    # -- normalization -------------------------------------------------------------------------

    def normalize_mcp(
        self, servers: Mapping[str, McpServer], env: Env | None = None
    ) -> dict[str, McpServer]:
        """What `read_mcp` returns after `servers` were written (for writable servers).

        Lost: `auth` (documentation only; nothing is written for it); for an http server also
        command, args, env, env_vars and cwd; for a stdio one the headers. `Authorization: Bearer`
        has one spelling and headers are sorted by name. The Windows `.cmd` suffix of a launcher
        is not part of the neutral view. `enabled` and `startup_timeout_sec` are stored.
        """
        out = {}
        for name, server in servers.items():
            if _fatal(name, server):
                continue
            server = replace(_canon_server(server), auth=None)
            timeout = server.startup_timeout_sec
            if timeout is not None:
                # the value read back: whole seconds within range, else nothing
                server = replace(server, startup_timeout_sec=_seconds(timeout))
            if server.url:
                server = replace(server, command=None, args=(), env=(), env_vars=(), cwd=None)
            else:
                server = replace(server, headers=())
            out[name] = server
        return out

    def mcp_stored_fields(self, server: McpServer, env: Env) -> frozenset[str]:
        common = {"enabled", "startup_timeout_sec"}
        if server.url:
            return frozenset({"url", "headers", *common})
        return frozenset({"command", "args", "env", "env_vars", "cwd", *common})

    def mcp_left_out(self, env: Env, scope: Scope, name: str) -> LeftOut | None:
        path = self.paths(env, scope).mcp
        entry = None if path is None else load_config(path).servers.get(name)
        if not isinstance(entry, Mapping):
            return None
        fresh = encode_server(decode_server(name, entry), windows=env.platform == "windows")
        return left_out(entry, fresh, _OWNED_KEYS, _read_view)

    def notes(self) -> list[str]:
        return [
            "global scope only; project scope arrives in v0.2",
            "skills are linked into ~/.agents/skills, which Codex reads (OpenCode reads it too); "
            "$CODEX_HOME/skills is deprecated and not managed",
            "instructions: AGENTS.override.md, when present and not empty, is read instead of "
            "AGENTS.md and makes these instructions ineffective (reported as a conflict)",
            "MCP: config.toml is edited as text inside a managed region; comments inside a "
            "changed server table are lost, everything else is kept",
            "MCP: a remote server cannot carry command, args, env, env_vars or cwd; a local one "
            "cannot carry headers; a header is stored only as a whole variable or "
            "Authorization: Bearer ${NAME}",
            "MCP: enabled and startup_timeout_sec are stored natively",
            "Windows: npx, npm, pnpm and yarn are written as .cmd (unverified with a live tool)",
            "unverified: symlink-following for skills on Linux and macOS; everything on macOS",
        ]

    # -- helpers -------------------------------------------------------------------------------

    def _override_active(self, env: Env) -> bool:
        override = codex_home(env) / OVERRIDE_FILE
        try:
            return override.is_file() and bool(override.read_bytes().strip())
        except OSError:
            return False

    def _refuse(self, path: Path, desired, owned, why: str, *, keep: bool = True) -> list[Op]:
        """One `Conflict` per item that would have been written; the file is left alone."""
        names = sorted(set(desired) | set(owned)) if keep else list(desired)
        reason = f"{why}; the file is left alone"
        return [Conflict(self.id, Kind.MCP, name, reason, path) for name in names]

    def _project_unsupported(self, kind: Kind) -> Unsupported:
        return Unsupported(self.id, kind, "project scope is not supported before v0.2")
