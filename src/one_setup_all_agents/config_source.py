"""Shared source layout loader, renderer, and validator.

Reads and writes the unified agent configuration from the source directory
(docs/decisions/0003-source-layout-on-disk.md and docs/decisions/0015-source-layout-v1.md).
"""

from __future__ import annotations

import json
import math
import re
import tomllib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path

from ._core import jsonc
from ._core.mask import (
    env_value_looks_secret,
    has_secret_argv,
    has_secret_text,
    looks_like_credential,
    mask_name,
)
from .engine.plan import DesiredState
from .model import HEADER_SCHEME_PATTERN, HEADER_SCHEME_RE, HeaderRef, McpServer, SkillRef

SOURCE_CONFIG_NAME = "config.toml"
SOURCE_VERSION = 1
INSTRUCTIONS_NAME = "instructions.md"
MCP_NAME = "mcp.jsonc"
SKILLS_DIRNAME = "skills"

_ENV_VAR_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*\Z")
_HEADER_VAR_RE = re.compile(
    rf"^(?:({HEADER_SCHEME_PATTERN})\s+)?\$\{{([A-Za-z_][A-Za-z0-9_]*)\}}\Z"
)
_HEADER_BAD_SCHEME_RE = re.compile(r"^\S.*\s\$\{[A-Za-z_][A-Za-z0-9_]*\}$")
_BIDI_RE = re.compile(r"[\u200E\u200F\u061C\u202A-\u202E\u2066-\u2069]")


class SourceError(Exception):
    """Raised when the source configuration is invalid or cannot be read."""


@dataclass(frozen=True)
class ToolSettings:
    """Per-tool settings declared in the shared config file."""

    enabled: bool = True
    skills_exclude: tuple[str, ...] = ()
    drift_warning: bool = False


@dataclass(frozen=True)
class ServerEntry:
    """An MCP server declaration with its target tool selector and optional description."""

    server: McpServer
    tools: tuple[str, ...] | None = None
    description: str | None = None
    disabled_for: tuple[str, ...] = ()


@dataclass(frozen=True)
class SourceConfig:
    """Complete in-memory model of the shared source configuration directory."""

    path: Path
    tools: Mapping[str, ToolSettings]
    instructions_core: str | None
    appendices: Mapping[str, str]
    servers: Mapping[str, ServerEntry]
    skills: tuple[SkillRef, ...]
    warnings: tuple[str, ...] = ()


def _finite(value: int | float) -> bool:
    """`math.isfinite` that answers False for an integer too large for a float."""
    try:
        return math.isfinite(value)
    except OverflowError:
        return False


def _header_value_ok(value: object) -> bool:
    """A header value that is only a variable reference: no line break, `[scheme ]${NAME}`."""
    if not isinstance(value, str) or "\r" in value or "\n" in value:
        return False
    match = _HEADER_VAR_RE.match(value.strip())
    if match is None:
        return False
    scheme, var = match.group(1) or "", match.group(2)
    return not (looks_like_credential(scheme) or looks_like_credential(var))


def server_secret_problems(server: ServerEntry | McpServer) -> list[str]:
    """Check a server declaration for values that look like literal secrets.

    Returns field names only ("command", "url", "cwd", "args", "env", "header")
    where secret-looking values were detected. Never returns secret values.
    """
    srv = server.server if isinstance(server, ServerEntry) else server
    problems: list[str] = []

    # 1. command, url, cwd
    if srv.command and has_secret_text(str(srv.command)):
        problems.append("command")
    if srv.url and has_secret_text(str(srv.url)):
        problems.append("url")
    if srv.cwd and has_secret_text(str(srv.cwd)):
        problems.append("cwd")

    # 2. args
    if has_secret_argv(srv.args):
        problems.append("arg")

    # 3. env (a variable NAME that is itself a credential counts too)
    if any(
        not isinstance(v, str) or not _ENV_VAR_NAME_RE.match(v) or looks_like_credential(v)
        for v in srv.env_vars or ()
    ):
        problems.append("env")
    env_items = srv.env.items() if isinstance(srv.env, dict) else srv.env
    if env_items:
        for ek, ev in env_items:
            if env_value_looks_secret(ek, ev):
                problems.append("env")
                break

    # 4. headers
    headers = srv.headers
    if headers:
        if isinstance(headers, dict):
            for hname, hval in headers.items():
                if looks_like_credential(hname) or not _header_value_ok(hval):
                    problems.append("header")
                    break
        elif isinstance(headers, (list, tuple)):
            for h in headers:
                if isinstance(h, HeaderRef):
                    if looks_like_credential(h.name) or looks_like_credential(h.env_var):
                        problems.append("header")
                        break
                    if not h.env_var or not _ENV_VAR_NAME_RE.match(h.env_var):
                        problems.append("header")
                        break
                    if h.scheme is not None and (
                        not HEADER_SCHEME_RE.match(h.scheme) or looks_like_credential(h.scheme)
                    ):
                        problems.append("header")
                        break
                elif isinstance(h, (list, tuple)) and len(h) >= 2:
                    if looks_like_credential(h[0]) or not _header_value_ok(str(h[1])):
                        problems.append("header")
                        break
                elif isinstance(h, str):
                    if not _header_value_ok(h):
                        problems.append("header")
                        break

    return problems


