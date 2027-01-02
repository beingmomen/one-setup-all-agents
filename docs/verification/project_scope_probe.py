"""Probe project configuration on installed CLIs using disposable homes and Git fixtures."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import tempfile
from pathlib import Path


def inventory(root: Path) -> dict[str, str]:
    """Record relative file names and content without including machine paths."""
    return {
        path.relative_to(root).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in root.rglob("*")
        if path.is_file() and not path.is_symlink()
    }


def changes(before: dict, after: dict) -> list[str]:
    return sorted(
        name for name in before.keys() | after.keys() if before.get(name) != after.get(name)
    )


class Fixture:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.home = root / "home"
        self.home.mkdir()
        self.codex = self.home / ".codex"
        self.env = {
            name: os.environ[name]
            for name in ("PATH", "SystemRoot", "WINDIR", "ComSpec", "PATHEXT")
            if name in os.environ
        }
        self.env.update(
            {
                "HOME": str(self.home),
                "USERPROFILE": str(self.home),
                "CODEX_HOME": str(self.codex),
                "CLAUDE_CONFIG_DIR": str(self.home / ".claude"),
                "XDG_CONFIG_HOME": str(self.home / "config"),
                "XDG_STATE_HOME": str(self.home / "state"),
                "XDG_DATA_HOME": str(self.home / "data"),
                "XDG_CACHE_HOME": str(self.home / "cache"),
                "APPDATA": str(self.home / "appdata"),
                "LOCALAPPDATA": str(self.home / "localappdata"),
                "GIT_CONFIG_NOSYSTEM": "1",
                "GIT_CONFIG_GLOBAL": str(root / "git-config"),
                "GIT_TERMINAL_PROMPT": "0",
            }
        )

    def run(self, tool: str, *args: str, cwd: Path | None = None) -> str:
        result = subprocess.run(
            [tool, *args],
            cwd=cwd or self.root,
            env=self.env,
            text=True,
            encoding="utf-8",
            capture_output=True,
            timeout=60,
        )
        if result.returncode:
            raise RuntimeError(f"{Path(tool).name} {args[0]} exited {result.returncode}")
        return result.stdout

    def repo(self, name: str) -> Path:
        checkout = self.root / name
        checkout.mkdir()
        self.run("git", "init", "--quiet", cwd=checkout)
        return checkout


def put(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def codex_probe(fixture: Fixture, binary: str) -> dict:
    repo = fixture.repo("checkout")
    child = repo / "child"
    child.mkdir()
    global_config = fixture.codex / "config.toml"
    project_config = repo / ".codex" / "config.toml"
    put(fixture.codex / "AGENTS.md", "FIXTURE_GLOBAL_CODEX\n")
    put(repo / "AGENTS.md", "FIXTURE_PROJECT_CODEX\n")
    global_server = '[mcp_servers.demo]\ncommand = "fixture-global"\n'
    project_server = '[mcp_servers.demo]\ncommand = "fixture-project"\n'
    put(project_config, project_server)
    cases = {}
    for trust in ("trusted", "untrusted"):
        put(
            global_config,
            global_server + f'[projects.{json.dumps(str(repo))}]\ntrust_level = "{trust}"\n',
        )
        config_bytes = global_config.read_bytes()
        checkout_before = inventory(repo)
        home_before = inventory(fixture.home)
        cases[trust] = {}
        for name, cwd in (("root", repo), ("child", child)):
            prompt = fixture.run(binary, "debug", "prompt-input", "fixture", cwd=cwd)
            mcp = fixture.run(binary, "mcp", "list", "--json", cwd=cwd)
            cases[trust][name] = {
                "global_instructions": "FIXTURE_GLOBAL_CODEX" in prompt,
                "project_instructions": "FIXTURE_PROJECT_CODEX" in prompt,
                "mcp": [value for value in ("fixture-global", "fixture-project") if value in mcp],
            }
        cases[trust]["checkout_changes"] = changes(checkout_before, inventory(repo))
        cases[trust]["home_changes"] = changes(home_before, inventory(fixture.home))
        cases[trust]["native_trust_unchanged"] = global_config.read_bytes() == config_bytes

    trust = f'[projects.{json.dumps(str(repo))}]\ntrust_level = "trusted"\n'
    put(global_config, global_server + trust)
    put(repo / "AGENTS.override.md", "FIXTURE_OVERRIDE_CODEX\n")
    put(child / "AGENTS.md", "FIXTURE_CHILD_CODEX\n")
    prompt = fixture.run(binary, "debug", "prompt-input", "fixture", cwd=child)
    override = {
        name: f"FIXTURE_{name.upper()}_CODEX" in prompt
        for name in ("global", "project", "override", "child")
    }
    (repo / "AGENTS.override.md").unlink()
    put(repo / "AGENTS.md", "FIXTURE_FIRST\n" + "z" * 100 + "\nFIXTURE_LAST\n")
    prompt = fixture.run(
        binary, "debug", "prompt-input", "-c", "project_doc_max_bytes=48", "fixture", cwd=repo
    )
    limit = {name: f"FIXTURE_{name.upper()}" in prompt for name in ("first", "last")}
    return {
        "version": fixture.run(binary, "--version").strip(),
        "discovery": cases,
        "override": override,
        "byte_limit": limit,
    }


def claudecode_probe(fixture: Fixture, binary: str) -> dict:
    repo = fixture.repo("checkout")
    other = fixture.repo("other")
    child = repo / "child"
    child.mkdir()
    # Probe the default storage location separately from the config directory override.
    del fixture.env["CLAUDE_CONFIG_DIR"]
    fixture.env["CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC"] = "1"
    storage = fixture.home / ".claude.json"
    put(storage, json.dumps({"projects": {other.as_posix(): {"hasTrustDialogAccepted": True}}}))
    fixture.run(
        "git",
        "-c",
        "user.name=Fixture",
        "-c",
        "user.email=fixture@example.invalid",
        "commit",
        "--quiet",
        "--allow-empty",
        "-m",
        "Fixture",
        cwd=repo,
    )
    linked = fixture.root / "linked"
    fixture.run("git", "worktree", "add", "--quiet", "--detach", str(linked), cwd=repo)
    alias = fixture.root / "alias"
    alias_kind = None
    if os.name == "nt" and not any(char in str(alias) for char in "%!^&|<>"):
        try:
            fixture.run("cmd.exe", "/d", "/c", "mklink", "/j", str(alias), str(repo))
            alias_kind = "junction"
        except (OSError, RuntimeError):
            alias = None
    else:
        try:
            alias.symlink_to(repo, target_is_directory=True)
            alias_kind = "symlink"
        except OSError:
            alias = None
    repo_before = inventory(repo)
    linked_before = inventory(linked)
    home_before = inventory(fixture.home)

    def read() -> dict:
        return json.loads(storage.read_text(encoding="utf-8"))

    def add(name: str, command: str, scope: str, cwd: Path) -> None:
        member = json.dumps({"type": "stdio", "command": command})
        fixture.run(binary, "mcp", "add-json", name, member, "-s", scope, cwd=cwd)

    def remove(name: str, cwd: Path) -> None:
        fixture.run(binary, "mcp", "remove", name, "-s", "local", cwd=cwd)

    def native_keys(doc: dict, cwd: Path) -> list[str]:
        norm = os.path.normcase(os.path.normpath(cwd))
        return [
            key
            for key in doc.get("projects", {})
            if os.path.normcase(os.path.normpath(key)) == norm
        ]

    def stored(cwd: Path, name: str = "demo") -> list[str]:
        doc = read()
        return [
            doc["projects"][key]["mcpServers"][name]["command"]
            for key in native_keys(doc, cwd)
            if name in doc["projects"][key].get("mcpServers", {})
        ]

    def commands(cwd: Path) -> list[str]:
        out = fixture.run(binary, "mcp", "get", "demo", cwd=cwd)
        return [
            marker
            for marker in ("fixture-user", "fixture-local", "fixture-edit", "fixture-linked")
            if marker in out
        ]

    add("unrelated", "fixture-other", "local", other)
    other_before = read()["projects"][other.as_posix()]
    add("demo", "fixture-user", "user", repo)
    entry_cwd = alias / child.name if alias is not None else child
    add("demo", "fixture-local", "local", entry_cwd)
    discovery = {"root": commands(repo), "child": commands(child), "linked": commands(linked)}
    if os.name == "nt" and len(repo.drive) == 2 and repo.drive.endswith(":"):
        reversed_drive = repo.drive.swapcase() + str(repo)[len(repo.drive) :]
        discovery["alternate_drive_case"] = (
            fixture.run(
                binary,
                "mcp",
                "get",
                "demo",
                cwd=Path(reversed_drive),
            ).count("fixture-local")
            > 0
        )
    keying = {
        name: stored(cwd) for name, cwd in (("root", repo), ("child", child), ("linked", linked))
    }
    if alias is not None:
        keying["alias"] = stored(alias)
    add("linked-demo", "fixture-linked", "local", linked)
    worktree_storage = {
        name: stored(cwd, "linked-demo") for name, cwd in (("root", repo), ("linked", linked))
    }
    remove("demo", child)
    add("demo", "fixture-edit", "local", repo)
    edited = commands(child)
    remove("demo", child)
    after_remove = commands(repo)
    add("demo", "fixture-local", "local", child)
    replay = commands(repo)
    final = read()
    project_paths = (("root", repo), ("linked", linked), ("other", other))
    return {
        "version": fixture.run(binary, "--version").strip(),
        "fixture_alias": alias_kind,
        "discovery": discovery,
        "storage_keys": keying,
        "worktree_storage": worktree_storage,
        "after_edit": edited,
        "after_remove": after_remove,
        "after_inverse": replay,
        "other_project_preserved": final["projects"][other.as_posix()] == other_before,
        "home_changes": changes(home_before, inventory(fixture.home)),
        "checkout_changes": changes(repo_before, inventory(repo)),
        "linked_checkout_changes": changes(linked_before, inventory(linked)),
        "key_spellings": {
            name: [
                {"separator": "backslash" if "\\" in key else "slash", "drive": Path(key).drive}
                for key in native_keys(final, cwd)
            ]
            for name, cwd in project_paths
        },
        "trust_fields": {
            name: {
                k: value
                for key in native_keys(final, cwd)
                for k, value in final["projects"][key].items()
                if "trust" in k.lower()
            }
            for name, cwd in project_paths
        },
    }


def opencode_probe(fixture: Fixture, binary: str) -> dict:
    repo = fixture.repo("checkout")
    child = repo / "child"
    child.mkdir()
    fixture.env.update({"OPENCODE_DISABLE_AUTOUPDATE": "1", "OPENCODE_DISABLE_MODELS_FETCH": "1"})

    def member(command: str) -> dict:
        return {"type": "local", "command": [command], "enabled": False}

    def resolved(cwd: Path) -> dict:
        raw = fixture.run(binary, "--pure", "debug", "config", cwd=cwd)
        return json.loads(raw)["mcp"]

    global_config = fixture.home / "config" / "opencode" / "opencode.json"
    put(
        global_config,
        json.dumps(
            {
                "mcp": {
                    "demo": member("fixture-global"),
                    "global-only": member("fixture-global-only"),
                }
            }
        ),
    )
    home_before = inventory(fixture.home)
    cases = {}
    for name in ("opencode.json", "opencode.jsonc"):
        project_config = repo / name
        cases[name] = {}
        for layout in ("legacy", "servers"):
            entries = {"demo": member("fixture-project"), "only-here": member("fixture-extra")}
            mcp = entries if layout == "legacy" else {"servers": entries}
            put(project_config, json.dumps({"mcp": mcp}))
            checkout_before = inventory(repo)
            from_root, from_child = resolved(repo), resolved(child)
            persisted = json.loads(project_config.read_text(encoding="utf-8"))
            cases[name][layout] = {
                "root": from_root,
                "child": from_child,
                "checkout_changes": changes(checkout_before, inventory(repo)),
                "stored_mcp_keys": sorted(persisted.get("mcp", {})),
                "added_schema": "$schema" in persisted,
            }
        project_config.unlink()
    for name, marker in (("opencode.json", "fixture-json"), ("opencode.jsonc", "fixture-jsonc")):
        put(repo / name, json.dumps({"mcp": {"demo": member(marker)}}))
    return {
        "version": fixture.run(binary, "--version").strip(),
        "discovery": cases,
        "both_files": resolved(child),
        "home_changes": changes(home_before, inventory(fixture.home)),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--codex")
    parser.add_argument("--claude")
    parser.add_argument("--opencode")
    parser.add_argument("--scratch-dir", type=Path)
    args = parser.parse_args()
    reports = {}
    if args.codex is None and args.claude is None and args.opencode is None:
        args.codex = "codex"
    for name, probe in (
        ("codex", codex_probe),
        ("claude", claudecode_probe),
        ("opencode", opencode_probe),
    ):
        binary = getattr(args, name)
        if binary is not None:
            with tempfile.TemporaryDirectory(
                prefix=f"project-scope-{name}-", dir=args.scratch_dir
            ) as tmp:
                reports[name] = probe(Fixture(Path(tmp).resolve()), binary)
    print(json.dumps(reports, indent=2))


if __name__ == "__main__":
    main()
