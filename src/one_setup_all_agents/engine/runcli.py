"""Run a tool's own CLI for a `RunCli` op, through an injectable runner.

A runner is a function `argv -> exit code`. The engine never builds a shell string and never
uses `shell=True`. Tests pass a fake runner, so no real tool ever runs in a test.

Exit code 0 alone does not verify a command (docs/decisions/0027). The engine reads the one item
that the step names, through its observer, right before and after the command. A forward command is
verified when it returned 0 and the item is as wanted; an inverse, when it returned 0 and the item
is as it was before the forward command. Only the inverse of a format-1 entry, which names no item,
counts as done on exit code 0.

A runner raises `NotLaunchedError` when it created no process: then nothing changed. After any other
exception or a nonzero exit the outcome is unknown. Output of the command is captured and discarded:
it is never printed or stored, because it can echo secrets.
"""

from __future__ import annotations

import shutil
import subprocess
from collections.abc import Callable, Sequence

from .._core.mask import mask_args
from ..model import Env
from .errors import NotLaunchedError

Runner = Callable[[Sequence[str]], int]

DEFAULT_TIMEOUT = 120.0


def default_runner(env: Env | None = None, *, timeout: float = DEFAULT_TIMEOUT) -> Runner:
    """The real runner: `subprocess.run` with an argv list. The program is looked up on PATH.

    `shutil.which` resolves the program first, so on Windows a `tool.cmd` shim is found the way
    a shell would find it. A program that is not found raises `NotLaunchedError`; an exit code 127
    comes from a process that ran.
    An environment given in `env.environ` is used for the child; an empty one means "inherit".
    """
    environ = dict(env.environ) if env is not None and env.environ else None

    def run(argv: Sequence[str]) -> int:
        argv = list(argv)
        program = shutil.which(argv[0], path=(environ or {}).get("PATH")) or argv[0]
        try:
            done = subprocess.run(
                [program, *argv[1:]],
                shell=False,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                timeout=timeout,
                env=environ,
                check=False,
            )
        except FileNotFoundError:  # only from the start of the process
            (shown,) = mask_args(argv[:1])
            raise NotLaunchedError(f"the program {shown} was not found") from None
        return done.returncode

    return run
