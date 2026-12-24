"""The global `--state-dir`, and the commands that a person copies (docs/decisions/0027)."""

import io
import os
import re
import shlex
import shutil
import subprocess
import sys
import unittest
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
from pathlib import Path
from unittest import mock

import _bootstrap  # noqa: F401  (adds src/ to sys.path)
from engine_support import POSIX, WINDOWS, EngineCase, FakeRunner
from one_setup_all_agents.cli import build_parser, main
from one_setup_all_agents.context import default_context
from one_setup_all_agents.engine import journal
from one_setup_all_agents.engine.errors import OpenOperationError, recovery_command, undo_command
from one_setup_all_agents.model import Env
from one_setup_all_agents.paths import build_env, config_dir_option, state_dir_option
from status_support import StatusCase

PLACEHOLDER = '"<your state directory>"'


def split(command: str) -> list[str]:
    """The arguments that a shell gives the program for a printed command."""
    if POSIX:
        return shlex.split(command)
    return [quoted or plain for quoted, plain in re.findall(r'"([^"]*)"|(\S+)', command)]


class OptionCase(EngineCase):
    def setUp(self) -> None:
        super().setUp()
        self.environ = {"USERPROFILE": str(self.home), "HOME": str(self.home)}

    def context_env(self, *argv: str) -> Env:
        """The `Env` that the command line `argv` gives."""
        with mock.patch(
            "one_setup_all_agents.context.build_env",
            lambda: build_env(self.environ, home=self.home),
        ):
            return default_context(build_parser().parse_args(argv)).env


class PrecedenceTests(OptionCase):
    def test_the_flag_then_the_variable_then_the_default(self):
        default = self.context_env("status").state_dir
        self.assertIn(self.home, default.parents)
        self.environ["ALL_AGENTS_STATE_DIR"] = str(self.root / "from-variable")
        self.assertEqual(self.context_env("status").state_dir, self.root / "from-variable")
        flag = str(self.root / "from-flag")
        env = self.context_env("--state-dir", flag, "status")
        self.assertEqual(env.state_dir, Path(flag))
        self.assertEqual(env.config_dir, self.context_env("status").config_dir)

    def test_a_relative_path_and_the_home_folder(self):
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(self.root)
        self.assertEqual(
            os.path.realpath(self.context_env("--state-dir", "near", "status").state_dir),
            os.path.realpath(self.root / "near"),
        )
        for text, expected in (("~/st ate", self.home / "st ate"), ("~", self.home)):
            self.assertEqual(self.context_env("--state-dir", text, "status").state_dir, expected)
            self.assertEqual(self.context_env("--config-dir", text, "status").config_dir, expected)
        other = self.context_env("--state-dir", "~somebody", "status").state_dir
        self.assertEqual(other.name, "~somebody", "that is a name, not the home folder")

    def test_an_empty_value_and_a_flag_after_the_command_are_usage_errors(self):
        for argv in (["--state-dir", "", "status"], ["--state-dir=", "undo"], ["--state-dir"],
                     ["undo", "--state-dir", "x"]):
            with self.subTest(argv=argv), redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit) as caught:
                    build_parser().parse_args(argv)
                self.assertEqual(caught.exception.code, 2)


