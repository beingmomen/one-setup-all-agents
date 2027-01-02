"""Read-only Terminal notice child (ADRs 0025 and 0044).

TUI plugins supply a bounded envelope. Native hooks require terminal evidence
in addition to a verified event and an eligible root session.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import threading
from dataclasses import replace
from pathlib import Path

_MAX_INPUT = 65536


def _message(env, adapter, ids):
    from ..commands._drift import KINDS, _observe, tool_views
    from ..commands._state import unfinished_operations
    from ..config_source import (
        SOURCE_CONFIG_NAME,
        SourceError,
        desired_for,
        load_source,
        load_source_texts,
    )
    from ..engine import journal
    from ..model import SOURCE_SCOPE, Plan
    from ..reader import read_tool
    from .classify import state_of
    from .defer import signature
    from .model import State

    host = adapter.id
    # Validate the opt-in independently of the MCP file and other shared data.
    raw = (env.config_dir / SOURCE_CONFIG_NAME).read_bytes().decode("utf-8-sig")
    settings = load_source_texts(raw, ids, _session=True).tools.get(host)
    if not settings or not settings.enabled or not settings.drift_warning:
        return ""
    operations = unfinished_operations(env.state_dir, {*ids, SOURCE_SCOPE})
    if any(op["unknown_scope"] for op in operations):
        return ""
    if any(pair["tool"] == host for op in operations for pair in op["affected"]):
        return "all-agents: unfinished operation. Run 'all-agents status'."
    tables = journal.read_ledger(env.state_dir)
    ledger = tables.get(journal.OWNED, {})
    deferred = tables.get(journal.DEFERRED, {}).get(host, {})
    try:
        source = load_source(env.config_dir, ids, _session=True)
    except SourceError:
        if (env.config_dir / SOURCE_CONFIG_NAME).read_bytes().decode("utf-8-sig") != raw:
            return ""
        return "all-agents: drift check skipped, source config invalid. Run 'all-agents status'."
    if source.tools.get(host) != settings:
        return ""
    reading = read_tool(adapter, env)
    if reading.problems:
        return ""
    desired = {host: desired_for(source, host)}
    view = tool_views(source, [adapter], [reading], desired, ledger)[host]
    plan = Plan()  # No planned effects, detection, version probes or writer lock.
    states = set()
    for kind in KINDS:
        if kind not in adapter.capabilities:
            continue
        for item in _observe(env, view, kind, plan, bounded=True):
            if item.excluded:
                continue
            state = state_of(item)
            if state is State.UNREADABLE:
                return ""
            if state is not None:
                saved = deferred.get(kind.value, {}).get(item.ref.key)
                if saved is None or saved != signature(item):
                    states.add(state)
    if not states:
        return ""
    reason = "settings only in this tool" if states == {State.LOCAL_ONLY} else "settings differ"
    return f"all-agents: {reason}. Run 'all-agents status --details'."


def _notice(argv, data, env):
    if not isinstance(data, dict):
        return ""
    parser = argparse.ArgumentParser(add_help=False, allow_abbrev=False, exit_on_error=False)
    parser.add_argument("--host")
    parser.add_argument("--native", action="store_true")
    parser.add_argument("--config-dir", type=Path)
    parser.add_argument("--state-dir", type=Path)
    parser.add_argument("--env", action="append", default=[])
    args, extra = parser.parse_known_args(argv)
    if extra or not args.host or not all(
        p and p.is_absolute() for p in (args.config_dir, args.state_dir)
    ):
        return ""

    if args.native:
        from .terminal import native_event

        if not native_event(data):
            return ""
        event = data
    else:
        if any(data.get(key) is not True for key in ("terminal", "interactive", "root")):
            return ""
        event = data.get("event")
        if not isinstance(event, dict):
            return ""

    from ..adapters import ADAPTERS, get_adapter

    adapter = get_adapter(args.host)
    if not adapter.session_context(event, env.environ):
        return ""
    overrides = {}
    for pair in args.env:
        name, _, value = pair.partition("=")
        if (
            name not in adapter.override_env_names or name in overrides
            or not Path(value).is_absolute()
        ):
            return ""
        overrides[name] = value
    env = replace(
        env, config_dir=args.config_dir, state_dir=args.state_dir,
        environ={**env.environ, **overrides},
    )
    message = _message(env, adapter, [a.id for a in ADAPTERS])
    return adapter.render_notice(message) if message else ""


def main(argv: list[str]) -> int:
    """Run in a dedicated interpreter with -I -B. All failures leave the host usable."""
    if os.environ.get("ALL_AGENTS_NO_DRIFT_WARNING"):
        return 0
    timer = None
    try:
        ms = int(os.environ.get("ALL_AGENTS_HOOK_TIMEOUT_MS", "1000"))
        if not 0 < ms < 2000:
            return 0
        timer = threading.Timer(ms / 1000, os._exit, args=(0,))
        timer.daemon = True
        timer.start()
        from ..paths import build_env

        raw = sys.stdin.buffer.read(_MAX_INPUT + 1)
        if len(raw) <= _MAX_INPUT:
            line = _notice(argv, json.loads(raw), build_env())
            if line and line.isascii() and line.isprintable():
                os.write(1, (line + "\n").encode("ascii"))
    except (Exception, SystemExit):
        pass
    finally:
        if timer is not None:
            timer.cancel()
    return 0
