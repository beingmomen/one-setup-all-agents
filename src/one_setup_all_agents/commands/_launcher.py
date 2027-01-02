"""Check the interpreter only at hook setup, never during ordinary reads."""

import subprocess
import sys
import tempfile
from dataclasses import replace
from functools import lru_cache
from pathlib import Path

from .. import config_source
from ..adapters._hooks import KEY, Launch
from ..engine import journal
from ..model import Kind


@lru_cache(maxsize=4)
def _probe(executable: str, prefix: str) -> tuple[str, ...]:
    # Check the venv location as well as the target of the interpreter symlink.
    temp = Path(tempfile.gettempdir()).resolve()
    for path in (Path(executable), Path(prefix)):
        if not path.is_absolute():
            raise ValueError
        for location in (path.absolute(), path.resolve()):
            parts = [p.lower() for p in location.parts]
            if location.is_relative_to(temp) or any(
                p.startswith("archive-v") or p in (".cache", "uv-cache") for p in parts
            ):
                raise ValueError
    for flags in (("-I", "-B"), ("-B", "-E", "-P")):
        result = subprocess.run(
            [executable, *flags, "-c", "import one_setup_all_agents.drift.session"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=5,
        )
        if result.returncode == 0:
            return (executable, *flags)
    raise ValueError


def with_launchers(env, source, desired, adapters):
    """Return a planning copy. Keep the user settings unchanged for stale checks."""
    result = dict(desired)
    owned = journal.owned(env.state_dir)
    for adapter in adapters:
        state = desired[adapter.id]
        settings = source.tools.get(adapter.id)
        enabled = bool(settings and settings.drift_warning)
        if enabled and (adapter.id, env.platform) not in config_source.VERIFIED_TERMINALS:
            result[adapter.id] = replace(state, hooks=True)
            continue
        if not enabled and KEY not in owned.get(adapter.id, {}).get(Kind.HOOKS.value, ()):
            continue
        try:
            interpreter = _probe(sys.executable, sys.prefix)
        except (OSError, ValueError, subprocess.SubprocessError):
            interpreter = ()
        result[adapter.id] = replace(state, hooks=Launch(enabled, interpreter))
    return result
