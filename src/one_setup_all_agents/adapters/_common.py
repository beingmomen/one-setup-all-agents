"""Logic that two or more adapters share, identical for every tool that uses it.

Everything here is a pure planner or reader: nothing writes (docs/decisions/0008). What is shared:

- the whole-file ownership rule for a tool's global instructions file;
- the per-skill link planner and the skills-directory reader (docs/decisions/0007);
- small helpers (`sha256_hex`, `is_absolute`, `decode_text` / `encode_text` for a text config);
- finding a tool's binary without starting it, and reading a version from command output
  (docs/decisions/0014);
- observing one stored item and projecting it for a comparison (docs/decisions/0024).

Anything that depends on a tool's own format stays in that tool's module.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path, PurePosixPath, PureWindowsPath

from .._core import jsonc
from .._core.mask import mask_name, printable
from ..engine import fsops
from ..engine.errors import BackupError
from ..model import (
    INSTRUCTIONS_KEY,
    SOURCE_KNOWN_LOCATION,
    SOURCE_PATH,
    UNKNOWN,
    Conflict,
    EditFile,
    Env,
    ItemRef,
    Kind,
    LeftOut,
    Link,
    Op,
    Owned,
    OwnedView,
    Paths,
    SkillRef,
    Unknown,
)


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def decode_text(raw: bytes) -> tuple[str, bool, bool]:
    """(text with LF newlines, had a BOM, used CRLF). For editing a text config file in place."""
    bom = raw.startswith(b"\xef\xbb\xbf")
    body = raw[3:] if bom else raw
    return body.decode("utf-8").replace("\r\n", "\n"), bom, b"\r\n" in body


def encode_text(text: str, bom: bool, crlf: bool) -> bytes:
    """The inverse of `decode_text`: restores the BOM and the CRLF line endings."""
    out = text.replace("\n", "\r\n") if crlf else text
    return (b"\xef\xbb\xbf" if bom else b"") + out.encode("utf-8")


@lru_cache(maxsize=4)
def parse_jsonc(raw: bytes) -> object:
    """The document in `raw`. A pure function of the bytes, so one run parses each content once
    although `status` asks for one item at a time. The result is shared: never change it."""
    return jsonc.loads(decode_text(raw)[0])


def describe_items(
    what: str,
    *,
    add: Iterable[str] = (),
    update: Iterable[str] = (),
    remove: Iterable[str] = (),
) -> str:
    """The description of one edit that touches several items: `what`, then the masked item names
    by direction. For people only: the claims and releases of the op carry the same facts."""
    parts = [
        f"{verb} {', '.join(printable(mask_name(name)) for name in names)}"
        for verb, names in (("add", list(add)), ("update", list(update)), ("remove", list(remove)))
        if names
    ]
    return f"{what}: {'; '.join(parts)}" if parts else what


def is_absolute(value: str, platform: str) -> bool:
    """Is `value` an absolute path in the style of `platform` (not of the machine running this)?"""
    pure = PureWindowsPath if platform == "windows" else PurePosixPath
    return pure(value).is_absolute()


# -- instructions: one file, owned as one item ---------------------------------------------------


def plan_whole_file_instructions(tool: str, path: Path, desired: str, owned: Owned) -> list[Op]:
    """Make `path` hold exactly `desired`. A file that exists, is not owned and differs is a
    `Conflict`; an equal file is left alone, owned or not."""
    new = desired.encode("utf-8")
    old = path.read_bytes() if path.is_file() else None
    if old == new:
        return []
    if old is not None and INSTRUCTIONS_KEY not in owned:
        reason = "the file exists and was not created by all-agents; left alone"
        return [Conflict(tool, Kind.INSTRUCTIONS, INSTRUCTIONS_KEY, reason, path)]
    return [
        EditFile(
            path=path,
            transform=lambda _old: new,
            expect_sha256=None if old is None else sha256_hex(old),
            description="write the shared instructions",
            claims=(ItemRef(tool, Kind.INSTRUCTIONS, INSTRUCTIONS_KEY),),
        )
    ]


# -- skills: one link per skill ------------------------------------------------------------------


@dataclass(frozen=True)
class SkillState:
    kind: str  # absent | symlink | junction | copy | dir | file | other
    dest: Path
    marker: dict | None = None
    edited: bool = False  # a marked copy whose content no longer matches its marker

    def matches(self, source: Path) -> bool:
        """Is this exactly what a link / fresh copy of `source` would give?"""
        if self.kind in ("symlink", "junction"):
            return fsops.same_target(self.dest, source)
        if self.kind == "copy" and self.marker is not None and not self.edited:
            try:
                return fsops.tree_hash(source) == self.marker["tree_sha256"] and fsops.same_target(
                    self.marker["source"], source
                )
            except (BackupError, OSError):
                return False
        return False


def inspect_skill_dest(dest: Path) -> SkillState:
    kind = fsops.link_kind(dest)
    if kind != "dir":
        return SkillState(kind, dest)
    marker = fsops.read_marker(dest)
    if marker is None:
        return SkillState("dir", dest)
    try:
        edited = fsops.tree_hash(dest) != marker["tree_sha256"]
    except (BackupError, OSError):
        edited = True
    return SkillState("copy", dest, marker, edited)


def skill_problem(name: str, skill: SkillRef) -> str | None:
    if not name or name in (".", "..") or "/" in name or "\\" in name or os.sep in name:
        return f"{name!r} is not a usable skill folder name"
    if not Path(skill.path).is_dir():
        return "the source skill folder does not exist"
    return None


def plan_skill_links(
    tool: str, directory: Path, desired: Sequence[SkillRef], owned: Owned
) -> list[Op]:
    """One `Link` per desired skill into `directory`; only owned links change (ADR 0007)."""
    ops: list[Op] = []
    wanted = {skill.name: skill for skill in desired}
    for name, skill in wanted.items():
        dest = directory / name
        ref = ItemRef(tool, Kind.SKILLS, name)
        problem = skill_problem(name, skill)
        if problem:
            ops.append(Conflict(tool, Kind.SKILLS, name, problem, dest))
            continue
        state = inspect_skill_dest(dest)
        if state.kind == "absent":
            ops.append(Link(dest, skill.path, f"link skill {name}", True, claims=(ref,)))
        elif state.matches(skill.path):
            continue  # already as wanted, owned or not
        elif state.kind in ("symlink", "junction", "copy") and name in owned and not state.edited:
            ops.append(Link(dest, skill.path, f"relink skill {name}", True, claims=(ref,)))
        else:
            reason = (
                "this copy was edited after all-agents made it; left alone"
                if state.edited
                else "a skill with this name exists and was not created by all-agents"
            )
            ops.append(Conflict(tool, Kind.SKILLS, name, reason, dest))
    for name in sorted(owned - wanted.keys()):
        dest = directory / name
        ref = ItemRef(tool, Kind.SKILLS, name)
        state = inspect_skill_dest(dest)
        if state.kind == "absent":
            continue
        if state.kind in ("symlink", "junction", "copy") and not state.edited:
            ops.append(Link(dest, None, f"withdraw skill {name}", releases=(ref,)))
        else:
            reason = "the owned skill is no longer an unedited link or copy; left alone"
            ops.append(Conflict(tool, Kind.SKILLS, name, reason, dest))
    return ops


def read_skill_dir(directory: Path | None, ignore: Collection[str] = ()) -> list[SkillRef]:
    """The folders directly inside `directory` (links marked), minus the names in `ignore`."""
    if directory is None or not directory.is_dir():
        return []
    return [
        SkillRef(
            name=child.name,
            path=child,
            is_link=fsops.link_kind(child) in ("symlink", "junction"),
        )
        for child in sorted(directory.iterdir())
        if child.is_dir() and child.name not in ignore
    ]


# -- one stored item, and its two sides (docs/decisions/0024) -------------------------------------


def json_bytes(value: object) -> bytes | Unknown:
    """One spelling for a parsed JSON or TOML value: equal values give equal bytes, whatever the
    order of their keys. `UNKNOWN` when the value is nested too deep to read."""

    def other(item: object) -> dict:  # a TOML date or time: kept apart from any JSON value
        return {"": [type(item).__name__, str(item)]}

    try:
        return json.dumps(value, sort_keys=True, default=other).encode("ascii")
    except RecursionError:
        return UNKNOWN


def stored_bytes(path: Path | None) -> bytes | None | Unknown:
    """The bytes of a file, `None` only when nothing at all is at `path`."""
    if path is None:
        return UNKNOWN
    try:
        os.lstat(path)
    except (FileNotFoundError, NotADirectoryError):
        return None
    except (OSError, ValueError):
        return UNKNOWN
    try:
        return Path(path).read_bytes()
    except OSError:  # a folder, a dangling link, no permission
        return UNKNOWN


def _stored_members(
    path: Path | None, members: Callable[[Path], Mapping[str, object]]
) -> Mapping[str, object] | Unknown:
    """The object that `members` finds in the file at `path`; empty when there is no file."""
    raw = stored_bytes(path)
    if not isinstance(raw, bytes):
        return {} if raw is None else UNKNOWN
    try:
        return members(path)
    except (OSError, ValueError, RecursionError):  # ConfigUnreadable is a ValueError
        return UNKNOWN


def stored_member(
    path: Path | None, key: str, members: Callable[[Path], Mapping[str, object]]
) -> bytes | None | Unknown:
    """The member `key` of the object that `members` finds in the file at `path`."""
    found = _stored_members(path, members)
    if found is UNKNOWN:
        return UNKNOWN
    return json_bytes(found[key]) if key in found else None


def planned_in_file(
    path: Path | None,
    ref: ItemRef,
    ops: Iterable[Op],
    members: Callable[[Path, bytes | None], Mapping[str, object]],
) -> bytes | None | Unknown:
    """`ToolAdapter.planned_member` for a tool whose `ops` edit the one file that holds its MCP
    servers. `members` finds them in the bytes of that file."""
    raw = stored_bytes(path)
    if raw is UNKNOWN:
        return UNKNOWN
    try:
        for op in ops:
            if isinstance(op, EditFile) and ref in (*op.claims, *op.releases):
                if op.expect_sha256 != (None if raw is None else sha256_hex(raw)):
                    return UNKNOWN  # the file is not the one the op was planned for
                raw = op.transform(raw)
        found = members(path, raw)
    except (OSError, ValueError, RecursionError):
        return UNKNOWN
    return json_bytes(found[ref.key]) if ref.key in found else None


def left_out(
    entry: Mapping, fresh: Mapping, own: Collection[str], view: Callable[[Mapping], Mapping]
) -> LeftOut:
    """`ToolAdapter.mcp_left_out` for a stored `entry`. `fresh` is the entry the adapter writes for
    what it read of it, `own` the keys that hold fields of the shared config, and `view` those keys
    in a form where the same meaning is equal."""
    others = {key: value for key, value in entry.items() if key not in own}
    # An empty value says nothing in a field of the shared config. In one that only the tool knows
    # it can mean "none at all", such as an empty list of allowed tools.
    unread = [name for name, value in _missing(view(entry), view(fresh)) if value or value == 0]
    own_settings = _missing(others, fresh)
    return LeftOut(
        tuple(unread),
        tuple(name for name, _value in own_settings),
        tuple(name for name, value in own_settings if value is False),
        tuple(name for name, value in own_settings if value == []),
    )


def _missing(
    stored: object, kept: object, path: tuple[str, ...] = ()
) -> list[tuple[str, object]]:
    """The values in `stored` that `kept` does not have, each with its dotted name. A null says
    nothing, so it is not missed."""
    if stored is None:
        return []
    if isinstance(stored, Mapping) and (stored or not path):
        inside = kept if isinstance(kept, Mapping) else {}
        return [n for k, v in stored.items() for n in _missing(v, inside.get(k), (*path, str(k)))]
    if json_bytes(_whole_numbers(stored)) == json_bytes(_whole_numbers(kept)):
        return []
    return [(".".join(mask_name(part) for part in path), stored)]


def stored_skill(directory: Path | None, name: str) -> bytes | None | Unknown:
    """What is at `directory/name`: its kind, a link's target, a copy's marker. No tree content."""
    if directory is None or name in ("", "..") or Path(name).name != name:  # no folder's name
        return UNKNOWN
    dest = directory / name
    try:
        os.lstat(fsops.os_path(dest))
    except (FileNotFoundError, NotADirectoryError):
        return None
    except (OSError, ValueError):
        return UNKNOWN
    entry: dict = {"kind": fsops.link_kind(dest)}
    if entry["kind"] in ("symlink", "junction"):
        try:
            entry["target"] = fsops.read_link(dest)
        except OSError:
            return UNKNOWN
    elif entry["kind"] == "dir":
        marker = fsops.read_marker(dest)
        if marker is not None:
            entry = {"kind": "copy", "marker": marker}
    return json_bytes(entry)


def stored_item(
    paths: Paths, kind: Kind, key: str, members: Callable[[Path], Mapping[str, object]]
) -> bytes | None | Unknown:
    """`ToolAdapter.raw_member` for a tool with one instructions file, one file that holds its MCP
    servers (`members` reads them) and one folder entry per skill."""
    if kind is Kind.INSTRUCTIONS and key == INSTRUCTIONS_KEY:
        return stored_bytes(paths.instructions)
    if kind is Kind.MCP:
        return stored_member(paths.mcp, key, members)
    if kind is Kind.SKILLS:
        return stored_skill(paths.skills_dir, key)
    return UNKNOWN


def _leads_nowhere(path: Path) -> bool:
    """Is `path` a link whose target is missing?"""
    return fsops.link_kind(path) in ("symlink", "junction") and not os.path.exists(
        fsops.os_path(path)
    )


def stored_skill_names(
    directory: Path | None, ignore: Collection[str] = ()
) -> frozenset[str] | Unknown:
    """The names `read_skill_dir` finds, plus the links it skips because their target is missing."""
    if directory is None:
        return UNKNOWN
    try:
        names = {skill.name for skill in read_skill_dir(directory, ignore)}
        if directory.is_dir():
            names.update(
                child.name
                for child in directory.iterdir()
                if child.name not in ignore and _leads_nowhere(child)
            )
    except OSError:
        return UNKNOWN
    return frozenset(names)


def stored_keys(
    paths: Paths,
    kind: Kind,
    members: Callable[[Path], Mapping[str, object]],
    ignore: Collection[str] = (),
) -> frozenset[str] | Unknown:
    """`ToolAdapter.raw_keys` for the same layout as `stored_item`. `ignore`: folder names in the
    skills folder that the tool keeps for itself."""
    if kind is Kind.INSTRUCTIONS:
        raw = stored_bytes(paths.instructions)
        return UNKNOWN if raw is UNKNOWN else frozenset(() if raw is None else (INSTRUCTIONS_KEY,))
    if kind is Kind.MCP:
        found = _stored_members(paths.mcp, members)
        return UNKNOWN if found is UNKNOWN else frozenset(found)
    if kind is Kind.SKILLS:
        return stored_skill_names(paths.skills_dir, ignore)
    return UNKNOWN


def whole_file_view(member: bytes | None | Unknown, desired: str | None) -> OwnedView:
    """The two sides of an instructions file: its exact bytes (`plan_whole_file_instructions`)."""
    wanted = None if desired is None else desired.encode("utf-8")
    return OwnedView("instructions/bytes/1", member, wanted)


def _whole_numbers(value: object) -> object:
    """`60.0` is the number `60` to the tools and to a comparison, but not to `json_bytes`."""
    if isinstance(value, float) and value.is_integer():
        return int(value)
    if isinstance(value, Mapping):
        return {k: _whole_numbers(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_whole_numbers(v) for v in value]
    return value


def entry_view(
    basis: str,
    member: bytes | None | Unknown,
    fresh: Mapping | None,
    project: Callable[[Mapping], Mapping],
) -> OwnedView:
    """The two sides of an MCP entry. `fresh` is the entry the adapter would write (`None`: it
    wants none) and `project` is the adapter's own rule for what counts as equal."""

    def side(entry: object) -> bytes | Unknown:
        if not isinstance(entry, Mapping):
            return json_bytes(["not an entry", entry])
        return json_bytes(_whole_numbers(project(entry)))

    local = side(json.loads(member)) if isinstance(member, bytes) else member
    return OwnedView(basis, local, None if fresh is None else side(fresh))


