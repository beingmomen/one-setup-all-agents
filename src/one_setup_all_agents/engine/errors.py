"""The engine's errors. Every message is safe to print: it names paths and items, never contents.

Messages that quote a command or a description go through `_core.mask.mask_text` first.
"""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path

from ..model import Env
from ..paths import state_dir_option


class EngineError(Exception):
    """Base class of every error the engine raises on purpose."""


class EngineLockedError(EngineError):
    """Another engine run holds the lock of this state directory (docs/decisions/0010)."""


class PlanError(EngineError):
    """The plan cannot be executed as given (checked before anything is touched)."""


class PlaceError(PlanError):
    """Ops of one plan meet in one place on disk, or it cannot be told where one of them writes.

    `ops` are the ones in question.
    """

    def __init__(self, message: str, ops: Sequence[object]) -> None:
        self.ops = tuple(ops)
        super().__init__(message)


class StaleError(EngineError):
    """Something is not as the confirmed plan saw it, noticed while the run was already going on."""


class BackupError(EngineError):
    """A path is in a state the engine cannot capture or restore (for example a real folder)."""


class LinkError(EngineError):
    """A `Link` op was refused or failed."""


class VerificationError(EngineError):
    """After an op ran, the path or the command result did not match the expected state."""


class NotLaunchedError(EngineError):
    """A runner did not start the command: no process was created, so nothing can have changed.

    Any other failure of a runner (a nonzero exit, also 127, a timeout, another exception) leaves
    the outcome unknown.
    """


class JournalError(EngineError):
    """The journal or ledger on disk is missing, unreadable or not in the known format."""

    def advice(self) -> str:
        """The problem and what the user can do about it."""
        return f"{self}; restore from backup or reinitialise"


class NewerFormatError(JournalError):
    """A newer version wrote the state directory. The state is fine, so it must not be repaired."""

    def advice(self) -> str:
        return str(self)


def undo_command(env: Env, options: str = "") -> str:
    """An `undo` command that a person can copy: it names the state directory of this run, unless
    that is the one the command finds by itself."""
    return f"all-agents{state_dir_option(env)} undo" + (f" {options}" if options else "")


def recovery_command(env: Env, op_id: str, *, force: bool = False) -> str:
    return undo_command(env, f"--recover {op_id}" + (" --force" if force else ""))


class StateDirError(EngineError):
    """The state directory cannot be made private, so no backup is written to it (0036)."""


class OpenOperationError(EngineError):
    """An earlier operation did not finish (a crash, or a revert that was interrupted).

    `apply_plan` refuses to start until `recover_operation` has put it right.
    """

    def __init__(self, op_ids: Sequence[str]) -> None:
        self.op_ids = list(op_ids)
        super().__init__(
            f"unfinished operation(s): {', '.join(self.op_ids)}. An earlier run did not complete; "
            "call engine.apply.recover_operation(env) to put its changes back before applying again"
        )

    def recovery_hint(self, env: Env) -> str:
        commands = ", ".join(f"`{recovery_command(env, op_id)}`" for op_id in reversed(self.op_ids))
        return f"an earlier run did not finish; run {commands} to recover"


class RevertError(EngineError):
    """A revert was refused (drift) or stopped half way.

    `drifted` lists the paths whose current state differs from what the journal recorded; when it
    is set nothing was changed. `partial` is True when some entries were already put back; the
    journal keeps track, and calling the revert again continues where it stopped.
    `inspection_required` means a CLI step still needs manual acknowledgement. `resume` is the
    command that continues, when it is not the recovery of `recovery_id` or `op_id`.
    """

    def __init__(
        self,
        message: str,
        *,
        op_id: str,
        drifted: Sequence[Path] = (),
        partial: bool = False,
        manual_recovery: bool = False,
        inspection_required: bool = False,
        recovery_id: str | None = None,
        resume: str | None = None,
    ) -> None:
        self.op_id = op_id
        self.drifted = list(drifted)
        self.partial = partial
        self.manual_recovery = manual_recovery
        self.inspection_required = inspection_required
        self.recovery_id = recovery_id
        self.resume = resume
        super().__init__(message)


class ApplyError(EngineError):
    """`apply_plan` failed. By the time this is raised the engine has already tried to revert.

    `reverted` is True when every entry done in the run was put back. When it is False the
    message says why, and `recover_operation` (or `revert_operation`) can finish the job.
    `stale` is True when the run stopped because the confirmed plan did not fit any more.
    """

    def __init__(
        self, message: str, *, op_id: str | None, reverted: bool, stale: bool = False
    ) -> None:
        self.op_id = op_id
        self.reverted = reverted
        self.stale = stale
        super().__init__(message)
