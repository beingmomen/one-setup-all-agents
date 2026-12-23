"""Junctions without a target, and a restore that never loses the current entry (ADR 0035)."""

import ctypes
import os
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

import _bootstrap  # noqa: F401  (adds src/ to sys.path)
from engine_support import POSIX, WINDOWS, EngineCase, FakeRunner, can_make_dir_link
from one_setup_all_agents.engine import backup, fsops, journal
from one_setup_all_agents.engine.apply import apply_plan
from one_setup_all_agents.engine.errors import BackupError, RevertError
from one_setup_all_agents.engine.undo import undo
from one_setup_all_agents.model import EditFile, ItemRef, Kind, Link, Plan

REF = ItemRef("example", Kind.SKILLS, "demo-skill")
windows_only = unittest.skipUnless(WINDOWS, "junctions are Windows only")


class RestoreCase(EngineCase):
    def setUp(self):
        super().setUp()
        if not can_make_dir_link(self.root):
            self.skipTest("this machine cannot create a directory link")
        (self.root / "probe-target").rmdir()
        self.old = self.folder("source/old", b"old\n")
        self.new = self.folder("source/new", b"new\n")
        self.dest = self.home / "tool" / "skills" / "demo-skill"

    def folder(self, name, content):
        path = self.home / name
        os.makedirs(fsops.os_path(path))
        Path(fsops.os_path(path / "SKILL.md")).write_bytes(content)
        return path

    def link(self, target, dest=None):
        op = Link(dest or self.dest, target, "link demo-skill", claims=(REF,))
        return apply_plan(self.env, Plan([op]), label="test")

    def copy(self, source):
        """A marked copy at the link path, as made when linking is not possible."""
        op = Link(self.dest, source, "copy demo-skill", claims=(REF,), allow_copy_fallback=True)
        with mock.patch.object(fsops, "create_dir_link", side_effect=OSError("no links here")):
            return apply_plan(self.env, Plan([op]), label="test")

    def undo(self, **kw):
        return undo(self.env, run_cli=FakeRunner(), **kw)

    def before(self, op_id):
        return journal.load(self.state, op_id).entries[0]["before"]

    def delete(self, folder):
        fsops.remove_tree(Path(fsops.os_path(folder)))

    def assert_restored(self, op_id, dest=None):
        self.assertTrue(
            backup.states_match(backup.describe(dest or self.dest), self.before(op_id)),
            "the path is not in the state the journal recorded",
        )
        self.assert_no_leftovers()

    def assert_no_leftovers(self):
        found = [
            name
            for _dir, dirs, files in os.walk(fsops.os_path(self.home))
            for name in dirs + files
            if name.startswith(fsops._TMP_PREFIX) or name.endswith(".tmp")
        ]
        self.assertEqual(found, [])

    def payload(self, op_id):
        return backup.payload_path(self.state, op_id, self.before(op_id)["backup"])