def linked_skill_view(
    member: bytes | None | Unknown, desired: SkillRef | None, dest: Path
) -> OwnedView:
    """The two sides of a skill that `plan_skill_links` puts at `dest`: a link by its target, a
    marked copy by its source and its content.

    The local side is only what the entry itself says. The shared skill can be a link as well, and
    when that one changes, nobody changed the tool. What counts as equal is the rule of
    `SkillState.matches`, which follows every link: an entry that leads to the wanted folder in
    another way has it as its wanted side too.
    """
    entry = json.loads(member) if isinstance(member, bytes) else {}
    kind = entry.get("kind")
    if kind == "copy":
        marker = entry["marker"]
        source = marker["source"]
        local = _copy_side(_as_written(source), marker["tree_sha256"], dest)
        wanted = None
        if desired is not None:
            wanted = _copy_side(_wanted_target(desired, source, source), None, desired.path)
        return OwnedView("skills/copy/2", local, wanted)
    target = None
    if kind in ("symlink", "junction"):
        target = os.path.join(dest.parent, entry["target"])  # a symlink can be relative
        local = json_bytes({"target": _as_written(target)})
    else:
        local = member
    wanted = None
    if desired is not None:
        # `dest` and not `target`: below a linked folder, `..` in a relative target can count from
        # another place than `dest.parent`, and only the file system knows which
        wanted = json_bytes({"target": _wanted_target(desired, target, dest)})
    return OwnedView("skills/link/2", local, wanted)