def source_exists(config_dir: Path) -> bool:
    """Return True if the shared source config file exists."""
    return (config_dir / SOURCE_CONFIG_NAME).is_file()


# Add a pair only after the installed launcher passes the live checks in ADR 0044.
# The earlier channel probes did not exercise the production launcher.
VERIFIED_TERMINALS: frozenset[tuple[str, str]] = frozenset()


def load_source_texts(
    config_toml: str,
    valid_tool_ids: Sequence[str],
    mcp_jsonc: str | None = None,
    instructions: str | None = None,
    appendices: Mapping[str, str] | None = None,
    skills: Sequence[SkillRef] | None = None,
    path: Path = Path("."),
    *,
    _session: bool = False,
) -> SourceConfig:
    """Load and validate in-memory source configuration texts.

    Shared by load_source and commands/init.py without creating temporary files.
    """
    try:
        toml_data = tomllib.loads(config_toml)
    except Exception as exc:
        raise SourceError(f"failed to parse '{SOURCE_CONFIG_NAME}': {exc}") from exc

    version = toml_data.get("version")
    if not isinstance(version, int) or isinstance(version, bool) or version != SOURCE_VERSION:
        raise SourceError(
            f"unsupported source version {version}; this release understands {SOURCE_VERSION}"
        )

    for key in toml_data:
        if key not in ("version", "tools", "projects"):
            raise SourceError(f"unknown top-level key '{mask_name(key)}' in '{SOURCE_CONFIG_NAME}'")

    valid_ids = set(valid_tool_ids)
    tools_map: dict[str, ToolSettings] = {}

    tools_table = toml_data.get("tools", {})
    if not isinstance(tools_table, dict):
        raise SourceError(f"'tools' must be a table in '{SOURCE_CONFIG_NAME}'")

    for pos, (tool_id, settings) in enumerate(tools_table.items(), 1):
        if not isinstance(tool_id, str):
            raise SourceError(f"tool id at [tools] position #{pos} must be a string")
        if tool_id not in valid_ids:
            raise SourceError(
                f"unknown tool id at [tools] position #{pos} in '{SOURCE_CONFIG_NAME}'"
            )
        if not isinstance(settings, dict):
            raise SourceError(f"settings for tool at [tools] position #{pos} must be a table")
        for skey in settings:
            if skey == "drift_warning":
                if not _session and not VERIFIED_TERMINALS:
                    raise SourceError("drift_warning is pending Terminal verification")
                if type(settings[skey]) is not bool:
                    raise SourceError("drift_warning must be a boolean")
                continue
            if skey not in ("enabled", "skills_exclude"):
                raise SourceError(f"unknown setting '{mask_name(skey)}' in [tools.{tool_id}]")
        enabled = settings.get("enabled", True)
        if not isinstance(enabled, bool):
            raise SourceError(f"'enabled' in [tools.{tool_id}] must be a boolean")
        skills_ex = settings.get("skills_exclude", ())
        if not isinstance(skills_ex, (list, tuple)):
            raise SourceError(f"'skills_exclude' in [tools.{tool_id}] must be a list of strings")
        for s in skills_ex:
            if not isinstance(s, str):
                raise SourceError(f"'skills_exclude' items in [tools.{tool_id}] must be strings")
        tools_map[tool_id] = ToolSettings(
            enabled=enabled, skills_exclude=tuple(skills_ex),
            drift_warning=settings.get("drift_warning", False),
        )

    servers_map: dict[str, ServerEntry] = {}
    if mcp_jsonc is not None:
        try:
            mcp_data = jsonc.loads(mcp_jsonc)
        except Exception as exc:
            raise SourceError(f"failed to parse '{MCP_NAME}': {exc}") from exc

        if not isinstance(mcp_data, dict):
            raise SourceError(f"root of '{MCP_NAME}' must be a JSON object")

        mcp_version = mcp_data.get("version")
        if (
            not isinstance(mcp_version, int)
            or isinstance(mcp_version, bool)
            or mcp_version != SOURCE_VERSION
        ):
            raise SourceError(
                f"unsupported source version {mcp_version}; "
                f"this release understands {SOURCE_VERSION}"
            )

        for key in mcp_data:
            if key not in ("version", "servers"):
                raise SourceError(f"unknown top-level key '{mask_name(key)}' in '{MCP_NAME}'")

        servers_obj = mcp_data.get("servers", {})
        if not isinstance(servers_obj, dict):
            raise SourceError(f"'servers' in '{MCP_NAME}' must be an object")

        for sname, sdata in servers_obj.items():
            if looks_like_credential(sname):  # checked first: later messages name the server
                raise SourceError(f"a server name in '{MCP_NAME}' looks like a secret; rename it")
            if not isinstance(sdata, dict):
                raise SourceError(f"server '{sname}' must be an object")

            for legacy_key in ("retired", "unmanaged", "keep_live_env", "vars"):
                if legacy_key in sdata:
                    raise SourceError(
                        f"legacy key '{legacy_key}' in server '{sname}' is not supported; "
                        "see ADR 0015"
                    )

            # Check for {{VAR}} syntax anywhere in string values
            _check_no_double_curly(sname, {k: v for k, v in sdata.items() if k != "disabled_for"})

            allowed_fields = {
                "command",
                "args",
                "cwd",
                "url",
                "env",
                "env_vars",
                "headers",
                "startup_timeout_sec",
                "auth",
                "enabled",
                "tools",
                "disabled_for",
                "description",
            }
            for field in sdata:
                if field not in allowed_fields:
                    raise SourceError(f"unknown field '{mask_name(field)}' in server '{sname}'")

            has_url = "url" in sdata
            has_cmd = "command" in sdata
            if has_url and has_cmd:
                raise SourceError(f"server '{sname}' cannot have both 'url' and 'command'")
            if not has_url and not has_cmd:
                raise SourceError(f"server '{sname}' must have either 'url' or 'command'")

            url = sdata.get("url")
            command = sdata.get("command")

            if has_url:
                if not isinstance(url, str) or not url.strip():
                    raise SourceError(f"'url' in server '{sname}' must be a non-empty string")
                for forbidden in ("command", "args", "cwd", "env", "env_vars"):
                    if forbidden in sdata:
                        raise SourceError(f"http server '{sname}' cannot have '{forbidden}'")
            else:
                if not isinstance(command, str) or not command.strip():
                    raise SourceError(f"stdio server '{sname}' requires a non-empty 'command'")
                if "headers" in sdata:
                    raise SourceError(f"stdio server '{sname}' cannot have 'headers'")

            # args
            args: tuple[str, ...] = ()
            if "args" in sdata:
                raw_args = sdata["args"]
                if not isinstance(raw_args, list):
                    raise SourceError(f"'args' in server '{sname}' must be a list of strings")
                for a in raw_args:
                    if not isinstance(a, str):
                        raise SourceError(f"'args' in server '{sname}' must be a list of strings")
                args = tuple(raw_args)

            # cwd
            cwd = None
            if "cwd" in sdata:
                cwd = sdata["cwd"]
                if not isinstance(cwd, str):
                    raise SourceError(f"'cwd' in server '{sname}' must be a string")

            # env
            env_pairs = []
            if "env" in sdata:
                raw_env = sdata["env"]
                if not isinstance(raw_env, dict):
                    raise SourceError(f"'env' in server '{sname}' must be an object")
                for ek, ev in sorted(raw_env.items()):
                    if not isinstance(ek, str) or not isinstance(ev, str):
                        raise SourceError(
                            f"'env' keys and values in server '{sname}' must be strings"
                        )
                    env_pairs.append((ek, ev))

            # headers
            headers_list = []
            if "headers" in sdata:
                raw_headers = sdata["headers"]
                if not isinstance(raw_headers, dict):
                    raise SourceError(f"'headers' in server '{sname}' must be an object")
                for hname, hval in sorted(raw_headers.items()):
                    if not isinstance(hname, str) or not isinstance(hval, str):
                        raise SourceError(
                            f"'headers' keys and values in server '{sname}' must be strings"
                        )
                    if looks_like_credential(hname):
                        raise SourceError(
                            f"a header name in server '{sname}' looks like a secret; "
                            "use a plain header name and reference the value as ${NAME}"
                        )
                    if "\r" in hval or "\n" in hval:
                        raise SourceError(
                            f"a header value in server '{sname}' must not contain a line break"
                        )
                    stripped = hval.strip()
                    match = _HEADER_VAR_RE.match(stripped)
                    if not match:
                        if _HEADER_BAD_SCHEME_RE.match(stripped):
                            raise SourceError(
                                f"invalid header scheme in server '{sname}': scheme must start "
                                "with an ASCII letter and continue with letters, digits, '.', "
                                "'_' or '-'"
                            )
                        raise SourceError(
                            f"headers must reference an environment variable in server '{sname}'"
                        )
                    scheme = match.group(1)
                    var_name = match.group(2)
                    if looks_like_credential(var_name) or looks_like_credential(scheme or ""):
                        raise SourceError(
                            f"a header in server '{sname}' references a variable whose name "
                            "looks like a secret; use a plain variable name"
                        )
                    headers_list.append(HeaderRef(name=hname, env_var=var_name, scheme=scheme))

            # env_vars
            env_vars_list = []
            if "env_vars" in sdata:
                raw_env_vars = sdata["env_vars"]
                if not isinstance(raw_env_vars, (list, tuple)):
                    raise SourceError(f"'env_vars' in server '{sname}' must be a list of strings")
                for i, evar in enumerate(raw_env_vars, 1):
                    if (
                        not isinstance(evar, str)
                        or not _ENV_VAR_NAME_RE.match(evar)
                        or looks_like_credential(evar)
                    ):
                        raise SourceError(
                            f"env_vars entry #{i} in server '{sname}' "
                            "is not a valid environment variable name"
                        )
                    env_vars_list.append(evar)

            # tools
            tools_tuple = None
            if "tools" in sdata:
                raw_tools = sdata["tools"]
                if not isinstance(raw_tools, (list, tuple)):
                    raise SourceError(f"'tools' in server '{sname}' must be a list of strings")
                for i, tid in enumerate(raw_tools, 1):
                    if not isinstance(tid, str):
                        raise SourceError(
                            f"tools entry at position #{i} in server '{sname}' must be a string"
                        )
                    if valid_ids is not None and tid not in valid_ids:
                        raise SourceError(
                            f"unknown tool id at position #{i} in server '{sname}' tools"
                        )
                tools_tuple = tuple(raw_tools)

            disabled = sdata.get("disabled_for", [])
            if not isinstance(disabled, list):
                raise SourceError(f"'disabled_for' in server '{sname}' must be an array")
            seen = set()
            for i, tid in enumerate(disabled, 1):
                where = f"disabled_for entry at position #{i} in server '{sname}'"
                if not isinstance(tid, str) or tid not in valid_ids:
                    raise SourceError(f"{where} must be a registered tool id")
                if tid in seen:
                    raise SourceError(f"duplicate {where}")
                if tools_tuple is not None and tid not in tools_tuple:
                    raise SourceError(f"{where} is outside 'tools'")
                seen.add(tid)

            # auth
            auth = None
            if "auth" in sdata:
                auth = sdata["auth"]
                if auth not in ("oauth", "none", None):
                    raise SourceError(f"'auth' in server '{sname}' must be 'oauth' or 'none'")

            # startup_timeout_sec
            startup_timeout = None
            if "startup_timeout_sec" in sdata:
                v = sdata["startup_timeout_sec"]
                if (
                    isinstance(v, bool)
                    or not isinstance(v, (int, float))
                    or not _finite(v)
                    or v <= 0
                ):
                    raise SourceError(
                        f"'startup_timeout_sec' in server '{sname}' must be a positive number"
                    )
                startup_timeout = v

            # enabled
            enabled = sdata.get("enabled", True)
            if not isinstance(enabled, bool):
                raise SourceError(f"'enabled' in server '{sname}' must be a boolean")

            # description
            description: str | None = None
            if "description" in sdata:
                raw_desc = sdata["description"]
                if raw_desc is not None and not isinstance(raw_desc, str):
                    raise SourceError(f"'description' in server '{sname}' must be a string")
                description = raw_desc

            try:
                temp_server = McpServer(
                    name=sname,
                    command=command,
                    args=args,
                    url=url,
                    cwd=cwd,
                    env=tuple(env_pairs),
                    headers=(),
                )
            except ValueError as exc:
                if "looks like a secret" in str(exc):
                    raise SourceError(
                        f"server '{sname}' env key looks like a secret; use env_vars"
                    ) from exc
                raise SourceError(f"server '{sname}' is invalid") from exc

            for prob in server_secret_problems(temp_server):
                if prob in ("command", "url", "cwd"):
                    raise SourceError(
                        f"server '{sname}' field looks like a secret; use an environment variable"
                    )
                if prob in ("arg", "args"):
                    raise SourceError(
                        f"server '{sname}' args look like a secret; use an environment variable"
                    )
                if prob == "env":
                    raise SourceError(f"server '{sname}' env key looks like a secret; use env_vars")
                if prob == "header":
                    raise SourceError(
                        f"headers must reference an environment variable in server '{sname}'"
                    )

            try:
                server = McpServer(
                    name=sname,
                    command=command,
                    args=args,
                    url=url,
                    env_vars=tuple(env_vars_list),
                    env=tuple(env_pairs),
                    headers=tuple(headers_list),
                    cwd=cwd,
                    auth=auth,
                    enabled=enabled,
                    startup_timeout_sec=startup_timeout,
                )
            except ValueError as exc:
                raise SourceError(f"server '{sname}' is invalid") from exc

            servers_map[sname] = ServerEntry(
                server=server,
                tools=tools_tuple,
                description=description,
                disabled_for=tuple(disabled),
            )

    warnings: list[str] = []

    instructions_core: str | None = None
    if instructions is not None:
        core_text = instructions.replace("\r\n", "\n")
        if _BIDI_RE.search(core_text):
            warnings.append(
                f"Unicode bidirectional control character found in '{INSTRUCTIONS_NAME}'"
            )
        instructions_core = core_text

    appendices_map: dict[str, str] = {}
    if appendices:
        for tool_id, raw_app in sorted(appendices.items()):
            if tool_id not in valid_ids:
                warnings.append(
                    f"appendix file 'instructions.{tool_id}.md' "
                    f"references unknown tool id '{tool_id}'"
                )
                continue
            app_text = raw_app.replace("\r\n", "\n")
            if _BIDI_RE.search(app_text):
                warnings.append(
                    f"Unicode bidirectional control character found in 'instructions.{tool_id}.md'"
                )
            appendices_map[tool_id] = app_text

    skills_tuple = tuple(skills) if skills is not None else ()

    return SourceConfig(
        path=path,
        tools=tools_map,
        instructions_core=instructions_core,
        appendices=appendices_map,
        servers=servers_map,
        skills=skills_tuple,
        warnings=tuple(warnings),
    )


