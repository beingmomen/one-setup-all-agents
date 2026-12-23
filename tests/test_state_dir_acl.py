"""The state directory is private: a protected ACL on Windows, mode 0700 on POSIX (ADR 0036).

The Windows tests read the ACLs of real files with their own reader (`entries`), not with the
code under test. The temporary parent folder grants read access to the built-in Users group
(S-1-5-32-545), the way a user profile can grant it to a local group. No account or group is
created.
"""

import contextlib
import io
import os
import re
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

import _bootstrap  # noqa: F401  (adds src/ to sys.path)
from engine_support import POSIX, WINDOWS, EngineCase, FakeRunner
from one_setup_all_agents.adapters import all_adapters
from one_setup_all_agents.cli import main
from one_setup_all_agents.config_source import INSTRUCTIONS_NAME
from one_setup_all_agents.context import CommandContext
from one_setup_all_agents.engine import fsops, journal
from one_setup_all_agents.engine.errors import StateDirError
from one_setup_all_agents.engine.lock import engine_lock
from one_setup_all_agents.model import Scope
from one_setup_all_agents.paths import build_env

OP = "20261106T101500Z-a1b2"
SYSTEM, ADMINISTRATORS = "S-1-5-18", "S-1-5-32-544"
USERS, GUESTS = "S-1-5-32-545", "S-1-5-32-546"
FULL = 0x1F01FF

if WINDOWS:
    import ctypes
    from ctypes import wintypes

    from one_setup_all_agents.engine import winacl

    _advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _P = ctypes.c_void_p
    _advapi32.GetNamedSecurityInfoW.argtypes = [
        wintypes.LPCWSTR, ctypes.c_int, wintypes.DWORD, _P, _P, ctypes.POINTER(_P), _P, ctypes.POINTER(_P),
    ]
    _advapi32.GetNamedSecurityInfoW.restype = wintypes.DWORD
    _advapi32.GetSecurityDescriptorControl.argtypes = [
        _P, ctypes.POINTER(wintypes.WORD), ctypes.POINTER(wintypes.DWORD),
    ]
    _advapi32.GetAce.argtypes = [_P, wintypes.DWORD, ctypes.POINTER(_P)]
    _advapi32.ConvertSidToStringSidW.argtypes = [_P, ctypes.POINTER(_P)]
    _kernel32.LocalFree.argtypes = [_P]
    _kernel32.LocalFree.restype = _P

    def dacl(path):
        """`(protected, [(sid, type, flags, mask), ...])` of a file or folder."""
        acl, sd = _P(), _P()
        code = _advapi32.GetNamedSecurityInfoW(
            str(path), 1, 4, None, None, ctypes.byref(acl), None, ctypes.byref(sd)
        )
        if code:
            raise ctypes.WinError(code)
        try:
            control, revision = wintypes.WORD(), wintypes.DWORD()
            _advapi32.GetSecurityDescriptorControl(sd, ctypes.byref(control), ctypes.byref(revision))
            found = []
            for index in range(ctypes.c_ushort.from_address(acl.value + 4).value):
                ace, text = _P(), _P()
                _advapi32.GetAce(acl, index, ctypes.byref(ace))
                kind, flags = ctypes.string_at(ace.value, 2)
                mask = wintypes.DWORD.from_address(ace.value + 4).value
                _advapi32.ConvertSidToStringSidW(ace.value + 8, ctypes.byref(text))
                found.append((ctypes.wstring_at(text.value), kind, flags, mask))
                _kernel32.LocalFree(text)
            return bool(control.value & 0x1000), found
        finally:
            _kernel32.LocalFree(sd)

    def sids(path):
        return {entry[0] for entry in dacl(path)[1]}

    def current_user():
        done = subprocess.run(
            ["whoami", "/user", "/fo", "csv", "/nh"], check=True, capture_output=True
        )
        return re.search(rb"S-1-[\d-]+", done.stdout).group().decode()

    def icacls(path, *args):
        subprocess.run(["icacls", str(path), *args], check=True, capture_output=True)


def old_ensure_private_dir(path, *, own=None):
    """What `ensure_private_dir` did on Windows before ADR 0036."""
    Path(path).mkdir(parents=True, exist_ok=True)


