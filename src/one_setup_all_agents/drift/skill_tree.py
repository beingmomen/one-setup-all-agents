"""The skill folder of a tool that goes into the shared config (docs/decisions/0026). Read-only.

`inspect` checks its names, links and limits without opening a file of the skill. `stage` does the
same and reads each file once; what it returns are the only bytes that are written. `scan` looks for
secrets in them, `destination_problem` says whether the shared config can take the skill, and
`import_ops` are the writes, which the engine runs. Nothing below the top of the folder is
followed.
"""

from __future__ import annotations

import codecs
import hashlib
import os
import re
import stat
import unicodedata
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

from .._core.fsutil import is_junction
from .._core.mask import mask_name, printable
from .._core.secret_text import masked_lines, scan_text
from ..config_source import SKILLS_DIRNAME, SourceConfig
from ..engine import fsops
from ..model import SOURCE_SCOPE, EditFile, Env, Kind
from . import report, resolve
from .resolve import Changed, Refused, SecretWarning

MAX_FILES = 400
MAX_BYTES = 16 * 1024 * 1024
MAX_FILE_BYTES = 4 * 1024 * 1024
MAX_DEPTH = 16
MAX_FOLDERS = 400
SKILL_FILE = "SKILL.md"
_SHOWN = 200  # characters of a warned line: a minified file is one line

_PRINTABLE = re.compile(rb"[\x20-\x7e]{8,}")
#: The marks of the wide encodings. UTF-32 comes first: its mark starts like that of UTF-16.
_WIDE = (
    (codecs.BOM_UTF32_LE, "utf-32"),
    (codecs.BOM_UTF32_BE, "utf-32"),
    (codecs.BOM_UTF16_LE, "utf-16"),
    (codecs.BOM_UTF16_BE, "utf-16"),
)
# Names that a checkout on Windows cannot hold.
_DEVICE = re.compile(r"(con|prn|aux|nul|com[1-9]|lpt[1-9]) *(\..*)?", re.IGNORECASE)
_NOT_ON_WINDOWS = frozenset('<>:"|?*\\')
_EXAMPLES = ("example", "sample", "template", "dist")
_LOGINS = frozenset(
    {".netrc", "_netrc", ".npmrc", ".pypirc", ".pgpass", ".dockercfg", ".htpasswd"}
)
_PRIVATE_KEYS = ("id_rsa", "id_dsa", "id_ecdsa", "id_ed25519")
_DATA = ("", ".json", ".yaml", ".yml", ".toml", ".ini")
_NAMED = {
    f"{dot}{stem}{suffix}": stem
    for stem, last in (("credentials", ".xml"), ("secrets", ".env"))
    for dot in ("", ".")
    for suffix in (*_DATA, last)
}
_KEY_STORES = (".pem", ".key", ".p12", ".pfx", ".jks", ".keystore", ".kdbx", ".ppk")

#: `(relative path with "/", content, is it executable)`
Files = tuple[tuple[str, bytes, bool], ...]


@dataclass(frozen=True)
class Staged:
    """One read of a skill folder."""

    files: Files
    digest: str  # of the names, contents and executable bits
    total: int  # bytes
    warnings: tuple[SecretWarning, ...] = ()


def secret_kind(name: str) -> str | None:
    """What a file of this name often holds; None: nothing that is known."""
    low = name.casefold()
    if low == ".env" or low.startswith(".env."):
        return None if low.rsplit(".", 1)[-1] in _EXAMPLES else "environment values"
    if low in (".git", ".git-credentials"):
        return "a git folder or git login"
    if low in _LOGINS:
        return "a login file"
    is_key = any(low == key or low.startswith(f"{key}.") for key in _PRIVATE_KEYS)
    if is_key and not low.endswith(".pub"):
        return "a private key"
    if low in _NAMED:
        return _NAMED[low]
    return "a key store" if low.endswith(_KEY_STORES) else None