def load_source(
    config_dir: Path, adapter_ids: Sequence[str], *, _session: bool = False
) -> SourceConfig:
    """Load and validate the shared source directory against known adapter IDs."""
    config_file = config_dir / SOURCE_CONFIG_NAME
    if not config_file.is_file():
        raise SourceError(f"source config file '{SOURCE_CONFIG_NAME}' not found in {config_dir}")

    try:
        raw_toml = config_file.read_bytes().decode("utf-8-sig")
    except Exception as exc:
        raise SourceError(f"failed to parse '{SOURCE_CONFIG_NAME}': {exc}") from exc

    mcp_file = config_dir / MCP_NAME
    raw_mcp = None
    if mcp_file.is_file():
        try:
            raw_mcp = mcp_file.read_bytes().decode("utf-8-sig")
        except Exception as exc:
            raise SourceError(f"failed to parse '{MCP_NAME}': {exc}") from exc

    instructions_core: str | None = None
    core_file = config_dir / INSTRUCTIONS_NAME
    if core_file.is_file():
        try:
            raw = core_file.read_bytes()
            instructions_core = raw.decode("utf-8-sig")
        except (UnicodeDecodeError, OSError) as exc:
            raise SourceError(f"cannot read '{INSTRUCTIONS_NAME}'") from exc

    valid_ids = set(adapter_ids)
    appendices: dict[str, str] = {}
    appendix_warnings: list[str] = []
    for item in sorted(config_dir.glob("instructions.*.md")):
        name = item.name
        if name == INSTRUCTIONS_NAME:
            continue
        tool_id = name[len("instructions.") : -len(".md")]
        if tool_id not in valid_ids:
            appendix_warnings.append(
                f"appendix file 'instructions.{tool_id}.md' references unknown tool id '{tool_id}'"
            )
            continue
        try:
            raw = item.read_bytes()
            appendices[tool_id] = raw.decode("utf-8-sig")
        except (UnicodeDecodeError, OSError) as exc:
            raise SourceError(f"cannot read '{name}'") from exc

    skills: list[SkillRef] = []
    skill_warnings: list[str] = []
    skills_dir = config_dir / SKILLS_DIRNAME
    if skills_dir.is_dir():
        try:
            dir_entries = sorted(skills_dir.iterdir())
        except OSError as exc:
            raise SourceError(f"cannot read '{SKILLS_DIRNAME}'") from exc
        for entry in dir_entries:
            if not entry.is_dir():
                continue
            name = entry.name
            if name.startswith(".") or "/" in name or "\\" in name:
                skill_warnings.append(f"skill folder '{name}' skipped (invalid name)")
                continue
            skill_md = entry / "SKILL.md"
            if not skill_md.is_file():
                skill_warnings.append(f"skill folder '{name}' skipped (missing SKILL.md)")
                continue
            skills.append(SkillRef(name=name, path=entry))

    sc = load_source_texts(
        config_toml=raw_toml,
        _session=_session,
        mcp_jsonc=raw_mcp,
        instructions=instructions_core,
        appendices=appendices,
        valid_tool_ids=adapter_ids,
        skills=skills,
        path=config_dir,
    )
    extra_warnings = appendix_warnings + skill_warnings
    if extra_warnings:
        sc = SourceConfig(
            path=sc.path,
            tools=sc.tools,
            instructions_core=sc.instructions_core,
            appendices=sc.appendices,
            servers=sc.servers,
            skills=sc.skills,
            warnings=tuple(list(sc.warnings) + extra_warnings),
        )
    return sc