class DanglingTargetTests(RestoreCase):
    def check_round_trip(self, old, dest):
        """old -> new, `old` disappears, undo; the link must work once `old` is back."""
        self.link(old, dest)
        op_id = self.link(self.new, dest)
        content = Path(fsops.os_path(old / "SKILL.md")).read_bytes()
        self.delete(old)
        self.undo()
        self.assert_restored(op_id, dest)
        self.assertEqual(fsops.link_kind(dest), fsops.native_link_kind())
        self.assertEqual(os.path.normcase(fsops.read_link(dest)), os.path.normcase(str(old)))
        self.folder(old, content)
        self.assertEqual(Path(fsops.os_path(dest / "SKILL.md")).read_bytes(), content)

    def test_undo_restores_a_link_whose_target_is_gone(self):
        self.check_round_trip(self.old, self.dest)
        self.undo()  # and the operation before it can still be undone
        self.assertFalse(os.path.lexists(self.dest))
        self.assertTrue((self.old / "SKILL.md").exists(), "undo must never touch the target")

    def test_undo_restores_a_removed_link_whose_target_is_gone(self):
        self.link(self.old)
        op = Link(self.dest, None, "withdraw demo-skill", releases=(REF,))
        op_id = apply_plan(self.env, Plan([op]), label="test")
        self.delete(self.old)
        self.undo()
        self.assert_restored(op_id)

    def test_folder_names_with_special_characters(self):
        names = ["with space", "a&b", "p_%OSAA_NAME%", "x^y!z", "r\u00e9sum\u00e9-\u0645\u0644\u0641"]
        with mock.patch.dict(os.environ, {"OSAA_NAME": "EXPANDED"}):
            for name in names:
                with self.subTest(name=ascii(name)):
                    old = self.folder(f"source/{name}", b"special\n")
                    self.check_round_trip(old, self.home / "tool" / f"{name} link" / name)

    def test_paths_longer_than_260_characters(self):
        deep = "/".join(["d" * 60] * 5)
        old = self.folder(f"source/{deep}/old", b"deep\n")
        dest = self.home / "tool" / deep / "demo-skill"
        self.assertGreater(min(len(str(old)), len(str(dest))), 300)
        root = fsops._extended(self.home) if WINDOWS else self.home
        self.addCleanup(fsops.remove_tree, Path(root))
        self.check_round_trip(old, dest)
        self.undo()
        self.assertEqual(fsops.link_kind(dest), "absent")
        self.assertFalse((self.home / "tool").exists(), "the folders apply made are removed again")

    def test_a_link_whose_parent_folder_is_itself_a_link(self):
        real = self.home / "real-skills"
        real.mkdir()
        fsops.create_dir_link(self.home / "skills", real)
        self.check_round_trip(self.old, self.home / "skills" / "demo-skill")
        self.assertEqual(fsops.link_kind(real / "demo-skill"), fsops.native_link_kind())
        self.assertEqual(fsops.link_kind(self.home / "skills"), fsops.native_link_kind())

    def test_a_directory_symlink_keeps_its_kind_without_a_target(self):
        link = self.home / "by-hand"
        try:
            fsops.create_symlink(link, str(self.old), directory=True)
        except OSError:
            self.skipTest("symlinks need privileges on Windows")
        op_id = self.link(self.new, self.dest)  # any operation: it only lends its state folder
        state = backup.describe(link)
        self.assertEqual((state["state"], state["kind"]), ("dir_link", "symlink"))
        fsops.remove_link(link)
        self.delete(self.old)
        backup.restore(self.state, op_id, link, state)
        self.assertTrue(backup.states_match(backup.describe(link), state))
        self.folder(self.old, b"back\n")
        self.assertEqual((link / "SKILL.md").read_bytes(), b"back\n")


class NewLinkTests(RestoreCase):
    def test_a_new_link_is_never_made_to_a_missing_folder(self):
        with self.assertRaises(FileNotFoundError):
            fsops.create_dir_link(self.home / "link", self.home / "no-such-folder")
        self.assertFalse(os.path.lexists(self.home / "link"))