def _as_written(path: str | Path) -> str:
    return os.path.normcase(str(path))


def _wanted_target(desired: SkillRef, stored: str | None, entry: str | Path) -> str:
    """The wanted folder, in the words of the entry (`stored`) when `entry` leads there already."""
    if stored is not None and fsops.resolved(entry) == fsops.resolved(desired.path):
        return _as_written(stored)
    return _as_written(os.path.abspath(desired.path))


def followed_skill_side(
    member: bytes | None | Unknown, basis: str, dest: Path
) -> bytes | None | Unknown:
    """The local side of `linked_skill_view` by its first rules, for the records made by them. They
    followed every link, also those in the shared config. `UNKNOWN` for any other rule.

    When such a link moved before the first `sync` with the present rules, the item is a conflict:
    where it led before is not known.
    """
    entry = json.loads(member) if isinstance(member, bytes) else {}
    kind = entry.get("kind")
    if basis == "skills/copy/1" and kind == "copy":
        marker = entry["marker"]
        return _copy_side(fsops.resolved(marker["source"]), marker["tree_sha256"], dest)
    if basis == "skills/link/1":
        if kind in ("symlink", "junction"):
            return json_bytes({"target": fsops.resolved(dest)})
        return member
    return UNKNOWN


def _copy_side(source: str, marked: str | None, tree: Path) -> bytes | Unknown:
    """`marked` is the hash in the marker; a fresh copy (None) is marked with its own hash."""
    try:
        digest = fsops.tree_hash(tree)
    except (BackupError, OSError):
        return UNKNOWN
    doc = {"source": source, "marker": marked or digest, "tree": digest}
    return json_bytes(doc)