def _check_no_double_curly(server_name: str, val: object) -> None:
    if isinstance(val, str):
        if "{{" in val and "}}" in val:
            raise SourceError(
                f"legacy '{{{{VAR}}}}' syntax in server '{server_name}' is not supported; "
                "use '${{VAR}}'"
            )
    elif isinstance(val, dict):
        for sub_val in val.values():
            _check_no_double_curly(server_name, sub_val)
    elif isinstance(val, (list, tuple)):
        for item in val:
            _check_no_double_curly(server_name, item)


def desired_for(source: SourceConfig, adapter_id: str) -> DesiredState:
    """Build the DesiredState for a specific tool adapter from the shared source."""
    if source.instructions_core is None:
        inst = None
    else:
        rendered = source.instructions_core.rstrip("\n") + "\n"
        appendix = source.appendices.get(adapter_id)
        if appendix and appendix.strip():
            rendered += "\n" + appendix.rstrip("\n") + "\n"
        inst = rendered

    disabled_here = set()
    mcp: dict[str, McpServer] = {}
    for name, entry in source.servers.items():
        if entry.tools is None or adapter_id in entry.tools:
            if entry.server.enabled and adapter_id in entry.disabled_for:
                disabled_here.add(name)
                mcp[name] = replace(entry.server, enabled=False)
            else:
                mcp[name] = entry.server

    tsettings = source.tools.get(adapter_id, ToolSettings())
    excluded = set(tsettings.skills_exclude)
    skills = [s for s in source.skills if s.name not in excluded]

    return DesiredState(
        instructions=inst,
        mcp=mcp,
        skills=tuple(skills),
        mcp_disabled_here=frozenset(disabled_here),
        skill_exclusions=tuple(s for s in source.skills if s.name in excluded),
    )