@windows_only
class JunctionTests(RestoreCase):
    def reparse_data(self, link):
        """The raw reparse buffer of a link, read with FSCTL_GET_REPARSE_POINT."""
        from one_setup_all_agents.engine import junction

        kernel32 = junction._kernel32()
        handle = kernel32.CreateFileW(str(link), 0, 7, None, 3, 0x02200000, None)
        try:
            data, size = ctypes.create_string_buffer(16384), ctypes.c_ulong()
            self.assertTrue(
                kernel32.DeviceIoControl(
                    handle, 0x000900A8, None, 0, data, len(data), ctypes.byref(size), None
                )
            )
            return data.raw[: size.value]
        finally:
            kernel32.CloseHandle(handle)

    def test_the_junction_is_byte_for_byte_what_python_makes(self):
        import _winapi

        if not hasattr(_winapi, "CreateJunction"):
            self.skipTest("this Python has no _winapi.CreateJunction")
        ours, theirs = self.home / "ours", self.home / "theirs"
        fsops.create_junction(ours, self.old)
        _winapi.CreateJunction(str(self.old), str(theirs))
        self.assertEqual(self.reparse_data(ours), self.reparse_data(theirs))
        self.assertEqual(os.readlink(ours), os.readlink(theirs))

    def test_something_already_at_the_link_path_is_an_error_and_is_kept(self):
        link = self.home / "link"
        fsops.create_junction(link, self.old)
        with self.assertRaises(FileExistsError):
            fsops.create_junction(link, self.new)
        self.assertTrue(fsops.same_target(fsops.read_link(link), self.old))

    def test_a_target_a_junction_cannot_have_is_refused_and_leaves_nothing(self):
        for target in ("relative", "\\rooted", "\\\\server\\share\\dir", "C:\\" + "x" * 9000):
            with self.subTest(target=target[:20]), self.assertRaises(OSError):
                fsops.create_junction(self.home / "link", target)
            self.assertFalse(os.path.lexists(self.home / "link"))


class FailedRestoreTests(RestoreCase):
    def assert_undo_fails_and_changes_nothing(self, **kw):
        listing = self.listing()
        with self.assertRaises(RevertError) as ctx:
            self.undo(**kw)
        self.assertEqual(self.listing(), listing)
        self.assert_no_leftovers()
        return str(ctx.exception)

    @windows_only
    def test_the_reparse_point_cannot_be_set(self):
        from one_setup_all_agents.engine import junction

        self.link(self.old)
        op_id = self.link(self.new)
        # a control code Windows does not know: the folder is made, then the real call fails
        with mock.patch.object(junction, "_FSCTL_SET_REPARSE_POINT", 0x0009FFFC):
            message = self.assert_undo_fails_and_changes_nothing()
        self.assertIn("WinError", message)
        self.assertTrue(fsops.same_target(fsops.read_link(self.dest), self.new))
        self.undo()
        self.assert_restored(op_id)

    def test_a_failure_leaves_no_new_parent_folder(self):
        self.link(self.old)
        op = Link(self.dest, None, "withdraw demo-skill", releases=(REF,))
        op_id = apply_plan(self.env, Plan([op]), label="test")
        self.dest.parent.rmdir()
        self.dest.parent.parent.rmdir()
        maker = "create_junction" if WINDOWS else "create_symlink"
        with mock.patch.object(fsops, maker, side_effect=OSError("no")):
            self.assert_undo_fails_and_changes_nothing()
        self.undo()
        self.assert_restored(op_id)

    def test_every_rename_that_fails_puts_the_current_entry_back(self):
        self.link(self.old)
        op_id = self.copy(self.new)  # a folder now, a link before: two renames on every OS
        real = fsops.rename_entry
        for failing in (1, 2):
            calls = []

            def rename(src, dest, *, replace=False, failing=failing, calls=calls):
                calls.append(dest)
                if len(calls) == failing:
                    raise PermissionError("in use")
                real(src, dest, replace=replace)

            with self.subTest(failing=failing), mock.patch.object(fsops, "rename_entry", rename):
                self.assertIn("in use", self.assert_undo_fails_and_changes_nothing())
        self.undo()
        self.assert_restored(op_id)

    def test_an_entry_that_cannot_be_put_back_is_named_and_the_next_undo_finds_it(self):
        self.link(self.old)
        op_id = self.copy(self.new)
        real, calls = fsops.rename_entry, []

        def rename(src, dest, *, replace=False):
            calls.append(dest)
            if len(calls) > 1:
                raise PermissionError("in use")
            real(src, dest, replace=replace)

        with (
            mock.patch.object(fsops, "rename_entry", rename),
            self.assertRaises(RevertError) as ctx,
        ):
            self.undo()
        aside = fsops.swap_siblings(self.dest, op_id)[1]
        self.assertIn(f"kept at {aside}", str(ctx.exception))
        self.assertEqual((aside / "SKILL.md").read_bytes(), b"new\n")
        self.undo()
        self.assert_restored(op_id)

    def test_an_old_entry_that_cannot_be_deleted_is_finished_by_the_next_undo(self):
        self.link(self.old)
        op_id = self.copy(self.new)
        with (
            mock.patch.object(fsops, "remove_tree", side_effect=PermissionError("in use")),
            self.assertRaises(RevertError) as ctx,
        ):
            self.undo()
        self.assertIn("run undo again", str(ctx.exception))
        self.assertTrue(fsops.same_target(fsops.read_link(self.dest), self.old))
        self.undo()
        self.assert_restored(op_id)

    def test_a_damaged_or_missing_file_backup_keeps_the_link_that_is_there(self):
        path = self.write(self.home / "notes.md", b"original\n")
        edit = EditFile(path, lambda old: b"edited\n", backup._sha256(b"original\n"), "edit")
        op_id = apply_plan(self.env, Plan([edit]), label="test")
        payload = self.payload(op_id)
        path.unlink()
        fsops.create_dir_link(path, self.old)

        payload.write_bytes(b"tampered")
        message = self.assert_undo_fails_and_changes_nothing(force=True)
        self.assertIn("the backup of notes.md is damaged", message)
        payload.unlink()
        message = self.assert_undo_fails_and_changes_nothing(force=True)
        self.assertIn("the backup of notes.md is missing", message)
        self.assertTrue(fsops.same_target(fsops.read_link(path), self.old))

        payload.write_bytes(b"original\n")
        self.undo(force=True)
        self.assertEqual(path.read_bytes(), b"original\n")
        self.assert_no_leftovers()

    def test_a_damaged_or_missing_folder_backup_keeps_the_link_that_is_there(self):
        self.copy(self.old)
        op_id = self.link(self.new)
        payload = self.payload(op_id)
        (payload / "SKILL.md").write_bytes(b"tampered")
        self.assertIn("is damaged", self.assert_undo_fails_and_changes_nothing())
        hidden = payload.with_name("hidden")
        payload.rename(hidden)
        self.assertIn("is missing", self.assert_undo_fails_and_changes_nothing())
        self.assertTrue(fsops.same_target(fsops.read_link(self.dest), self.new))
        hidden.rename(payload)
        (payload / "SKILL.md").write_bytes(b"old\n")
        self.undo()
        self.assert_restored(op_id)
        self.assertEqual((self.dest / "SKILL.md").read_bytes(), b"old\n")