def _is_bad(name: str) -> bool:
    if name.endswith((".", " ")) or _DEVICE.fullmatch(name):  # `.` and `..` too
        return True
    if _NOT_ON_WINDOWS.intersection(name):
        return True
    if any(unicodedata.category(char) == "Cc" for char in name):
        return True
    try:
        name.encode("utf-8")  # a POSIX name that is no text
    except UnicodeEncodeError:
        return True
    return mask_name(name) != name


def _shown(rel: str) -> str:
    return printable(report.shown_path(rel))


def inspect(entry: Path, shown: str) -> None:
    """`Refused` for what the names, kinds and sizes of the files of a skill show. No file is
    opened, so this costs little enough to run for every skill that is listed."""
    _walk(entry, shown, lambda _path, _rel, info: info.st_size)


def stage(entry: Path, shown: str, *, scan: bool) -> Staged:
    """The folder behind `entry`, the skill of a tool; `shown` is that path, masked. `Refused` when
    it cannot go into the shared config, with `scan` also when it holds a secret."""
    found: list[tuple[str, bytes, bool]] = []

    def read(path: str, rel: str, info: os.stat_result) -> int:
        data = _content(path, rel, info)
        executable = not fsops.IS_WINDOWS and bool(info.st_mode & 0o111)
        found.append((rel, data, executable))
        return len(data)

    _walk(entry, shown, read)
    files = tuple(sorted(found))
    lines = sorted(
        f"{rel}\0{len(data)}\0{hashlib.sha256(data).hexdigest()}\0{int(executable)}"
        for rel, data, executable in files
    )
    digest = hashlib.sha256("\n".join(lines).encode("utf-8")).hexdigest()
    staged = Staged(files, digest, sum(len(data) for _rel, data, _executable in files))
    if not scan:
        return staged
    reasons, warnings = scanned(files)
    if reasons:
        raise Refused(reasons[0])
    return Staged(staged.files, digest, staged.total, warnings)