def desired_all(source: SourceConfig, adapter_ids: Sequence[str]) -> dict[str, DesiredState]:
    """Build DesiredState for all enabled adapters in adapter_ids."""
    result: dict[str, DesiredState] = {}
    for aid in adapter_ids:
        tsettings = source.tools.get(aid, ToolSettings())
        if tsettings.enabled:
            result[aid] = desired_for(source, aid)
    return result


def render_source_config(tools: Mapping[str, ToolSettings]) -> str:
    """Render config.toml content with LF line endings."""
    lines = [
        "# Shared agent configuration",
        "# Managed by one-setup-all-agents",
        f"version = {SOURCE_VERSION}",
        "",
    ]
    for tid in sorted(tools):
        t = tools[tid]
        lines.append(f"[tools.{tid}]")
        lines.append(f"enabled = {'true' if t.enabled else 'false'}")
        if t.drift_warning:
            lines.append("drift_warning = true")
        if t.skills_exclude:
            items = ", ".join(json.dumps(s) for s in t.skills_exclude)
            lines.append(f"skills_exclude = [{items}]")
        else:
            lines.append("skills_exclude = []")
        lines.append("")
    return "\n".join(lines).rstrip("\n") + "\n"


def entry_fields(entry: ServerEntry) -> dict[str, object]:
    """The fields of `entry` as `mcp.jsonc` holds them. A field with its default is left out."""
    srv = entry.server
    obj: dict[str, object] = {}

    if entry.description is not None:
        obj["description"] = entry.description

    if srv.url is not None:
        obj["url"] = srv.url
    else:
        obj["command"] = srv.command or ""
        if srv.args:
            obj["args"] = list(srv.args)
        if srv.cwd:
            obj["cwd"] = srv.cwd

    if srv.env:
        obj["env"] = dict(srv.env)
    if srv.env_vars:
        obj["env_vars"] = list(srv.env_vars)
    if srv.headers:
        headers_dict = {}
        for h in srv.headers:
            if h.scheme:
                headers_dict[h.name] = f"{h.scheme} ${{{h.env_var}}}"
            else:
                headers_dict[h.name] = f"${{{h.env_var}}}"
        obj["headers"] = headers_dict

    if srv.startup_timeout_sec is not None:
        obj["startup_timeout_sec"] = srv.startup_timeout_sec
    if srv.auth is not None:
        obj["auth"] = srv.auth
    if not srv.enabled:
        obj["enabled"] = False
    if entry.tools is not None:
        obj["tools"] = list(entry.tools)
    if entry.disabled_for:
        obj["disabled_for"] = list(entry.disabled_for)
    return obj