class HintTests(OptionCase):
    def test_the_default_directory_is_not_named(self):
        env = self.context_env("status")
        self.assertEqual(undo_command(env), "all-agents undo")
        self.assertEqual(recovery_command(env, "ID", force=True),
                         "all-agents undo --recover ID --force")
        self.environ["ALL_AGENTS_STATE_DIR"] = str(env.state_dir)  # the same place
        self.assertEqual(state_dir_option(self.context_env("status")), "")

    def test_the_printed_command_leads_to_the_same_directory(self):
        folders = ["state", "with space", "it is (1)", "a&b;c", "#hash"]
        for base in (self.root, self.home):
            for name in folders:
                with self.subTest(base=base.name, name=name):
                    folder = str(base / name)
                    env = self.context_env("--state-dir", folder, "status")
                    program, *argv = split(recovery_command(env, "20261106T101500Z-00aa"))
                    self.assertEqual(program, "all-agents")
                    args = build_parser().parse_args(argv)
                    self.assertEqual((args.command, args.recover), ("undo", "20261106T101500Z-00aa"))
                    self.assertEqual(self.context_env(*argv).state_dir, env.state_dir)

    def test_a_directory_from_the_variable_is_named_too(self):
        self.environ["ALL_AGENTS_STATE_DIR"] = str(self.root / "elsewhere")
        env = self.context_env("status")
        _program, *argv = split(undo_command(env, "--force"))
        del self.environ["ALL_AGENTS_STATE_DIR"]  # another terminal does not have it
        self.assertEqual(self.context_env(*argv).state_dir, env.state_dir)

    def test_the_default_directory_is_named_when_the_variable_leads_elsewhere(self):
        default = self.context_env("status").state_dir
        for elsewhere in (str(self.root / "elsewhere"), "relative"):
            with self.subTest(elsewhere=elsewhere):
                self.environ["ALL_AGENTS_STATE_DIR"] = elsewhere
                env = self.context_env("--state-dir", str(default), "status")
                _program, *argv = split(undo_command(env))
                self.assertEqual(self.context_env(*argv).state_dir, default)

    def test_a_relative_variable_that_leads_to_the_default_only_from_here(self):
        default = self.context_env("status").state_dir
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(self.root)
        self.environ["ALL_AGENTS_STATE_DIR"] = os.path.relpath(default, self.root)
        self.assertIn("--state-dir", undo_command(self.context_env("status")))

    @unittest.skipUnless(WINDOWS, "a network path of Windows")
    def test_a_network_path_reaches_the_program_in_every_shell(self):
        """Git Bash takes one backslash away from `\\\\server`, also between quotes."""
        env = self.context_env("status")
        shells = {
            "cmd": lambda line: f'cmd.exe /d /s /c "{line}"',
            "powershell": lambda line: ["powershell", "-NoProfile", "-Command", f"& {line}"],
            "pwsh": lambda line: ["pwsh", "-NoProfile", "-Command", f"& {line}"],
        }
        bash = Path(os.environ.get("ProgramFiles", "C:/Program Files"), "Git", "bin", "bash.exe")
        script = self.write(self.root / "show.py", b"import sys\nprint(ascii(sys.argv[1:]))\n")
        for name in (r"\\srv\share\state", r"\\srv\share\it is (1) & more"):
            hint = state_dir_option(replace(env, state_dir=Path(name)))
            self.assertNotIn(PLACEHOLDER, hint)
            _flag, text = split(hint)
            self.assertEqual(self.context_env("--state-dir", text, "status").state_dir, Path(name))
            line = f'"{sys.executable}" "{script}"{hint}'
            commands = {shell: make(line) for shell, make in shells.items() if shutil.which(shell)}
            if bash.is_file():
                commands["bash"] = [str(bash), "-c", line]
            for shell, command in commands.items():
                with self.subTest(name=name, shell=shell):
                    done = subprocess.run(
                        command, capture_output=True, text=True, timeout=60, check=False
                    )
                    self.assertEqual(done.stdout.strip(), ascii(["--state-dir", text]), done.stderr)

    def test_the_home_folder_is_not_shown(self):
        env = self.context_env("--state-dir", str(self.home / "my state"), "status")
        command = undo_command(env)
        self.assertNotIn(str(self.home), command)
        self.assertIn("~", command)

    def test_a_path_that_cannot_be_copied_is_a_marked_placeholder(self):
        names = ["sk-" + "a1b2c3d4" * 6, "tab\there", "bidi\u202ename"]
        names += ["100%PATH%", "$env:x", "back`tick", "bang!"] if WINDOWS else ["it's"]
        for name in names:
            with self.subTest(name=name):
                env = replace(self.context_env("status"), state_dir=self.root / name)
                self.assertEqual(state_dir_option(env), f" --state-dir {PLACEHOLDER}")
        beside = Path(f"{env.home}2")  # `~2` would be shown, and that is another folder
        drive = Path(self.root.anchor)  # a backslash before a quote is no end of the text
        for path in (beside, drive) if WINDOWS else (beside,):
            with self.subTest(path=path):
                hint = state_dir_option(replace(env, state_dir=path))
                self.assertEqual(hint, f" --state-dir {PLACEHOLDER}")

    def test_the_shared_config_has_the_same_rules(self):
        self.assertEqual(config_dir_option(self.context_env("status")), "")
        chosen = self.context_env("--config-dir", str(self.home / "my config"), "status")
        option = config_dir_option(chosen)
        self.assertNotIn(str(self.home), option)
        self.assertEqual(self.context_env(*split(option), "status").config_dir, chosen.config_dir)
        odd = replace(chosen, config_dir=self.root / "tab\there")
        self.assertEqual(config_dir_option(odd), ' --config-dir "<your shared config directory>"')

    def test_the_message_about_an_unfinished_operation(self):
        env = self.context_env("--state-dir", str(self.root / "state"), "status")
        hint = OpenOperationError(["A", "B"]).recovery_hint(env)
        for op_id in "AB":
            self.assertIn(f"`{recovery_command(env, op_id)}`", hint)
        self.assertEqual(hint.count("--state-dir"), 2)


