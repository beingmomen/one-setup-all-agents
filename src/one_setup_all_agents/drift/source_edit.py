"""Edit the shared config without touching anything else (docs/decisions/0026).

`plan_source_edit` makes one `EditFile` for all chosen servers of `mcp.jsonc`. It is edited member
by member as text, so comments, order and unrelated members stay as they are. `plan_text_edit`
writes the shared instructions, in the form the file has. The result of both is loaded in memory by
the rules of the real loader before anything is written, and it must hold exactly what was chosen.
Reads files, writes none.
"""

from __future__ import annotations

import json
import os
import re
import tomllib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path

from .._core.comments import lost_comments
from .._core.jsonc_edit import EditError, edit_object, find_object, members_of
from .._core.toml_edit import join_blocks, split_blocks
from ..adapters._common import decode_text, describe_items, encode_text, sha256_hex
from ..config_source import (
    INSTRUCTIONS_NAME,
    MCP_NAME,
    SOURCE_CONFIG_NAME,
    ServerEntry,
    SourceConfig,
    SourceError,
    entry_fields,
    load_source_texts,
    render_mcp_source,
    render_source_config,
)
from ..engine import fsops
from ..engine.atomic import resolve_target
from ..model import SOURCE_SCOPE, EditFile, Env, Kind
from .resolve import HTTP_ONLY, STDIO_ONLY

SERVERS = "servers"
#: These hold members of their own, which are edited one by one too.
_NESTED = ("env", "headers")


class SourceEditError(ValueError):
    """The shared config cannot be edited safely. The message is for a person."""


class SourceChangedError(SourceEditError):
    """The shared config is not the one that was shown any more, so no choice about it holds."""


@dataclass(frozen=True)
class SourceEdit:
    op: EditFile | None  # None: the file holds that already
    source: SourceConfig  # the shared config after the edit
    lost_comments: tuple[str, ...] = ()  # those inside a value that is replaced or removed
    # For the text file only: its bytes now and after, and what the loader warns about then.
    content: tuple[bytes | None, bytes] | None = None
    warnings: tuple[str, ...] = ()


def plan_source_edit(
    env: Env,
    source: SourceConfig,
    tool_ids: Sequence[str],
    targets: Mapping[str, ServerEntry | None],
) -> SourceEdit:
    """The edit that gives each server of `targets` its new entry, or removes it (`None`).

    `source` is the loaded shared config that `targets` were made from.
    """
    path = env.config_dir / MCP_NAME
    raw = _read(env, path, MCP_NAME)
    changed = SourceChangedError(f"{MCP_NAME} changed just now; run the command again")
    if raw is None:
        text, bom, crlf = render_mcp_source({}), False, False
    else:
        try:
            text, bom, crlf = decode_text(raw)
        except UnicodeDecodeError as exc:
            raise SourceEditError(f"{MCP_NAME} is not UTF-8 text") from exc
        if encode_text(text, bom, crlf) != raw:
            raise SourceEditError(
                f"{MCP_NAME} mixes two kinds of line endings, so an edit would change other lines; "
                "save it with one kind"
            )
    try:
        current = _servers(source, tool_ids, text)
    except SourceEditError as exc:  # it was valid when it was loaded
        raise changed from exc
    if current != dict(source.servers):
        raise changed
    try:
        new = _edited(text, source.servers, targets)
        _check_the_rest(text, new, targets)
    except EditError as exc:
        raise SourceEditError(f"{MCP_NAME} cannot be edited safely: {exc}") from exc
    wanted = {**source.servers, **targets}
    servers = _servers(source, tool_ids, new)
    if _plain(servers) != _plain({n: entry for n, entry in wanted.items() if entry is not None}):
        raise SourceEditError(f"{MCP_NAME} cannot hold this version of the server exactly")
    try:
        data = encode_text(new, bom, crlf)
    except UnicodeEncodeError as exc:
        raise SourceEditError(
            "the server holds a character that no text file can hold (half of a surrogate pair)"
        ) from exc
    op = EditFile(
        path=path,
        transform=lambda _old: data,  # the engine has checked that the old bytes are `raw`
        expect_sha256=None if raw is None else sha256_hex(raw),
        description=describe_items(
            "update the shared MCP servers",
            add=[n for n in sorted(targets) if n not in source.servers],
            update=[n for n in sorted(targets) if n in source.servers and targets[n] is not None],
            remove=[n for n in sorted(targets) if targets[n] is None],
        ),
        affected=((SOURCE_SCOPE, Kind.MCP),),
    )
    return SourceEdit(op, replace(source, servers=servers), lost_comments(text, new))