@unittest.skipUnless(WINDOWS, "Windows ACLs")
class WindowsCase(EngineCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.trusted = {current_user(), SYSTEM, ADMINISTRATORS}

    def setUp(self):
        super().setUp()
        icacls(self.root, "/grant", f"*{USERS}:(OI)(CI)RX")

    def old_state(self):
        """A state directory of an older version: everything in it inherits from the parent."""
        files = journal.op_dir(self.state, OP) / "files"
        self.payload = self.write(files / "0001", b"token = old secret")
        self.write(journal.journal_path(self.state, OP), b"{}")
        self.write(journal.ledger_path(self.state), b"{}")
        self.assertIn(USERS, sids(self.payload))  # the premise: others can read the backup
        return self.state

    def tree(self, base):
        return [base, *sorted(base.rglob("*"))]

    def dacls(self, base):
        return {str(p): dacl(p) for p in self.tree(base)}

    def assert_private_folder(self, path):
        protected, found = dacl(path)
        self.assertTrue(protected, f"{path} still inherits")
        self.assertEqual(sorted(found), sorted((sid, 0, 3, FULL) for sid in self.trusted))

    def assert_only_trusted(self, base):
        for path in self.tree(base):
            self.assertEqual(sids(path), self.trusted, path)


class EnsurePrivateDirTests(WindowsCase):
    def test_a_new_directory_has_only_the_three_entries_and_no_inheritance(self):
        self.assertIsNone(fsops.ensure_private_dir(self.state))
        self.assert_private_folder(self.state)

    def test_files_and_folders_created_inside_inherit_the_three_entries(self):
        fsops.ensure_private_dir(self.state)
        self.write(self.state / "sub" / "file", b"x")
        self.assert_only_trusted(self.state)

    def test_an_existing_directory_and_its_old_backups_are_corrected(self):
        state = self.old_state()
        fsops.ensure_private_dir(state)
        self.assert_private_folder(state)
        self.assertEqual(sids(self.payload), self.trusted)
        self.assert_only_trusted(state)
        self.assertEqual(self.payload.read_bytes(), b"token = old secret")

    def test_children_with_an_explicit_foreign_entry_or_their_own_protection_are_corrected(self):
        state = self.old_state()
        icacls(self.payload, "/grant", f"*{GUESTS}:R")
        protected = self.write(self.payload.with_name("0002"), b"x")
        icacls(protected, "/inheritance:d")
        folder = self.payload.with_name("0003")
        self.write(folder / "file", b"x")
        icacls(folder, "/inheritance:d")
        self.assertIn(GUESTS, sids(self.payload))
        self.assertEqual(dacl(protected)[0], True)
        fsops.ensure_private_dir(state)
        self.assert_only_trusted(state)

    def test_a_second_call_writes_nothing(self):
        state = self.old_state()
        fsops.ensure_private_dir(state)
        before = self.dacls(state)
        with mock.patch.object(winacl, "_write_dacl") as write, mock.patch.object(
            winacl, "_close_children"
        ) as walk:
            self.assertIsNone(fsops.ensure_private_dir(state))
        write.assert_not_called()
        walk.assert_not_called()
        self.assertEqual(self.dacls(state), before)

    def test_a_junction_inside_is_not_followed(self):
        state = self.old_state()
        outside = self.root / "outside"
        self.write(outside / "file", b"x")
        link = journal.ops_dir(state) / "link"
        fsops.create_dir_link(link, outside)
        before = self.dacls(outside)
        fsops.ensure_private_dir(state)
        self.assertEqual(self.dacls(outside), before)
        self.assertIn(USERS, sids(outside / "file"))
        self.assertEqual(fsops.link_kind(link), "junction")
        self.assertEqual(sids(self.payload), self.trusted)

    def test_a_backup_with_a_long_path_is_corrected(self):
        # where Windows long paths are off, a plain path of this length looks like a missing file
        state = self.old_state()
        folder = Path("\\\\?\\" + str(self.payload.parent)) / ("d" * 120) / ("e" * 120)
        self.addCleanup(fsops.remove_tree, folder.parent)
        long = self.write(folder / "file", b"x")
        self.assertIn(USERS, sids(long))
        fsops.ensure_private_dir(state)
        self.assertEqual(sids(long), self.trusted)
        self.assertEqual(sids(folder), self.trusted)

    def test_the_directory_named_by_the_variable_keeps_foreign_content_as_it_is(self):
        state = self.old_state()
        mine = self.write(state / "mine" / "notes.txt", b"x")
        before = dacl(mine)
        env = build_env({"ALL_AGENTS_STATE_DIR": str(state)}, home=self.home)
        with engine_lock(env.state_dir):
            pass
        self.assert_private_folder(state)
        self.assertEqual(sids(self.payload), self.trusted)
        self.assertEqual(sids(journal.ledger_path(state)), self.trusted)
        self.assertEqual(dacl(mine), before)

    def test_a_private_copy_of_a_folder_has_only_the_three_entries(self):
        # os.mkdir(path, 0o700) sets an ACL of its own on newer Python versions
        source = self.root / "skill"
        self.write(source / "sub" / "SKILL.md", b"x")
        journal.begin(self.state, "test")
        copy = self.state / "ops" / "copy"
        fsops.copy_tree(source, copy, private=True)
        self.assert_only_trusted(self.state)


class DaclRuleTests(WindowsCase):
    """`_grants_others` on descriptors that are hard to put on a real file."""

    def grants(self, *aces):
        return winacl._grants_others(winacl._parse(winacl._build([winacl.Ace(*a) for a in aces])))

    def test_which_entries_give_access_to_others(self):
        users = winacl._nt_sid(32, 545)
        trusted = (0, 0, FULL, winacl.SYSTEM_SID)
        self.assertFalse(self.grants(trusted))
        self.assertTrue(self.grants(trusted, (0, 0, 1, users)))
        self.assertTrue(self.grants(trusted, (0, 0x0B, 1, users)), "inherit-only")
        self.assertTrue(self.grants(trusted, (9, 0, 1, winacl.SYSTEM_SID)), "conditional")
        self.assertFalse(self.grants(trusted, (1, 0, 1, users)), "deny")

    def test_no_dacl_at_all_gives_access_to_everyone(self):
        self.assertTrue(winacl._grants_others(winacl.Dacl(True, None)))


class FailureTests(WindowsCase):
    def fail_to_write(self):
        return mock.patch.object(winacl, "_write_dacl", side_effect=ctypes.WinError(5))

    def test_a_file_system_without_acls_gives_a_warning_and_is_left_alone(self):
        state = self.old_state()
        before = self.dacls(state)
        with mock.patch.object(winacl, "_supports_acls", return_value=False):
            notice = fsops.ensure_private_dir(state)
        self.assertIn("does not support permissions", notice)
        self.assertEqual(self.dacls(state), before)

    def test_a_failure_while_others_have_access_is_an_error(self):
        state = self.old_state()
        with self.fail_to_write(), self.assertRaises(StateDirError) as ctx:
            fsops.ensure_private_dir(state)
        self.assertIn("Windows error 5", str(ctx.exception))
        self.assertIn("No backup was written", str(ctx.exception))

    def test_a_write_that_has_no_effect_is_an_error(self):
        state = self.old_state()
        with mock.patch.object(winacl, "_write_dacl"), self.assertRaises(StateDirError):
            fsops.ensure_private_dir(state)

    def test_a_failure_while_nobody_else_has_access_is_a_warning(self):
        fsops.ensure_private_dir(self.root / "private")
        state = self.root / "private" / "state"
        state.mkdir()
        self.assertEqual(sids(state), self.trusted)
        with self.fail_to_write():
            notice = fsops.ensure_private_dir(state)
        self.assertIn("Other accounts have no access to it now", notice)

    def test_a_child_that_cannot_be_corrected_stops_every_run_until_it_can(self):
        state = self.old_state()
        other = self.write(self.payload.with_name("0002"), b"x")
        close = winacl._close_child

        def refuse_one(path, *, folder):
            if path == str(self.payload):
                raise ctypes.WinError(5)
            close(path, folder=folder)

        for _ in range(2):
            with mock.patch.object(winacl, "_close_child", refuse_one):
                with self.assertRaises(StateDirError) as ctx:
                    fsops.ensure_private_dir(state)
            self.assertIn(str(self.payload), str(ctx.exception))
        self.assertEqual(sids(other), self.trusted)  # the rest is closed all the same
        self.assertIsNone(fsops.ensure_private_dir(state))
        self.assert_private_folder(state)
        self.assertEqual(sids(self.payload), self.trusted)


class CommandTests(WindowsCase):
    def setUp(self):
        super().setUp()
        self.runner = FakeRunner()
        for adapter in all_adapters():
            paths = adapter.paths(self.env, Scope.GLOBAL)
            if paths.instructions:
                self.write(paths.instructions, b"# Shared instructions\n")
            for path in adapter.snapshot_files(self.env, Scope.GLOBAL):
                if not path.exists():
                    self.write(path, b"{}" if "json" in path.name else b"")

    def run_command(self, *argv, interactive=False):
        out, err = io.StringIO(), io.StringIO()
        ctx = CommandContext(
            env=self.env,
            run_cli=self.runner,
            read_line=lambda prompt: "n",
            is_interactive=interactive,
            out=out,
            err=err,
        )
        code = main(list(argv), context=ctx)
        return code, out.getvalue(), err.getvalue()

    def content(self, base):
        return {str(p): p.read_bytes() for p in base.rglob("*") if p.is_file()}

    def change_source(self, text=b"# Changed instructions\n"):
        (self.env.config_dir / INSTRUCTIONS_NAME).write_bytes(text)

    def init_with_the_old_version(self):
        with mock.patch.object(fsops, "ensure_private_dir", old_ensure_private_dir):
            self.assertEqual(self.run_command("init", "--yes")[0], 0)
            self.change_source()
            self.assertEqual(self.run_command("sync", "--yes")[0], 0)
        payloads = [p for p in self.state.glob("ops/*/files/*") if p.is_file()]
        self.assertTrue(payloads)
        for path in payloads:
            self.assertIn(USERS, sids(path))
        return payloads

    def test_sync_closes_old_backups_and_everything_still_works(self):
        payloads = self.init_with_the_old_version()
        original = self.listing(self.home)
        self.change_source(b"# Changed again\n")
        code, _out, err = self.run_command("sync", "--yes")
        self.assertEqual(code, 0, err)
        self.assert_private_folder(self.state)
        for path in payloads:
            self.assertEqual(sids(path), self.trusted)
        self.assert_only_trusted(self.state)

        self.assertEqual(self.run_command("status")[0], 0)
        self.assertEqual(self.run_command("undo")[0], 0)
        self.assertEqual(self.listing(self.home), original)
        # an operation recorded by the old version is undone from its corrected backup
        self.assertEqual(self.run_command("undo")[0], 0)
        self.assert_only_trusted(self.state)

    def test_undo_alone_closes_old_backups_and_restored_files_do_not_become_private(self):
        payloads = self.init_with_the_old_version()
        self.assertEqual(self.run_command("undo")[0], 0)
        for path in payloads:
            self.assertEqual(sids(path), self.trusted)
        for path in self.home.rglob("*"):
            self.assertIn(USERS, sids(path), path)

    def test_commands_that_only_read_change_no_permissions(self):
        self.init_with_the_old_version()
        self.change_source(b"# Changed again\n")
        before = self.dacls(self.state)
        for argv in (["status"], ["status", "--json"], ["sync", "--dry-run"], ["sync"], ["undo", "--list"]):
            with self.subTest(argv=argv):
                self.run_command(*argv)
                self.assertEqual(self.dacls(self.state), before)
        with self.subTest("declined"):
            _code, _out, err = self.run_command("sync", interactive=True)
            self.assertEqual(self.dacls(self.state), before, err)

    def test_a_sync_with_nothing_to_apply_closes_old_backups_and_writes_nothing_else(self):
        payloads = self.init_with_the_old_version()
        content = self.content(self.state)
        for argv in (["sync", "--dry-run"], ["sync", "--dry-run", "--yes"], ["sync"]):
            _code, out, _err = self.run_command(*argv)
            self.assertIn("all tools are in sync", out)
            for path in payloads:
                self.assertIn(USERS, sids(path), argv)

        code, out, err = self.run_command("sync", "--yes")
        self.assertEqual((code, err), (0, ""))
        self.assertIn("all tools are in sync", out)
        self.assert_private_folder(self.state)
        self.assert_only_trusted(self.state)
        self.assertEqual(self.content(self.state), content)

        with mock.patch.object(winacl, "_write_dacl") as write:
            self.assertEqual(self.run_command("sync", "--yes")[0], 0)
        write.assert_not_called()

    def test_every_run_with_nothing_to_do_closes_old_backups(self):
        self.init_with_the_old_version()
        no_tools = mock.patch("one_setup_all_agents.commands.init.detect_all", return_value=[])
        no_tools_sync = mock.patch("one_setup_all_agents.commands.sync.detect_all", return_value=[])
        no_journal = mock.patch(
            "one_setup_all_agents.commands.undo._has_journal", return_value=False
        )
        cases = (
            ("sync in a terminal", ["sync"], True, contextlib.nullcontext()),
            ("sync without tools", ["sync", "--yes"], False, no_tools_sync),
            ("init without tools", ["init", "--yes"], False, no_tools),
            ("undo without operations", ["undo"], False, no_journal),
        )
        for name, argv, interactive, situation in cases:
            icacls(self.state, "/grant", f"*{USERS}:(OI)(CI)RX")
            with self.subTest(name), situation:
                code, _out, err = self.run_command(*argv, interactive=interactive)
                self.assertEqual(code, 0, err)
                self.assert_private_folder(self.state)
                self.assert_only_trusted(self.state)

    def test_a_run_with_nothing_to_do_follows_the_same_failure_policy(self):
        self.init_with_the_old_version()
        with mock.patch.object(winacl, "_supports_acls", return_value=False):
            code, _out, err = self.run_command("sync", "--yes")
        self.assertEqual(code, 0)
        self.assertEqual(err.count("does not support permissions"), 1, err)
        with mock.patch.object(winacl, "_write_dacl", side_effect=ctypes.WinError(5)):
            code, out, err = self.run_command("sync", "--yes")
        self.assertEqual(code, 1)
        self.assertEqual(err.count("cannot make the state folder private"), 1, err)
        self.assertNotIn("all tools are in sync", out)

    def test_a_run_with_nothing_to_do_creates_no_state_directory(self):
        self.init_with_the_old_version()
        fsops.remove_tree(self.state)
        _code, out, _err = self.run_command("sync", "--yes")
        self.assertIn("Plan: 0 change(s)", out)
        self.assertIn("Nothing to undo", self.run_command("undo")[1])
        self.assertFalse(self.state.exists())

    def test_each_command_warns_once_on_a_file_system_without_acls(self):
        with mock.patch.object(winacl, "_supports_acls", return_value=False):
            for argv in (["init", "--yes"], ["sync", "--yes"], ["undo"]):
                with self.subTest(argv=argv):
                    code, _out, err = self.run_command(*argv)
                    self.assertEqual(code, 0, err)
                    self.assertEqual(err.count("does not support permissions"), 1, err)
                self.change_source()

    def test_sync_and_undo_stop_before_a_backup_when_the_folder_stays_open(self):
        self.init_with_the_old_version()
        self.change_source(b"# Changed again\n")
        home, state = self.listing(self.home), self.tree(self.state)
        for argv in (["sync", "--yes"], ["undo"]):
            with self.subTest(argv=argv), mock.patch.object(
                winacl, "_write_dacl", side_effect=ctypes.WinError(5)
            ):
                code, _out, err = self.run_command(*argv)
                self.assertEqual(code, 1)
                self.assertEqual(err.count("cannot make the state folder private"), 1, err)
            self.assertEqual(self.listing(self.home), home)
            self.assertEqual(self.tree(self.state), state)

    def test_init_stops_before_a_backup_when_the_folder_stays_open(self):
        with mock.patch.object(winacl, "_write_dacl", side_effect=ctypes.WinError(5)):
            code, _out, err = self.run_command("init", "--yes")
        self.assertEqual(code, 1)
        self.assertEqual(err.count("cannot make the state folder private"), 1, err)
        self.assertEqual(list(self.state.iterdir()), [])
        self.assertEqual(list(self.env.config_dir.iterdir()), [])


@unittest.skipUnless(POSIX, "POSIX modes")
class PosixTests(EngineCase):
    def test_the_directory_is_0700_and_its_content_is_left_alone(self):
        old = self.write(self.state / "ops" / "file", b"x", 0o644)
        os.chmod(self.state, 0o755)
        self.assertIsNone(fsops.ensure_private_dir(self.state))
        self.assertEqual(self.mode(self.state), 0o700)
        self.assertEqual(self.mode(old), 0o644)

    def test_a_private_copy_is_0700_and_0600(self):
        self.write(self.root / "skill" / "SKILL.md", b"x", 0o644)
        fsops.copy_tree(self.root / "skill", self.root / "copy", private=True)
        self.assertEqual(self.mode(self.root / "copy"), 0o700)
        self.assertEqual(self.mode(self.root / "copy" / "SKILL.md"), 0o600)

    def test_the_windows_module_is_never_imported(self):
        with engine_lock(self.state):
            pass
        self.assertNotIn("one_setup_all_agents.engine.winacl", sys.modules)


if __name__ == "__main__":
    unittest.main()
