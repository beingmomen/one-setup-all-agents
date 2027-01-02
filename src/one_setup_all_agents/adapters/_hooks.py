"""Read-only planning for a single user-level Terminal notification (ADRs 0025, 0044)."""

from __future__ import annotations

import hashlib
import json
import os
import shlex
import subprocess
from dataclasses import dataclass
from pathlib import Path

from .._core.mask import has_secret_argv
from ..model import Conflict, EditFile, ItemRef, Kind, Scope, Unsupported

KEY = "all-agents-session-start"


@dataclass(frozen=True)
class Launch:
    enabled: bool
    interpreter: tuple[str, ...]


def launcher(adapter, env, interpreter):
    argv = [
        *interpreter,
        "-m",
        "one_setup_all_agents",
        "_session-start",
        "--host",
        adapter.id,
        "--config-dir",
        str(env.config_dir),
        "--state-dir",
        str(env.state_dir),
    ]
    for name in adapter.override_env_names:
        value = env.environ.get(name)
        if value:
            if not Path(value).is_absolute():
                raise ValueError
            argv += ["--env", f"{name}={value}"]
    if has_secret_argv(argv) or any(not arg.isprintable() for arg in argv):
        raise ValueError
    return argv


def _object(pairs):
    data = dict(pairs)
    if len(data) != len(pairs):
        raise ValueError
    return data


def _json_edit(raw, argv, windows, namespace, owned, enabled):
    if windows:
        if any(c in arg for arg in argv for c in '%!&|<>^"$`'):
            raise ValueError
        command = subprocess.list2cmdline(argv)
    else:
        command = shlex.join(argv)
    handler = {"type": "command", "command": command, "timeout": 2}
    group = handler if namespace else {"hooks": [handler]}
    doc = {} if raw is None else json.loads(raw.decode("utf-8-sig"), object_pairs_hook=_object)
    if not isinstance(doc, dict):
        raise ValueError
    if namespace and not owned and KEY in doc:
        raise ValueError
    field = KEY if namespace else "hooks"
    hooks = doc.setdefault(field, {})
    if not isinstance(hooks, dict):
        raise ValueError
    events = hooks.setdefault("SessionStart", [])
    if not isinstance(events, list) or not all(isinstance(row, dict) for row in events):
        raise ValueError
    matches = [row for row in events if "_session-start" in json.dumps(row)]
    if owned:
        if matches != [group]:
            raise ValueError
        if enabled:
            return raw
        events.remove(group)
        if not events:
            del hooks["SessionStart"]
        if not hooks:
            del doc[field]
    else:
        if matches:
            raise ValueError
        events.append(group)
    return (json.dumps(doc, ensure_ascii=False, indent=2, allow_nan=False) + "\n").encode()


def plan(adapter, env, scope, enabled, owned, path, *, namespace=False, plugin=None, hint=""):
    if scope is not Scope.GLOBAL or enabled is None:
        return [Unsupported(adapter.id, Kind.HOOKS, "no Terminal hook requested")]
    claimed = KEY in owned
    request = enabled if isinstance(enabled, Launch) else None
    enabled = request.enabled if request else enabled
    if not enabled and not claimed:
        return []
    ref = ItemRef(adapter.id, Kind.HOOKS, KEY)
    if not request:
        return [
            Conflict(
                adapter.id,
                Kind.HOOKS,
                KEY,
                "Terminal launcher has not passed live verification on this platform",
                path,
            )
        ]
    if not request.interpreter:
        return [
            Conflict(
                adapter.id,
                Kind.HOOKS,
                KEY,
                "install in a persistent Python environment with isolated imports",
                path,
            )
        ]
    try:
        if os.path.lexists(path) and (path.is_symlink() or not path.is_file()):
            raise ValueError
        if path.resolve().is_relative_to(env.config_dir.resolve()):
            raise ValueError
        raw = path.read_bytes() if path.is_file() else None
        argv = launcher(adapter, env, request.interpreter)
        if plugin:
            content = plugin(argv)
            if (claimed and raw != content) or (not claimed and raw is not None):
                raise ValueError
            data = content if enabled else b""
        else:
            data = _json_edit(
                raw, [*argv, "--native"], env.platform == "windows", namespace, claimed, enabled
            )
    except (ValueError, OSError, RuntimeError, subprocess.SubprocessError, RecursionError):
        return [
            Conflict(
                adapter.id,
                Kind.HOOKS,
                KEY,
                "unsafe launcher or foreign, missing or edited hook; left alone",
                path,
            )
        ]
    if data == raw:
        return []
    action = "install" if enabled else "remove"
    return [
        EditFile(
            path=path,
            transform=lambda current: data,
            expect_sha256=None if raw is None else hashlib.sha256(raw).hexdigest(),
            description=f"{action} {adapter.label} Terminal notice{hint if enabled else ''}",
            sensitive=True,
            claims=(ref,) if enabled else (),
            releases=() if enabled else (ref,),
            retire_plugin=bool(plugin and not enabled),
        )
    ]
