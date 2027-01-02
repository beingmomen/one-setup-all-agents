"""Conservative evidence for native command hooks with piped stdin and stdout."""

from __future__ import annotations

import os
from pathlib import Path


def foreground() -> bool:
    """A controlling terminal is necessary, never sufficient on its own."""
    if os.name == "nt":
        import ctypes

        processes = (ctypes.c_ulong * 64)()
        count = ctypes.windll.kernel32.GetConsoleProcessList(processes, len(processes))
        return 1 < count <= len(processes) and os.getppid() in processes[:count]
    try:
        fd = os.open("/dev/tty", os.O_RDONLY | os.O_NOCTTY)
        try:
            return os.tcgetpgrp(fd) == os.getpgrp()
        finally:
            os.close(fd)
    except OSError:
        return False


def native_event(data: dict) -> bool:
    """Reject negative signals even where the host normally hides headless output."""
    if any(data.get(k) is not None for k in ("agent_id", "parent_id", "parentSessionId")):
        return False
    if data.get("interactive", True) is not True or data.get("headless", False) is not False:
        return False
    if not foreground():
        return False
    if os.name == "nt":
        return True
    # The hook may have one shell between it and the interactive host. Reject
    # detached sessions and batch invocations even when launched from a TTY.
    parent = Path("/proc") / str(os.getppid())
    if (parent / "comm").read_text().strip() in {"sh", "dash", "bash", "zsh"}:
        ppid = (parent / "stat").read_text().rsplit(")", 1)[1].split()[1]
        parent = Path("/proc") / ppid
    if not os.path.samefile(parent / "fd/0", parent / "fd/1"):
        return False
    args = (parent / "cmdline").read_bytes().split(b"\0")
    return not any(arg in (b"-p", b"--print", b"exec", b"run", b"--headless") for arg in args)