KILLED = 77
KILLED_UNDO = f"""
import os, sys
from pathlib import Path
sys.path[:0] = sys.argv[1:3]
from engine_support import FakeRunner, make_env
from one_setup_all_agents.engine import fsops
from one_setup_all_agents.engine.undo import undo

root, step = Path(sys.argv[3]), int(sys.argv[4])
real, calls = fsops.rename_entry, []

def rename(src, dest, *, replace=False):
    calls.append(dest)
    if len(calls) == step:
        os._exit({KILLED})
    real(src, dest, replace=replace)

def remove_tree(path):
    os.unlink(Path(path) / fsops.MARKER_NAME)  # half way through deleting the folder
    os._exit({KILLED})

fsops.rename_entry = rename
if step == 0:
    fsops.remove_tree = remove_tree
undo(make_env(root), run_cli=FakeRunner())
"""


class KilledRestoreTests(RestoreCase):
    """A real process is killed at each step of the swap; the next `undo` finishes the job."""

    def kill_undo(self, step):
        tests = Path(__file__).resolve().parent
        done = subprocess.run(
            [sys.executable, "-c", KILLED_UNDO, str(tests.parent / "src"), str(tests)]
            + [str(self.root), str(step)],
            capture_output=True,
            text=True,
            timeout=60,
        )
        self.assertEqual(done.returncode, KILLED, done.stderr)

    def test_a_folder_replaced_by_a_link(self):
        # killed before: 1 the folder moves aside, 2 the link takes its place, 3 the folder is
        # dropped; 0 while the folder is being deleted
        for step in (1, 2, 3, 0):
            with self.subTest(step=step):
                self.link(self.old)
                op_id = self.copy(self.new)
                self.kill_undo(step)
                self.assertEqual(self.undo().op_id, op_id)
                self.assert_restored(op_id)
                self.undo()

    def test_a_folder_that_was_absent_before(self):
        for step in (1, 2, 0):
            with self.subTest(step=step):
                op_id = self.copy(self.new)
                self.kill_undo(step)
                self.assertEqual(self.undo().op_id, op_id)
                self.assertFalse(os.path.lexists(self.dest))
                self.assert_no_leftovers()

    def test_a_link_replaced_by_a_folder(self):
        for step in (1, 2) if POSIX else (1, 2, 3):
            with self.subTest(step=step):
                self.copy(self.old)
                op_id = self.link(self.new)
                self.kill_undo(step)
                self.assertEqual(self.undo().op_id, op_id)
                self.assert_restored(op_id)
                self.undo()

    def test_a_link_replaced_by_a_link(self):
        for step in (1,) if POSIX else (1, 2, 3):
            with self.subTest(step=step):
                self.link(self.old)
                op_id = self.link(self.new)
                self.kill_undo(step)
                self.assertEqual(self.undo().op_id, op_id)
                self.assert_restored(op_id)
                self.undo()

    def test_a_new_entry_made_after_the_kill_is_refused_and_nothing_is_lost(self):
        self.link(self.old)
        op_id = self.copy(self.new)
        self.kill_undo(2)
        self.assertFalse(os.path.lexists(self.dest))
        self.write(self.dest / "mine.txt", b"the user's own\n")
        for force in (False, True):
            with self.subTest(force=force), self.assertRaises(RevertError) as ctx:
                self.undo(force=force)
            aside = fsops.swap_siblings(self.dest, op_id)[1]
            self.assertIn(str(aside), str(ctx.exception))
            self.assertEqual((aside / "SKILL.md").read_bytes(), b"new\n")
            self.assertEqual((self.dest / "mine.txt").read_bytes(), b"the user's own\n")
        self.delete(self.dest)
        self.undo()
        self.assert_restored(op_id)