# -- binaries and versions (docs/decisions/0014) -------------------------------------------------

DEFAULT_PATHEXT = ".COM;.EXE;.BAT;.CMD"


@dataclass(frozen=True)
class BinaryMatch:
    """A binary that exists, and how it was found (`SOURCE_PATH` or `SOURCE_KNOWN_LOCATION`)."""

    path: Path
    source: str


def _environ_get(environ: Mapping[str, str], name: str, platform: str) -> str:
    """One variable of `environ`. Windows names are case-insensitive (`Path` is `PATH`)."""
    if name in environ:
        return environ[name]
    if platform == "windows":
        wanted = name.casefold()
        for key, value in environ.items():
            if key.casefold() == wanted:
                return value
    return ""


def path_dirs(env: Env) -> list[Path]:
    """The folders of `PATH` in `env.environ`, in order. Empty and relative entries are skipped
    (a relative one means the current folder, which an adapter must not depend on)."""
    separator = ";" if env.platform == "windows" else ":"
    out: list[Path] = []
    for raw in _environ_get(env.environ, "PATH", env.platform).split(separator):
        entry = raw.strip().strip('"') if env.platform == "windows" else raw
        # absolute in the style of `env.platform`, or of the machine running this code (a test
        # may label an Env "windows" while its temporary folders are POSIX paths)
        absolute = bool(entry) and (is_absolute(entry, env.platform) or Path(entry).is_absolute())
        if absolute and Path(entry) not in out:
            out.append(Path(entry))
    return out


