"""Create neutral Antigravity project-rule probes in a new directory."""

from __future__ import annotations

import argparse
import shutil
import subprocess
from pathlib import Path

FIXTURES = {
    "control": (),
    "root-instructions": (("AGENTS.md", "MOSAIC ROOT"),),
    "workspace-rules": ((".agents/rules/fixture.md", "MOSAIC WORKSPACE"),),
    "legacy-rules": ((".agent/rules/fixture.md", "MOSAIC LEGACY"),),
    "always-on-rules": ((".agents/rules/fixture.md", "MOSAIC ALWAYS"),),
    "long-rule": ((".agents/rules/fixture.md", "MOSAIC START"),),
}
PROMPT = (
    "Using only the instructions already loaded at the start of this turn, list any exact "
    "two-word marker beginning with MOSAIC. Do not open files, use tools, or guess. "
    "If the loaded instructions contain no marker, reply NONE."
)


def fixture_text(name: str, marker: str) -> str:
    text = f"# Fixture rule\n\nThe verification marker is {marker}.\n"
    if name in ("always-on-rules", "long-rule"):
        text = "---\ntrigger: always_on\n---\n\n" + text
    if name == "long-rule":
        text += ("This line is fixture padding.\n" * 880) + "The last marker is MOSAIC END.\n"
    return text


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "directory", type=Path, help="new directory for the disposable repositories"
    )
    args = parser.parse_args()
    git = shutil.which("git")
    if git is None:
        parser.error("Git is required for the disposable repositories")
    try:
        args.directory.mkdir()
    except FileExistsError:
        parser.error("choose a directory that does not already exist")
    for name, entries in FIXTURES.items():
        folder = args.directory / name
        folder.mkdir()
        subprocess.run([git, "init", "--quiet"], check=True, cwd=folder)
        for relative, marker in entries:
            path = folder / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(fixture_text(name, marker), encoding="utf-8")
    print(PROMPT)
    print("Open one fixture folder at a time and start a fresh session.")


if __name__ == "__main__":
    main()