def _walk(entry: Path, shown: str, size_of: Callable[[str, str, os.stat_result], int]) -> None:
    """Look at everything below the folder behind `entry` and stop at the first thing that is
    refused. `size_of` is called for each file and gives its size; `stage` reads the file there."""
    try:
        is_link = fsops.link_kind(entry) in ("symlink", "junction")
        # followed once, as the tool sees it
        top = os.path.realpath(fsops.os_path(entry)) if is_link else str(entry)
        if not os.path.isdir(fsops.os_path(top)):
            reason = resolve.SKILL_DANGLING if is_link else resolve.SKILL_NO_SKILL_MD
            raise Refused(reason.format(path=shown))
        folders = [("", top, os.lstat(fsops.os_path(top)))]
    except OSError as exc:
        raise Refused(
            resolve.SKILL_UNREADABLE.format(rel=shown, error=type(exc).__name__)
        ) from exc
    spelled: dict[str, str] = {}  # the folded form of each path -> the path
    files, subfolders, total = 0, 0, 0
    top_files: list[str] = []
    while folders:
        prefix, folder, seen = folders.pop()
        where = _shown(prefix.rstrip("/")) if prefix else shown
        try:
            _still_there(folder, seen, where)
            with os.scandir(fsops.os_path(folder)) as scan:
                names = sorted(entry.name for entry in scan)
        except OSError as exc:
            raise Refused(
                resolve.SKILL_UNREADABLE.format(rel=where, error=type(exc).__name__)
            ) from exc
        for name in names:
            rel = f"{prefix}{name}"
            if _is_bad(name):
                raise Refused(resolve.SKILL_BAD_NAME.format(rel=_shown(rel)))
            if what := secret_kind(name):
                raise Refused(resolve.SKILL_SECRET_FILE.format(rel=_shown(rel), what=what))
            folded = unicodedata.normalize("NFC", rel).casefold()
            if folded in spelled:
                other = _shown(spelled[folded])
                raise Refused(resolve.SKILL_CASE.format(rel=_shown(rel), other=other))
            spelled[folded] = rel
            path = os.path.join(folder, name)
            try:
                info = os.lstat(fsops.os_path(path))
                if _is_link(path, info):
                    raise Refused(resolve.SKILL_LINK_INSIDE.format(rel=_shown(rel)))
                if stat.S_ISDIR(info.st_mode):
                    if rel.count("/") >= MAX_DEPTH:
                        raise Refused(resolve.SKILL_TOO_DEEP.format(rel=_shown(rel)))
                    subfolders += 1
                    if subfolders > MAX_FOLDERS:
                        raise Refused(resolve.SKILL_TOO_MANY_FOLDERS)
                    folders.append((f"{rel}/", path, info))
                    continue
                if not stat.S_ISREG(info.st_mode):
                    raise Refused(resolve.SKILL_SPECIAL.format(rel=_shown(rel)))
                # the marker at the top of a copy that all-agents made is no part of the skill;
                # any other file of that name is one
                is_top = not prefix and name == fsops.MARKER_NAME
                if is_top and info.st_size <= MAX_FILE_BYTES:
                    if fsops.read_marker(Path(folder)) is not None:
                        continue
                files += 1
                if files > MAX_FILES:
                    raise Refused(resolve.SKILL_TOO_MANY)
                size = size_of(path, rel, info)
            except OSError as exc:
                raise Refused(
                    resolve.SKILL_UNREADABLE.format(rel=_shown(rel), error=type(exc).__name__)
                ) from exc
            if size > MAX_FILE_BYTES:
                raise Refused(resolve.SKILL_FILE_TOO_BIG.format(rel=_shown(rel)))
            total += size
            if total > MAX_BYTES:
                raise Refused(resolve.SKILL_TOO_BIG)
            if not prefix:
                top_files.append(name)
        try:
            _still_there(folder, seen, where)  # what was just read was in this folder
        except OSError as exc:
            raise Changed(resolve.SKILL_CHANGED.format(rel=where)) from exc
    if SKILL_FILE not in top_files:
        for name in top_files:
            if name.casefold() == SKILL_FILE.casefold():
                raise Refused(resolve.SKILL_WRONG_CASE.format(path=shown, name=name))
        raise Refused(resolve.SKILL_NO_SKILL_MD.format(path=shown))


def _still_there(folder: str, seen: os.stat_result, shown: str) -> None:
    """`Refused` unless `folder` still leads to the folder that `seen` describes, and not to
    somewhere else through a link that took its place."""
    now = os.stat(fsops.os_path(folder))
    if seen.st_ino and (now.st_dev, now.st_ino) != (seen.st_dev, seen.st_ino):
        raise Changed(resolve.SKILL_CHANGED.format(rel=shown))


def _is_link(path: str, info: os.stat_result) -> bool:
    """A symlink, a junction, or on Windows any other entry that stands for something else."""
    reparse = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
    return (
        stat.S_ISLNK(info.st_mode)
        or is_junction(fsops.os_path(path))
        or bool(getattr(info, "st_file_attributes", 0) & reparse)
    )


def _content(path: str, rel: str, info: os.stat_result) -> bytes:
    """The bytes of the file that `info` describes, not of one that took its place since."""
    flags = os.O_RDONLY
    for name in ("O_BINARY", "O_NOFOLLOW", "O_NONBLOCK"):  # not to wait at a pipe
        flags |= getattr(os, name, 0)
    handle = os.open(fsops.os_path(path), flags)
    try:
        now = os.fstat(handle)
        is_same = not info.st_ino or (now.st_dev, now.st_ino) == (info.st_dev, info.st_ino)
        if not stat.S_ISREG(now.st_mode):
            raise Refused(resolve.SKILL_SPECIAL.format(rel=_shown(rel)))
        if not is_same:
            raise Changed(resolve.SKILL_CHANGED.format(rel=_shown(rel)))
        if now.st_size > MAX_FILE_BYTES:
            raise Refused(resolve.SKILL_FILE_TOO_BIG.format(rel=_shown(rel)))
        # no size is given to `read`: it would set that much memory aside for every file
        with os.fdopen(handle, "rb", closefd=False) as file:
            return file.read()
    finally:
        os.close(handle)