def render_mcp_source(
    entries: Mapping[str, ServerEntry], notes: Mapping[str, Sequence[str]] | None = None
) -> str:
    """Render mcp.jsonc content with 2-space indentation and LF line endings."""
    notes = notes or {}
    lines = [
        "// Names only: no secrets. Reference environment variables with ${VAR_NAME}.",
        "{",
        f'  "version": {SOURCE_VERSION},',
        '  "servers": {',
    ]

    snames = sorted(entries)
    for idx, sname in enumerate(snames):
        obj = entry_fields(entries[sname])
        server_notes = notes.get(sname, ())
        for n in server_notes:
            escaped_n = n.replace("\r\n", " ").replace("\n", " ").replace("\r", " ")
            lines.append(f"    // Note: {escaped_n}")

        srv_json = json.dumps(obj, indent=2)
        srv_lines = srv_json.splitlines()
        comma = "," if idx < len(snames) - 1 else ""
        lines.append(f"    {json.dumps(sname)}: {srv_lines[0]}")
        for sline in srv_lines[1:-1]:
            lines.append(f"    {sline}")
        lines.append(f"    {srv_lines[-1]}{comma}")

    lines.append("  }")
    lines.append("}")
    return "\n".join(lines) + "\n"


def render_instructions_core(text: str) -> str:
    """Normalize instructions core text with trailing LF."""
    return text.rstrip("\n") + "\n"
