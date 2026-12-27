"""ADR 0006: atomic writes keep permissions, write through symlinks, refuse stale writes and leave no temp files."""

import hashlib
import os
import stat
import sys
import unittest
from unittest import mock

import _bootstrap  # noqa: F401  (adds src/ to sys.path)
from one_setup_all_agents.engine import atomic
from support import WorkDirCase

POSIX = not sys.platform.startswith("win")


def sha(data):
    return hashlib.sha256(data).hexdigest()


def can_symlink(tmp):
    probe = tmp / "probe-link"
    try:
        os.symlink(tmp, probe)
    except (OSError, NotImplementedError):
        return False
    probe.unlink()
    return True


class AtomicWriteTests(WorkDirCase):
    def setUp(self):
        self.dir = self.make_home()

    def leftovers(self):
        return [p.name for p in self.dir.iterdir() if p.name.endswith(".tmp")]

    def test_creates_and_replaces_content(self):
        f = self.dir / "a" / "b.txt"
        atomic.atomic_write(f, b"one")
        self.assertEqual(f.read_bytes(), b"one")
        atomic.atomic_write(f, b"two")
        self.assertEqual(f.read_bytes(), b"two")
        self.assertEqual(self.leftovers(), [])

    @unittest.skipUnless(POSIX, "permission bits are a POSIX concept")
    def test_existing_permissions_are_preserved(self):
        f = self.dir / "private.json"
        f.write_bytes(b"old")
        os.chmod(f, 0o600)
        atomic.atomic_write(f, b"new")
        self.assertEqual(stat.S_IMODE(f.stat().st_mode), 0o600)
        g = self.dir / "script.sh"
        g.write_bytes(b"old")
        os.chmod(g, 0o755)
        atomic.atomic_write(g, b"new")
        self.assertEqual(stat.S_IMODE(g.stat().st_mode), 0o755)

    @unittest.skipUnless(POSIX, "permission bits are a POSIX concept")
    def test_new_file_uses_the_umask_default_and_sensitive_is_0600(self):
        old = os.umask(0o022)
        try:
            plain = self.dir / "plain.txt"
            atomic.atomic_write(plain, b"x")
            secret = self.dir / "secret.json"
            atomic.atomic_write(secret, b"x", sensitive=True)
        finally:
            os.umask(old)
        self.assertEqual(stat.S_IMODE(plain.stat().st_mode), 0o644)
        self.assertEqual(stat.S_IMODE(secret.stat().st_mode), 0o600)

    @unittest.skipUnless(POSIX, "permission bits are a POSIX concept")
    def test_mode_is_honored_for_new_file(self):
        f = self.dir / "script.sh"
        atomic.atomic_write(f, b"#!/bin/sh\n", mode=0o755)
        self.assertEqual(stat.S_IMODE(f.stat().st_mode), 0o755)

    def test_mode_parameter_is_accepted_on_all_platforms(self):
        f = self.dir / "any_script.txt"
        atomic.atomic_write(f, b"hello", mode=0o755)
        self.assertEqual(f.read_bytes(), b"hello")

    def test_a_symlink_is_written_through_and_stays_a_symlink(self):
        if not can_symlink(self.dir):
            self.skipTest("symlinks are not available here")
        real_dir = self.dir / "dotfiles"
        real_dir.mkdir()
        real = real_dir / "config.json"
        real.write_bytes(b"old")
        link = self.dir / "config.json"
        os.symlink(real, link)
        atomic.atomic_write(link, b"first")
        atomic.atomic_write(link, b"new", expect_sha256=sha(b"first"))
        self.assertTrue(link.is_symlink(), "the link was replaced by a regular file")
        self.assertEqual(real.read_bytes(), b"new")
        self.assertEqual(os.path.realpath(link), os.path.realpath(real))
        self.assertEqual(self.leftovers(), [])
        self.assertEqual([p.name for p in real_dir.iterdir()], ["config.json"])

    def test_a_dangling_symlink_is_an_error(self):
        if not can_symlink(self.dir):
            self.skipTest("symlinks are not available here")
        link = self.dir / "dangling.json"
        os.symlink(self.dir / "missing-target.json", link)
        with self.assertRaises(atomic.AtomicWriteError):
            atomic.atomic_write(link, b"x")
        self.assertFalse((self.dir / "missing-target.json").exists())

    def test_pinned_write_refuses_a_directory_before_making_a_temp_file(self):
        with mock.patch.object(atomic.os, "open") as create, self.assertRaises(atomic.ChangedError):
            atomic.atomic_write(self.dir.resolve(), b"new", pinned=True)
        create.assert_not_called()

    def test_pinned_write_refuses_a_redirected_parent(self):
        if not can_symlink(self.dir):
            self.skipTest("symlinks are not available here")
        alias = self.dir.resolve() / "parent"
        other = self.dir / "other"
        other.mkdir()
        os.symlink(other, alias, target_is_directory=True)
        with self.assertRaises(atomic.ChangedError):
            atomic.atomic_write(alias / "settings", b"new", pinned=True, expect_sha256=None)
        self.assertEqual(list(other.iterdir()), [])

    def test_pinned_write_rechecks_a_new_link_before_replacement_and_on_retry(self):
        if not can_symlink(self.dir):
            self.skipTest("symlinks are not available here")
        target = self.dir.resolve() / "settings"
        other = self.dir / "other"
        other.write_bytes(b"old")

        def retarget(*_args):
            target.unlink()
            os.symlink(other, target)

        def retarget_during_final_digest(data):
            if self.leftovers():
                retarget()
            return sha(data)

        for phase in ("fsync", "digest", "retry"):
            with self.subTest(phase=phase):
                target.write_bytes(b"old")
                digest = retarget_during_final_digest if phase == "digest" else sha
                sync = retarget if phase == "fsync" else None
                with (
                    mock.patch.object(atomic.sys, "platform", "win32"),
                    mock.patch.object(atomic.os, "fsync", side_effect=sync),
                    mock.patch.object(atomic, "_sha256", side_effect=digest),
                    mock.patch.object(atomic.os, "replace", side_effect=PermissionError) as replace,
                    mock.patch.object(atomic.time, "sleep", side_effect=retarget),
                    self.assertRaises(atomic.ChangedError),
                ):
                    atomic.atomic_write(target, b"new", pinned=True, expect_sha256=sha(b"old"))
                self.assertEqual(replace.call_count, 1 if phase == "retry" else 0)
                self.assertTrue(target.is_symlink())
                self.assertTrue(target.samefile(other))
                self.assertEqual(other.read_bytes(), b"old")
                self.assertEqual(self.leftovers(), [])
                target.unlink()

    def test_pinned_write_rechecks_the_digest_after_writing_the_temp_file(self):
        target = self.dir.resolve() / "settings"
        target.write_bytes(b"old")
        with (
            mock.patch.object(atomic.os, "fsync", side_effect=lambda fd: target.write_bytes(b"other")),
            self.assertRaises(atomic.ChangedError),
        ):
            atomic.atomic_write(target, b"new", pinned=True, expect_sha256=sha(b"old"))
        self.assertEqual(target.read_bytes(), b"other")
        self.assertEqual(self.leftovers(), [])

    def test_expect_sha256_refuses_a_file_that_changed(self):
        f = self.dir / "c.txt"
        f.write_bytes(b"planned")
        f.write_bytes(b"someone else wrote this")
        with self.assertRaises(atomic.AtomicWriteError):
            atomic.atomic_write(f, b"new", expect_sha256=sha(b"planned"))
        self.assertEqual(f.read_bytes(), b"someone else wrote this")
        atomic.atomic_write(f, b"new", expect_sha256=sha(b"someone else wrote this"))
        self.assertEqual(f.read_bytes(), b"new")

    def test_expect_none_means_the_file_must_not_exist(self):
        f = self.dir / "d.txt"
        atomic.atomic_write(f, b"first", expect_sha256=None)
        with self.assertRaises(atomic.AtomicWriteError):
            atomic.atomic_write(f, b"second", expect_sha256=None)
        self.assertEqual(f.read_bytes(), b"first")

    def test_a_failed_replace_leaves_the_target_and_no_temp_file(self):
        f = self.dir / "e.txt"
        f.write_bytes(b"keep me")
        with mock.patch.object(atomic.os, "replace", side_effect=OSError("boom")):
            with self.assertRaises(OSError):
                atomic.atomic_write(f, b"lost")
        self.assertEqual(f.read_bytes(), b"keep me")
        self.assertEqual(self.leftovers(), [])

    def test_windows_style_retry_on_a_busy_file(self):
        f = self.dir / "f.txt"
        real_replace = os.replace
        calls = []

        def flaky(src, dst):
            calls.append(1)
            if len(calls) < 3:
                raise PermissionError("busy")
            return real_replace(src, dst)

        with (
            mock.patch.object(atomic.sys, "platform", "win32"),
            mock.patch.object(atomic.os, "replace", side_effect=flaky),
            mock.patch.object(atomic.time, "sleep"),
        ):
            atomic.atomic_write(f, b"done")
        self.assertEqual(len(calls), 3)
        self.assertEqual(f.read_bytes(), b"done")

    def test_giving_up_after_the_retries_is_an_error_not_a_partial_write(self):
        f = self.dir / "g.txt"
        f.write_bytes(b"old")
        with (
            mock.patch.object(atomic.sys, "platform", "win32"),
            mock.patch.object(atomic.os, "replace", side_effect=PermissionError("busy")),
            mock.patch.object(atomic.time, "sleep"),
        ):
            with self.assertRaises(PermissionError):
                atomic.atomic_write(f, b"new")
        self.assertEqual(f.read_bytes(), b"old")
        self.assertEqual(self.leftovers(), [])


if __name__ == "__main__":
    unittest.main()