def known_bin_dirs(env: Env) -> list[Path]:
    """Folders where a command line tool commonly lands but that may not be on `PATH`.

    Derived from `env` only. Windows: the user's `.local/bin`, the npm global folder (`APPDATA/npm`)
    and the app execution aliases (`LOCALAPPDATA/Microsoft/WindowsApps`). Linux and macOS:
    `~/.local/bin`, `~/.npm-global/bin`, `~/.bun/bin`, `/usr/local/bin` and, on macOS, the Homebrew
    folder. An adapter adds the folders of its own installer through `extra_dirs`.
    """
    home = Path(env.home)
    if env.platform == "windows":
        appdata = _environ_get(env.environ, "APPDATA", env.platform)
        local = _environ_get(env.environ, "LOCALAPPDATA", env.platform)
        roaming = Path(appdata) if appdata else home / "AppData" / "Roaming"
        local_dir = Path(local) if local else home / "AppData" / "Local"
        return [
            home / ".local" / "bin",
            roaming / "npm",
            local_dir / "Microsoft" / "WindowsApps",
        ]
    dirs = [home / ".local" / "bin", home / ".npm-global" / "bin", home / ".bun" / "bin"]
    dirs.append(Path("/usr/local/bin"))
    if env.platform == "macos":
        dirs.append(Path("/opt/homebrew/bin"))
    return dirs


