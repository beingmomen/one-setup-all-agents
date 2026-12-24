"""State directories of format 1, exactly as version 0.1.2 left them. Not collected as tests.

The documents have the same fields and values as what 0.1.2 itself writes for such a run (compared
by hand with tag v0.1.2). `write` never goes through the engine, which only writes format 2 now.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Sequence
from pathlib import Path

import _bootstrap  # noqa: F401  (adds src/ to sys.path)
from one_setup_all_agents.engine import backup
from one_setup_all_agents.model import Env, ItemRef

CREATED = "2026-11-06T10:15:00Z"


def _refs(refs: Sequence[ItemRef]) -> list[dict]:
    return [{"tool": r.tool, "kind": r.kind.value, "key": r.key} for r in refs]


class Format1:
    """Builds one operation, then writes its journal and the ledger."""

    def __init__(self, env: Env, op_id: str = "20261106T101500Z-00aa") -> None:
        self.state = env.state_dir
        self.op_id = op_id
        self.entries: list[dict] = []

    def edit(self, path: Path, new: bytes, *, claims=(), status="done", releases=()) -> None:
        """An edit of `path` that ran: the file holds `new` now."""
        seq = len(self.entries) + 1
        before = backup.capture(self.state, self.op_id, path, seq)
        path.write_bytes(new)
        after = {**backup.describe(path)}
        self.entries.append(
            {
                "seq": seq,
                "type": "edit_file",
                "status": status,
                "description": f"edit {path.name}",
                "path": str(path),
                "claims": _refs(claims),
                "releases": _refs(releases),
                "real_path": str(path),
                "before": before,
                "after": after,
                "created_dirs": [],
            }
        )
        assert after["sha256"] == hashlib.sha256(new).hexdigest()

    def cli(self, argv, inverse, description, *, code=0, claims=(), releases=()) -> None:
        """A tool command that ran. `code` None: the process died while the command ran."""
        entry = {
            "seq": len(self.entries) + 1,
            "type": "run_cli",
            "status": {0: "done", None: "planned"}.get(code, "failed"),
            "description": description,
            "argv": list(argv),
            "inverse_argv": list(inverse),
            "before": None,
            "after": None,
            "claims": _refs(claims),
            "releases": _refs(releases),
        }
        if code is not None:
            entry["result"] = {"exit_code": code}
        if code:
            entry["error"] = f"VerificationError: CLI entry {entry['seq']} exited with code {code}"
        self.entries.append(entry)

    def write(self, status="done", *, in_ledger=True, owned: dict | None = None, **fields) -> str:
        """Write the journal (`fields`: more of its fields) and a ledger with this operation."""
        head = {
            "id": self.op_id,
            "label": "sync",
            "created": CREATED,
            "status": status,
            "kind": "apply",
            "undoes": None,
        }
        doc = {
            "format": "one-setup-all-agents/journal",
            "version": 1,
            **head,
            "pinned": False,
            "entries": self.entries,
            **fields,
        }
        if status == "failed":
            error = next(e["error"] for e in self.entries if "error" in e)
            doc.update(pending_revert=True, error=error)
        ledger = {
            "format": "one-setup-all-agents/ledger",
            "version": 1,
            "owned": owned or {},
            "operations": [head] if in_ledger else [],
        }
        folder = self.state / "ops" / self.op_id
        (folder / "files").mkdir(parents=True, exist_ok=True)
        for path, data in ((folder / "journal.json", doc), (self.state / "ledger.json", ledger)):
            path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
        return self.op_id


def versions(state: Path) -> tuple[int, list[int]]:
    """The version of the ledger, and of the journals (lowest first)."""
    ledger = json.loads((state / "ledger.json").read_text("utf-8"))
    journals = (state / "ops").glob("*/journal.json")
    return ledger["version"], sorted(json.loads(p.read_text("utf-8"))["version"] for p in journals)