class CommandTests(StatusCase):
    """The real commands with a directory that is not the default one."""

    def setUp(self) -> None:
        super().setUp()
        self.chosen = self.root / "chosen"
        self.default = self.env.state_dir
        self.source(servers={"a": {"command": "a"}})

    def call(self, *argv: str, runner=None) -> tuple[int, str]:
        """`main` as a person calls it: the context comes from the arguments."""
        def context(args):
            built = default_context(args)
            built.run_cli, built.is_interactive = runner or self.cli, False
            return built

        out = io.StringIO()
        with (
            mock.patch("one_setup_all_agents.context.build_env", lambda: self.env),
            mock.patch("one_setup_all_agents.cli.default_context", context),
            redirect_stdout(out),
            redirect_stderr(out),
        ):
            code = main(["--state-dir", str(self.chosen), *argv])
        return code, out.getvalue()

    def test_sync_status_and_undo_use_only_that_directory(self):
        code, text = self.call("sync", "--yes")
        self.assertEqual(code, 0, text)
        self.assertFalse(self.default.exists())
        self.assertTrue(journal.ledger_path(self.chosen).is_file())
        self.assertEqual(self.call("status")[0], 0)
        self.assertEqual(self.run_command("status")[0], 0, "what it wrote is as wanted")
        self.assertIn("No undoable", self.run_command("undo", "--list")[1])
        code, text = self.call("undo")
        self.assertEqual(code, 0, text)
        self.assertEqual(self.call("status")[0], 2)

    def test_it_is_as_private_as_the_default_one(self):
        self.chosen.mkdir(mode=0o755)
        with mock.patch.object(
            journal, "ensure_state_dir", wraps=journal.ensure_state_dir
        ) as protect:
            self.assertEqual(self.call("sync", "--yes")[0], 0)
        self.assertIn(mock.call(self.chosen), protect.call_args_list)
        if POSIX:
            for folder in (self.chosen, self.chosen / "ops"):
                self.assertEqual(folder.stat().st_mode & 0o777, 0o700)
        else:
            from one_setup_all_agents.engine import winacl

            with winacl._open(str(self.chosen), winacl.READ_CONTROL, follow=False) as handle:
                self.assertTrue(winacl._is_private_folder(winacl._read_dacl(handle)))

    def test_every_message_that_names_undo_names_the_directory(self):
        named = undo_command(replace(self.env, state_dir=self.chosen))
        self.assertIn("--state-dir", named)
        texts = []
        code, text = self.call("sync", "--yes", runner=FakeRunner(fail_always=True))
        self.assertEqual(code, 1)
        texts.append(text)
        for argv in (("sync", "--yes"), ("status",), ("status", "--quiet"), ("undo",)):
            texts.append(self.call(*argv)[1])
        for text in texts:
            commands = re.findall(r"`(all-agents[^`]*\bundo\b[^`]*)`", text)
            self.assertTrue(commands, text)
            for command in commands:
                self.assertTrue(command.startswith(named), command)
                self.assertIn("--recover", command)

    def test_a_drift_after_a_manual_recovery_names_it_too(self):
        """`undo --force` alone is a hint of its own: it does not come from `recovery_command`."""
        from one_setup_all_agents.engine import revert

        env = replace(self.env, state_dir=self.chosen)
        op = journal.begin(self.chosen, "sync")
        op.set_status(journal.DONE)
        self.assertEqual(revert._force_command(env, op, None), undo_command(env, "--force"))
        shutil.rmtree(self.chosen)


if __name__ == "__main__":
    unittest.main()