def scanned(files: Files) -> tuple[tuple[str, ...], tuple[SecretWarning, ...]]:
    """`(why the files may not be copied, lines that only look a little like secrets)`."""
    reasons: list[str] = []
    warnings: list[SecretWarning] = []
    for rel, data, _executable in files:
        text, is_wide = _text_of(data)
        if text is not None:
            hits = scan_text(text)
            for hit in hits:
                if hit.certain:
                    what = resolve.SECRET_KINDS[hit.kind]
                    reason = resolve.SKILL_SECRET.format(rel=_shown(rel), n=hit.line, what=what)
                    reasons.append(reason)
            if maybe := [hit.line for hit in hits if not hit.certain]:
                lines = masked_lines(text.split("\n"))
                warnings += [
                    SecretWarning(_shown(rel), line, _clipped(lines[line - 1])) for line in maybe
                ]
        if text is None or is_wide:
            # only the runs of plain characters can be looked at, and they have no honest line
            # number. A file that only starts like UTF-16 gets this too.
            runs = "\n".join(run.decode("ascii") for run in _PRINTABLE.findall(data))
            reasons += [
                resolve.SKILL_SECRET_IN_FILE.format(
                    rel=_shown(rel), what=resolve.SECRET_KINDS[hit.kind]
                )
                for hit in scan_text(runs)
                if hit.certain
            ]
    return tuple(dict.fromkeys(reasons)), tuple(warnings)


def _text_of(data: bytes) -> tuple[str | None, bool]:
    """`(the text of a file, is it UTF-16 or UTF-32)`; no text when it is none of the three
    encodings that can be told."""
    for mark, codec in _WIDE:
        if data.startswith(mark):
            return data.decode(codec, errors="replace").replace("\r\n", "\n"), True
    try:
        return data.decode("utf-8-sig").replace("\r\n", "\n"), False
    except UnicodeDecodeError:
        return None, False


def _clipped(line: str) -> str:
    """A masked line, short enough for a screen."""
    return line if len(line) <= _SHOWN else f"{line[:_SHOWN]}..."


def destination_problem(env: Env, source: SourceConfig, name: str) -> str | None:
    """Why the shared config cannot get a new skill `name`. `source` has the skills that it holds,
    those of this run too."""
    if name.startswith(".") or "/" in name or _is_bad(name):  # the loader would skip it
        return resolve.SKILL_BAD_NAME.format(rel=_shown(name))
    folder = env.config_dir / SKILLS_DIRNAME
    taken = [skill.name for skill in source.skills]
    if os.path.lexists(folder):
        root = fsops.resolved(env.config_dir) + os.sep
        if not os.path.isdir(folder) or not fsops.resolved(folder).startswith(root):
            return resolve.SKILL_SHARED_FOLDER
        taken += os.listdir(folder)
    folded = name.casefold()
    if os.path.lexists(folder / name) or any(other.casefold() == folded for other in taken):
        return resolve.SKILL_EXISTS_SHARED.format(name=_shown(name))
    return None


def import_ops(env: Env, name: str, files: Sequence[tuple[str, bytes, bool]]) -> list[EditFile]:
    """One new file of the shared config for each staged file, with the staged bytes."""
    folder = env.config_dir / SKILLS_DIRNAME / name
    return [
        EditFile(
            path=folder.joinpath(*rel.split("/")),
            transform=lambda _old, data=data: data,
            expect_sha256=None,  # the file must not be there
            description=f"copy skill file {name}/{rel}",
            mode=0o755 if executable else None,
            affected=((SOURCE_SCOPE, Kind.SKILLS),),
        )
        for rel, data, executable in files
    ]