def _is_launchable(path: Path, platform: str) -> bool:
    try:
        if not path.is_file():
            return False
        return platform == "windows" or os.access(path, os.X_OK)
    except OSError:  # for example an unreadable app execution alias
        return False


def _candidates(directory: Path, name: str, env: Env) -> list[Path]:
    if env.platform != "windows":
        return [directory / name]
    pathext = _environ_get(env.environ, "PATHEXT", env.platform) or DEFAULT_PATHEXT
    exts = [e if e.startswith(".") else "." + e for e in pathext.split(";") if e.strip()]
    out = []
    for ext in exts:
        for variant in (ext.lower(), ext):
            candidate = directory / (name + variant)
            if candidate not in out:
                out.append(candidate)
    return out


def find_binary(env: Env, name: str, *, extra_dirs: Sequence[Path] = ()) -> BinaryMatch | None:
    """Find `name` without starting anything: first on `PATH` of `env.environ`, then in the known
    install folders (`known_bin_dirs` and `extra_dirs`). The OS and `os.environ` are not consulted.

    On Windows the extensions come from `PATHEXT` of `env.environ` (default `.COM;.EXE;.BAT;.CMD`),
    so a `.cmd` shim is found; the bare name never matches there (the extensionless script an npm
    install leaves beside its shim cannot be run). On Linux and macOS the file must be executable.
    """
    on_path = path_dirs(env)
    searches = [(directory, SOURCE_PATH) for directory in on_path]
    for directory in (*known_bin_dirs(env), *extra_dirs):
        if Path(directory) not in on_path:
            searches.append((Path(directory), SOURCE_KNOWN_LOCATION))
    for directory, source in searches:
        for candidate in _candidates(directory, name, env):
            if _is_launchable(candidate, env.platform):
                return BinaryMatch(candidate, source)
    return None


