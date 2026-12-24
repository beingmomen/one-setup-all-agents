"""Locations of the user's source config and of the engine state, per OS.

Decided in docs/decisions/0002-config-and-state-locations.md:

    Windows  config: %APPDATA%/one-setup-all-agents       state: %LOCALAPPDATA%/one-setup-all-agents
    Linux    config: $XDG_CONFIG_HOME or ~/.config        state: $XDG_STATE_HOME or ~/.local/state
    macOS    the same as Linux

The overrides `ALL_AGENTS_CONFIG_DIR` and `ALL_AGENTS_STATE_DIR` beat these. The global flags
`--config-dir` and `--state-dir` beat everything (`context.default_context`).
The functions are pure: they take the environment mapping, the platform and the home
directory as arguments, so tests can use a fake home and never read the real one.
"""

from __future__ import annotations

import os
import re
import shlex
import sys
from collections.abc import Mapping
from pathlib import Path, PurePath

from ._core.mask import mask_fallbacks, mask_text
from .model import Env

APP_DIR = "one-setup-all-agents"
ENV_CONFIG_DIR = "ALL_AGENTS_CONFIG_DIR"
ENV_STATE_DIR = "ALL_AGENTS_STATE_DIR"


def detect_platform() -> str:
    """'windows', 'macos' or 'linux' (anything POSIX that is not macOS)."""
    if sys.platform.startswith("win"):
        return "windows"
    if sys.platform == "darwin":
        return "macos"
    return "linux"


def _absolute_env(environ: Mapping[str, str], name: str) -> Path | None:
    """An environment variable holding an absolute path, else None (XDG ignores relative ones)."""
    value = environ.get(name)
    if value and Path(value).is_absolute():
        return Path(value)
    return None


def config_dir(environ: Mapping[str, str], platform: str, home: Path) -> Path:
    """Return the directory that holds the user's source config."""
    override = environ.get(ENV_CONFIG_DIR)
    if override:
        return Path(override)
    home = Path(home)
    if platform == "windows":
        base = _absolute_env(environ, "APPDATA") or home / "AppData" / "Roaming"
    else:
        base = _absolute_env(environ, "XDG_CONFIG_HOME") or home / ".config"
    return base / APP_DIR


def state_dir(environ: Mapping[str, str], platform: str, home: Path) -> Path:
    """Return the directory that holds the journal, backups and lock."""
    override = environ.get(ENV_STATE_DIR)
    if override:
        return Path(override)
    home = Path(home)
    if platform == "windows":
        base = _absolute_env(environ, "LOCALAPPDATA") or home / "AppData" / "Local"
    else:
        base = _absolute_env(environ, "XDG_STATE_HOME") or home / ".local" / "state"
    return base / APP_DIR


# -- showing a path ------------------------------------------------------------------------------


def _home_pattern(home: Path, platform: str) -> re.Pattern | None:
    spellings = {str(home), PurePath(home).as_posix()}
    spellings.discard("")
    if not spellings or spellings <= {".", "/", "\\"}:
        return None  # nothing meaningful to mask
    flags = re.IGNORECASE if platform == "windows" else 0
    ordered = sorted(spellings, key=len, reverse=True)
    return re.compile("|".join(re.escape(s) for s in ordered), flags)


def mask_home(text: str, env: Env) -> str:
    """Replace the home folder, in either separator style, by `~` (so a report is safe to paste)."""
    pattern = _home_pattern(Path(env.home), env.platform)
    return pattern.sub("~", text) if pattern else text


def expand_home(text: str, home: Path) -> Path:
    """`text` as a path, with a leading `~` as the home folder. No shell does that inside quotes."""
    if text == "~":
        return Path(home)
    seps = ("~/", "~\\") if os.sep == "\\" else ("~/",)
    return Path(home) / text[2:] if text.startswith(seps) else Path(text)


#: What a double quoted text may not hold: cmd.exe or PowerShell would change it.
_WINDOWS_SPECIAL = set('"$`%!\u201c\u201d\u201e')
_HIDDEN_DIR = '"<your state directory>"'
_HIDDEN_CONFIG = '"<your shared config directory>"'


def state_dir_option(env: Env) -> str:
    """` --state-dir "..."` for a command to copy, or nothing when `env` uses the default directory
    (docs/decisions/0027) and `ALL_AGENTS_STATE_DIR` does not send that command to another one.

    The home folder is shown as `~`, which the flag expands itself. A path that could not be copied
    from the output (it would be masked, or a shell would change it) is a marked placeholder.
    """
    unset = {k: v for k, v in env.environ.items() if k.upper() != ENV_STATE_DIR}
    default = state_dir(unset, env.platform, env.home)
    without = state_dir(env.environ, env.platform, env.home)
    return _dir_option(env, "--state-dir", env.state_dir, default, without, _HIDDEN_DIR)


def config_dir_option(env: Env) -> str:
    """The same for `--config-dir`: without it the command would read another shared config."""
    unset = {k: v for k, v in env.environ.items() if k.upper() != ENV_CONFIG_DIR}
    default = config_dir(unset, env.platform, env.home)
    without = config_dir(env.environ, env.platform, env.home)
    return _dir_option(env, "--config-dir", env.config_dir, default, without, _HIDDEN_CONFIG)


def _dir_option(
    env: Env, flag: str, directory: Path, default: Path, without: Path, placeholder: str
) -> str:
    """`without`: where a command without the flag goes. It is compared as it is written, because a
    relative one leads elsewhere from another folder."""
    actual = os.path.abspath(directory)
    places = (actual, os.path.abspath(default), without)
    if {os.path.normcase(p) for p in places} == {os.path.normcase(actual)}:
        return ""
    text = mask_home(actual, env)
    if env.platform == "windows" and text.startswith("\\\\"):
        text = text.replace("\\", "/")  # Git Bash takes one of two backslashes away, also in quotes
    if env.platform == "windows":
        quoted = None if _WINDOWS_SPECIAL & set(text) or text.endswith("\\") else f'"{text}"'
    else:
        quoted = shlex.quote(text) if "'" not in text else None
    if (
        quoted is None
        or mask_text(mask_fallbacks(f"{flag} {quoted}")) != f"{flag} {quoted}"
        or not text.isprintable()
        or os.path.normcase(expand_home(text, env.home)) != os.path.normcase(actual)
    ):
        quoted = placeholder
    return f" {flag} {quoted}"


def build_env(environ: Mapping[str, str] | None = None, home: Path | None = None) -> Env:
    """Build the `Env` for the running machine (or for a fake one in tests)."""
    environ = os.environ if environ is None else environ
    home = Path(home) if home is not None else Path.home()
    platform = detect_platform()
    return Env(
        home=home,
        platform=platform,
        environ=dict(environ),
        config_dir=config_dir(environ, platform, home),
        state_dir=state_dir(environ, platform, home),
    )