class FileRestoreTests(RestoreCase):
    def test_a_file_comes_back_over_a_link_with_its_mode(self):
        path = self.write(self.home / "notes.md", b"original\n", 0o640)
        op_id = journal.begin(self.state, "test").id
        state = backup.capture(self.state, op_id, path, 1)
        path.unlink()
        fsops.create_dir_link(path, self.old)
        backup.restore(self.state, op_id, path, state)
        self.assertEqual(path.read_bytes(), b"original\n")
        if POSIX:
            self.assertEqual(self.mode(path), 0o640)
        self.assertTrue((self.old / "SKILL.md").exists(), "the link's target is not touched")
        self.assert_no_leftovers()

    def test_a_link_replaced_by_the_restore_of_an_absent_path_can_fail_safely(self):
        fsops.create_dir_link(self.home / "link", self.old)
        op_id = journal.begin(self.state, "test").id
        with (
            mock.patch.object(fsops, "remove_link", side_effect=PermissionError("in use")),
            self.assertRaises(PermissionError),
        ):
            backup.restore(self.state, op_id, self.home / "link", {"state": "absent"})
        self.assertTrue(fsops.same_target(fsops.read_link(self.home / "link"), self.old))

    def test_an_unknown_state_is_refused_before_anything_changes(self):
        path = self.write(self.home / "a.txt", b"x")
        with self.assertRaises(BackupError):
            backup.restore(self.state, "20261106T101500Z-a1b2", path, {"state": "strange"})
        self.assertEqual(path.read_bytes(), b"x")


if __name__ == "__main__":
    unittest.main()