def plan_text_edit(
    env: Env, source: SourceConfig, tool_ids: Sequence[str], core: str
) -> SourceEdit:
    """The edit that makes `core`, a text with LF line breaks, the shared instructions.

    `source` is the loaded shared config that `core` was made from. A file that exists keeps its
    byte order mark and its line endings.
    """
    name = INSTRUCTIONS_NAME
    path = env.config_dir / name
    raw = _read(env, path, name)
    bom = crlf = False
    was = None
    if raw is not None:
        try:
            text, bom, crlf = decode_text(raw)
            was = raw.decode("utf-8-sig").replace("\r\n", "\n")  # as the loader reads it
        except UnicodeDecodeError as exc:
            raise SourceEditError(f"{name} is not UTF-8 text") from exc
        if encode_text(text, bom, crlf) != raw:
            raise SourceEditError(
                f"{name} mixes two kinds of line endings, so an edit would change other lines; "
                "save it with one kind"
            )
    if was != source.instructions_core:
        raise SourceChangedError(f"{name} changed just now; run the command again")
    try:
        data = encode_text(core, bom, crlf)
    except UnicodeEncodeError as exc:
        raise SourceEditError(
            "the text holds a character that no text file can hold (half of a surrogate pair)"
        ) from exc
    try:
        loaded = load_source_texts(
            render_source_config(source.tools),
            tool_ids,
            instructions=data.decode("utf-8-sig"),
            appendices=source.appendices,
        )
    except SourceError as exc:
        raise SourceEditError(f"the shared config would not be valid: {exc}") from exc
    if loaded.instructions_core != core:
        raise SourceEditError(f"{name} cannot hold this text exactly")
    op = EditFile(
        path=path,
        transform=lambda _old: data,  # the engine has checked that the old bytes are `raw`
        expect_sha256=None if raw is None else sha256_hex(raw),
        description="write the shared instructions",
        affected=((SOURCE_SCOPE, Kind.INSTRUCTIONS),),
    )
    return SourceEdit(
        None if data == raw else op,
        replace(source, instructions_core=loaded.instructions_core),
        content=(raw, data),
        warnings=tuple(w for w in loaded.warnings if f"'{name}'" in w),
    )


def _plain(servers: Mapping[str, ServerEntry]) -> dict[str, ServerEntry]:
    """`servers` without the one default that the loader does not read as absent: `"cwd": ""`."""
    return {
        name: replace(entry, server=replace(entry.server, cwd=entry.server.cwd or None))
        for name, entry in servers.items()
    }


_EXCLUDES = re.compile(r"""^\s*(?:skills_exclude|"skills_exclude"|'skills_exclude')\s*=\s*\[""")


def plan_skill_exclusions(
    env: Env, source: SourceConfig, tool_ids: Sequence[str], targets: Mapping[str, set[str]]
) -> SourceEdit:
    """Add exclusions to the selected tools' arrays, preserving comments and other settings."""
    name = SOURCE_CONFIG_NAME
    path = env.config_dir / name
    raw = _read(env, path, name)
    if raw is None:
        raise SourceChangedError(f"{name} changed just now; run the command again")
    try:
        text, bom, crlf = decode_text(raw)
        current = load_source_texts(text, tool_ids)
    except (UnicodeDecodeError, SourceError) as exc:
        raise SourceChangedError(f"{name} changed just now; run the command again") from exc
    if current.tools != source.tools:
        raise SourceChangedError(f"{name} changed just now; run the command again")
    if encode_text(text, bom, crlf) != raw:
        raise SourceEditError(f"{name} mixes line endings; save it with one kind")
    blocks = split_blocks(text)
    tools = dict(source.tools)
    expected = tomllib.loads(text)
    for tool, names in sorted(targets.items()):
        old = tools[tool].skills_exclude
        added = sorted(names.difference(old))
        if not added:
            continue
        values = ", ".join(json.dumps(skill, ensure_ascii=False) for skill in added)
        block = next((b for b in blocks if b.path == ["tools", tool]), None)
        if block is None:
            raise SourceEditError(f"edit skills_exclude in [tools.{tool}] by hand")
        for i, line in enumerate(block.body):
            if match := _EXCLUDES.match(line):
                comma = ", " if old else ""
                block.body[i] = line[:match.end()] + values + comma + line[match.end():]
                wanted = (*added, *old)
                break
        else:
            block.body.insert(0, f"skills_exclude = [{values}]")
            wanted = tuple(added)
        expected["tools"][tool]["skills_exclude"] = list(wanted)
        tools[tool] = replace(tools[tool], skills_exclude=wanted)
    new = join_blocks(blocks)
    if not text.endswith("\n"):
        new = new.removesuffix("\n")
    try:
        valid = tomllib.loads(new) == expected and load_source_texts(new, tool_ids).tools == tools
    except (ValueError, SourceError):
        valid = False
    if not valid:
        raise SourceEditError(
            "edit skills_exclude by hand; this config layout cannot be edited safely"
        )
    data = encode_text(new, bom, crlf)
    op = EditFile(
        path=path,
        transform=lambda _old: data,
        expect_sha256=sha256_hex(raw),
        description="exclude the selected skills in the shared config",
        affected=((SOURCE_SCOPE, Kind.SKILLS),),
    )
    return SourceEdit(None if data == raw else op, replace(source, tools=tools))