_ANSI = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
_VERSION = re.compile(r"(?<![\w.])v?(\d+(?:\.\d+)+(?:[-+][0-9A-Za-z][0-9A-Za-z.+-]*)?)")


def parse_version(output: str, *, prefer: str | None = None) -> str | None:
    """The first version-looking token of `output`, without a leading `v` (`demo v2.2.6` is
    `2.2.6`, `2.1.3 (Some Tool)` is `2.1.3`). A version has at least two numeric parts.

    `prefer` is a regex with one group, tried first, for a tool whose banner also holds other
    numbers; it falls back to the first token when the preferred shape is absent.
    """
    text = _ANSI.sub("", output)
    if prefer:
        match = re.search(prefer, text)
        if match and match.group(1):
            return parse_version(match.group(1))
    match = _VERSION.search(text)
    return match.group(1) if match else None


def native_equal(left: object, right: object) -> bool:
    """TOML distinguishes booleans, integers and floats, also inside arrays and tables."""
    if type(left) is not type(right):
        return False
    if isinstance(left, dict):
        return left.keys() == right.keys() and all(
            native_equal(v, right[k]) for k, v in left.items()
        )
    if isinstance(left, list):
        return len(left) == len(right) and all(
            native_equal(a, b) for a, b in zip(left, right, strict=True)
        )
    if isinstance(left, float) and left == right == 0.0:
        return math.copysign(1.0, left) == math.copysign(1.0, right)
    return left == right


def unambiguous_switch(raw: bytes, path: tuple[str, ...], switch: str) -> bool:
    """Inspect the target in JSONC before normal dict decoding discards repeated keys."""
    class Pairs(list):
        pass

    node = json.loads(jsonc.strip_jsonc(decode_text(raw)[0]), object_pairs_hook=Pairs)
    for key in path:
        if not isinstance(node, Pairs):
            return False
        values = [v for k, v in node if k == key]
        if not values:
            return True
        if len(values) != 1:
            return False
        node = values[0]
    if not isinstance(node, Pairs):
        return False
    flags = [(k, v) for k, v in node if k in ("enabled", "disabled")]
    return not flags or (
        len(flags) == 1 and flags[0][0] == switch and isinstance(flags[0][1], bool)
    )


def switch_change(before: bytes, after: bytes, enabled: bool, key: str) -> bool:
    """Compare full native objects. Missing switches mean enabled."""
    other = "disabled" if key == "enabled" else "enabled"
    try:
        left, right = json.loads(before), json.loads(after)
        if any(not isinstance(obj, dict) or other in obj for obj in (left, right)):
            return False
        default = key == "enabled"
        target = enabled if default else not enabled
        return (
            left.pop(key, default) is (not target)
            and right.pop(key, default) is target
            and native_equal(left, right)
        )
    except (ValueError, RecursionError):
        return False