def _read(env: Env, path: Path, name: str) -> bytes | None:
    """The bytes of the shared file, or None when it does not exist. It must be a real file inside
    the shared config folder: a link that leads out of it would change a file nobody chose."""
    if not os.path.lexists(path):
        return None
    try:
        real = resolve_target(path)
        raw = real.read_bytes()
    except OSError as exc:
        raise SourceEditError(f"{name} cannot be edited: {type(exc).__name__}") from exc
    root = fsops.entry_key(os.path.realpath(env.config_dir)) + os.sep
    if not fsops.entry_key(real).startswith(root):
        raise SourceEditError(
            f"{name} is a link that leads out of the shared config folder; "
            "`resolve` does not write there"
        )
    return raw


def _servers(source: SourceConfig, tool_ids: Sequence[str], text: str) -> dict[str, ServerEntry]:
    try:
        loaded = load_source_texts(render_source_config(source.tools), tool_ids, mcp_jsonc=text)
    except SourceError as exc:
        raise SourceEditError(f"the shared config would not be valid: {exc}") from exc
    return dict(loaded.servers)


def _object(text: str, path: Sequence[str]) -> dict[str, tuple[int, int]]:
    """Where the value of each member of the object at `path` is. A name that is there twice is
    refused: an edit would change the first one and the readers use the last one."""
    members, _close = members_of(text, find_object(text, path))
    found = {m.key: (m.value_start, m.value_end) for m in members}
    if len(found) != len(members):
        where = "a server or one of its fields" if path else "a top-level name"
        raise SourceEditError(f"{MCP_NAME} has {where} twice; remove one of them by hand")
    return found


def _edited(
    text: str, old: Mapping[str, ServerEntry], targets: Mapping[str, ServerEntry | None]
) -> str:
    root = _object(text, ())
    if SERVERS not in root:
        text = edit_object(text, [], adds=[(SERVERS, {}, None)])
        root = _object(text, ())
    start, end = root[SERVERS]
    _object(text, [SERVERS])
    if text[start:end].strip("{} \t\n") == "":  # nothing in it: write it in the usual layout
        fresh = {name: entry_fields(entry) for name, entry in sorted(targets.items()) if entry}
        return edit_object(text, [], replaces={SERVERS: fresh}) if fresh else text
    for name, entry in sorted(targets.items()):
        if entry is None:
            text = edit_object(text, [SERVERS], removes=[name])
        elif name not in old:
            text = edit_object(text, [SERVERS], adds=[(name, entry_fields(entry), None)])
        else:
            text = _edit_fields(text, name, entry_fields(old[name]), entry_fields(entry))
    return text


def _edit_fields(text: str, name: str, old: Mapping, new: Mapping) -> str:
    path = [SERVERS, name]
    stored = _object(text, path)
    if ("url" in old) != ("url" in new):
        # a field of the other transport may not stay, not even one that is written out empty
        other = STDIO_ONLY if "url" in new else HTTP_ONLY
        text = edit_object(text, path, removes=[f for f in other if f in stored and f not in old])
    for field in sorted(old.keys() | new.keys()):
        if old.get(field) == new.get(field):
            continue
        if field in _NESTED and field in old and field in new:
            _object(text, [*path, field])
            text = _edit_members(text, [*path, field], old[field], new[field], old[field].keys())
        else:
            text = _edit_members(
                text,
                path,
                {field: old.get(field)} if field in old else {},
                {field: new[field]} if field in new else {},
                stored,  # also a field that is written out with its default value
            )
    return text


def _edit_members(
    text: str, path: Sequence[str], old: Mapping, new: Mapping, stored: Mapping | set
) -> str:
    return edit_object(
        text,
        list(path),
        removes=[k for k in old if k not in new],
        replaces={k: v for k, v in new.items() if k in stored and old.get(k) != v},
        adds=[(k, v, None) for k, v in new.items() if k not in stored],
    )


def _check_the_rest(old: str, new: str, targets: Mapping[str, object]) -> None:
    """Every member that was not chosen must still be there, byte for byte and in its order."""

    def rest(text: str) -> list[tuple[str, str]]:
        root = _object(text, ())
        out = [(key, text[a:b]) for key, (a, b) in root.items() if key != SERVERS]
        if SERVERS in root:
            servers = _object(text, [SERVERS])
            out += [(key, text[a:b]) for key, (a, b) in servers.items() if key not in targets]
        return out

    if rest(old) != rest(new):
        raise SourceEditError(f"an edit of {MCP_NAME} would change more than the chosen servers")
