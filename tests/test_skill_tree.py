"""The read of a skill folder that goes into the shared config (`drift/skill_tree.py`)."""

from __future__ import annotations

import os
import random
import shutil
import string
import tempfile
import tracemalloc
import unittest
from pathlib import Path
from unittest import mock

import _bootstrap  # noqa: F401  (adds src/ to sys.path)
from one_setup_all_agents.drift import resolve, skill_tree
from one_setup_all_agents.drift.resolve import Changed, Refused
from one_setup_all_agents.drift.skill_tree import destination_problem, import_ops, stage
from one_setup_all_agents.engine import fsops

MIB = 1024 * 1024
#: A made-up token that looks random, built here so that no file holds one.
SECRET = "ghp_" + "".join(random.Random(5).choices(string.ascii_letters + string.digits, k=36))


class TreeCase(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp(prefix="osaa-tree-")).resolve()
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        self.skill = self.root / "demo"
        self.put("SKILL.md", b"---\nname: demo\n---\n")

    def put(self, rel: str, data: bytes = b"x") -> Path:
        path = self.skill.joinpath(*rel.split("/"))
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return path

    def stage(self, *, scan: bool = False) -> skill_tree.Staged:
        return stage(self.skill, "demo-path", scan=scan)

    def names(self) -> list[str]:
        return [rel for rel, _data, _executable in self.stage().files]

    def refused(self, *, scan: bool = False) -> str:
        with self.assertRaises(Refused) as caught:
            self.stage(scan=scan)
        return str(caught.exception)


class NameTests(TreeCase):
    def assert_kind(self, secret: str, harmless: str, what: str) -> None:
        self.assertEqual(skill_tree.secret_kind(secret), what)
        self.assertEqual(skill_tree.secret_kind(secret.upper()), what)
        self.assertIsNone(skill_tree.secret_kind(harmless))

    def test_env_files(self):
        self.assert_kind(".env", ".env.example", "environment values")
        for name in (".env.sample", ".env.local.template", ".env.dist", "server.env", ".envrc"):
            self.assertIsNone(skill_tree.secret_kind(name), name)
        self.assertEqual(skill_tree.secret_kind(".env.local"), "environment values")

    def test_git_and_login_files(self):
        self.assert_kind(".git", ".gitignore", "a git folder or git login")
        self.assert_kind(".git-credentials", ".github", "a git folder or git login")
        logins = (".netrc", "_netrc", ".npmrc", ".pypirc", ".pgpass", ".dockercfg", ".htpasswd")
        for name in logins:
            self.assert_kind(name, f"{name.lstrip('._')}.md", "a login file")

    def test_private_keys(self):
        for name in ("id_rsa", "id_dsa", "id_ecdsa", "id_ed25519", "id_rsa.bak"):
            self.assert_kind(name, f"{name.partition('.')[0]}.pub", "a private key")
        self.assertIsNone(skill_tree.secret_kind("id_rsa_notes.md"))

    def test_credentials(self):
        for suffix in ("", ".json", ".yaml", ".yml", ".toml", ".ini", ".xml"):
            self.assert_kind(f"credentials{suffix}", "credentials.md", "credentials")
            self.assert_kind(f".credentials{suffix}", "my-credentials.json", "credentials")

    def test_secrets(self):
        for suffix in ("", ".json", ".yaml", ".yml", ".toml", ".ini", ".env"):
            self.assert_kind(f"secrets{suffix}", "secrets.md", "secrets")
            self.assert_kind(f".secrets{suffix}", "secrets.xml", "secrets")

    def test_key_stores(self):
        for suffix in (".pem", ".key", ".p12", ".pfx", ".jks", ".keystore", ".kdbx", ".ppk"):
            self.assert_kind(f"server{suffix}", "notes.keyboard", "a key store")

    def test_a_secret_file_anywhere_refuses_the_skill(self):
        self.put("sub/.ENV")
        self.assertIn("sub/.ENV is a kind of file that often holds secrets", self.refused())

    def test_a_git_folder_refuses_the_skill(self):
        self.put(".git/config")
        self.assertIn(".git is a kind of file", self.refused())

    def test_an_example_file_is_copied(self):
        self.put(".env.example")
        self.assertIn(".env.example", self.names())

    def test_a_name_like_a_token(self):
        self.put(f"sub/{SECRET}")
        reason = self.refused()
        self.assertIn("has a name that cannot be copied safely", reason)
        self.assertNotIn(SECRET, reason)

    @unittest.skipIf(os.name == "nt", "Windows cannot create such names")
    def test_names_that_posix_allows(self):
        for name in ("a\\b", "line\nbreak", "tab\there"):
            with self.subTest(name=name):
                path = self.put(name)
                self.assertIn("cannot be copied safely", self.refused())
                path.unlink()

    def test_bad_name_rules(self):
        for name in (".", "..", "...", "a\\b", "a\x00", "a\x1b", "a\udcff"):
            self.assertTrue(skill_tree._is_bad(name), repr(name))
        for name in ("a b", "é.md", " x", ".x", "-x"):
            self.assertFalse(skill_tree._is_bad(name), name)

    def test_names_that_windows_cannot_hold(self):
        devices = ("CON", "prn", "Aux.md", "nul.tar.gz", "COM1", "com9.txt", "LPT1", "lpt9 .md")
        characters = ("a<b", "a>b", "a:b", 'a"b', "a|b", "a?", "*.md")
        for name in (*devices, *characters, "name.", "name "):
            self.assertTrue(skill_tree._is_bad(name), name)
        for name in ("console", "com10", "com0", "lpt", "con-fig", "a.con", "nullable.md"):
            self.assertFalse(skill_tree._is_bad(name), name)

    def test_two_names_that_differ_in_case(self):
        # the real name sorts first, so the made-up one is folded before anything reads it
        self.put("Notes")
        real = os.scandir

        class Entry:
            def __init__(self, name):
                self.name = name

        class Listing(list):
            def __enter__(self):
                return self

            def __exit__(self, *_exc):
                return False

        def scandir(path):
            with real(path) as found:
                names = [entry.name for entry in found]
            return Listing(Entry(name) for name in [*names, "notes"])

        with mock.patch.object(skill_tree.os, "scandir", scandir):
            self.assertIn("differ only in upper or lower case", self.refused())

    def test_two_names_that_differ_in_how_an_accent_is_written(self):
        self.put("\u00e9")
        self.put("e\u0301")
        if len(os.listdir(self.skill)) != 3:
            self.skipTest("this file system takes them for one name")
        self.assertIn("would be one file", self.refused())

    def test_the_marker_at_the_top_of_a_copy_is_no_part_of_it(self):
        marker = fsops.marker_bytes(self.skill, "0" * 64)
        self.put(fsops.MARKER_NAME, marker)
        self.assertEqual(self.names(), ["SKILL.md"])
        # deeper down the same bytes are a file of the skill
        self.put(f"sub/{fsops.MARKER_NAME}", marker)
        self.assertEqual(self.names(), ["SKILL.md", f"sub/{fsops.MARKER_NAME}"])

    def test_a_file_that_is_only_named_like_the_marker_is_copied(self):
        self.put(fsops.MARKER_NAME, b"{}")  # no marker of all-agents
        self.assertEqual(self.names(), [fsops.MARKER_NAME, "SKILL.md"])
        (self.skill / fsops.MARKER_NAME).unlink()
        other = fsops.MARKER_NAME.upper()  # all-agents does not write this name
        self.put(other, fsops.marker_bytes(self.skill, "0" * 64))
        self.assertEqual(self.names(), [other, "SKILL.md"])

    def test_a_file_named_like_the_marker_is_held_to_the_limits(self):
        # it would read as a marker, but none that all-agents writes is this large: it is not read
        marker = fsops.marker_bytes(self.skill, "0" * 64)
        self.put(fsops.MARKER_NAME, marker + b" " * (4 * MIB))
        self.assertIn("is larger than 4 MiB", self.refused())


class EntryTests(TreeCase):
    def link(self, entry: Path, target: Path) -> None:
        try:
            fsops.create_dir_link(entry, target)
        except (OSError, NotImplementedError):
            self.skipTest("this machine cannot create a directory link")

    def test_a_link_at_the_top_is_followed(self):
        entry = self.root / "entry"
        self.link(entry, self.skill)
        self.assertEqual([f[0] for f in stage(entry, "x", scan=False).files], ["SKILL.md"])

    def test_a_link_that_leads_nowhere(self):
        entry = self.root / "entry"
        gone = self.root / "gone"
        gone.mkdir()
        self.link(entry, gone)
        gone.rmdir()
        with self.assertRaisesRegex(Refused, "x leads to a folder that does not exist"):
            stage(entry, "x", scan=False)

    @unittest.skipIf(os.name == "nt" and not fsops.can_create_symlinks(), "no symlinks")
    def test_a_symlink_inside(self):
        other = self.root / "other"
        other.write_bytes(b"x")
        os.symlink(other, self.skill / "inner")
        self.assertIn("inner inside the skill is a link, junction", self.refused())

    @unittest.skipUnless(os.name == "nt", "junctions exist on Windows")
    def test_a_junction_inside(self):
        (self.root / "other").mkdir()
        fsops.create_junction(self.skill / "inner", self.root / "other")
        self.assertIn("inner inside the skill is a link, junction", self.refused())

    @unittest.skipUnless(os.name == "nt", "reparse points exist on Windows")
    def test_any_reparse_point_inside(self):
        (self.root / "other").mkdir()
        fsops.create_junction(self.skill / "inner", self.root / "other")
        with mock.patch.object(skill_tree, "is_junction", lambda _path: False):
            reason = self.refused()
        self.assertIn("other reparse point (such as a cloud placeholder)", reason)

    @unittest.skipUnless(hasattr(os, "mkfifo"), "no pipes")
    def test_a_pipe(self):
        os.mkfifo(self.skill / "pipe")
        self.assertIn("pipe inside the skill is not a regular file", self.refused())

    def test_a_file_that_is_swapped_while_it_is_read(self):
        real = os.fstat

        def other(handle):
            info = real(handle)
            fields = list(info)
            fields[1] = info.st_ino + 1
            return os.stat_result(fields)

        with mock.patch.object(skill_tree.os, "fstat", other), self.assertRaises(Changed) as got:
            self.stage()
        self.assertEqual(str(got.exception), "SKILL.md changed while it was read; try again")

    def swapped_after(self, where: str, folder: Path, real: object, *more: str) -> str:
        """The reason when `folder` becomes a link to a copy of itself, with the files `more`
        too, right after `real`, the function `where`, was first asked about it or about a file
        in it."""
        aside = self.root / "aside"
        done: list[bool] = []
        # the folder itself, and not only what is in it, is asked about by `_is_link`
        asked = (folder,) if where == "_is_link" else (folder / "x",)

        def swap(path, *args):
            result = real(path, *args)
            if not done and Path(path) in asked:
                done.append(True)
                shutil.copytree(folder, self.root / "other")
                for name in more:
                    (self.root / "other" / name).write_bytes(b"x")
                folder.rename(aside)
                self.link(folder, self.root / "other")
            return result

        with mock.patch.object(skill_tree, where, swap), self.assertRaises(Changed) as got:
            self.stage()
        self.assertEqual(done, [True])
        return str(got.exception)

    def test_a_folder_swapped_for_a_link_before_it_is_listed(self):
        self.put("sub/x")
        # the `.env` is only behind the link, and the link is not listed: it is not named
        reason = self.swapped_after(
            "_is_link", self.skill / "sub", skill_tree._is_link, ".env"
        )
        self.assertEqual(reason, "sub changed while it was read; try again")

    def test_a_folder_swapped_for_a_link_while_its_files_are_read(self):
        self.put("sub/x")
        reason = self.swapped_after("_content", self.skill / "sub", skill_tree._content)
        self.assertEqual(reason, "sub changed while it was read; try again")

    def test_a_skill_file_in_another_case(self):
        (self.skill / "SKILL.md").rename(self.skill / "skill.md")
        self.assertEqual(
            self.refused(), "demo-path has skill.md, but tools need SKILL.md exactly"
        )

    def test_no_skill_file_at_the_top(self):
        (self.skill / "SKILL.md").unlink()
        self.put("sub/SKILL.md")
        self.assertIn("demo-path has no SKILL.md file at its top", self.refused())

    def test_a_skill_file_that_is_a_folder(self):
        (self.skill / "SKILL.md").unlink()
        self.put("SKILL.md/x")
        self.assertIn("has no SKILL.md file", self.refused())

    def test_a_file_that_cannot_be_read(self):
        self.put("closed")
        real = os.open

        def refuse(path, *args, **options):
            if str(path).endswith("closed"):
                raise PermissionError("no")
            return real(path, *args, **options)

        with mock.patch.object(skill_tree.os, "open", refuse):
            self.assertEqual(self.refused(), "closed cannot be read (PermissionError)")


class LimitTests(TreeCase):
    def test_400_files(self):
        for number in range(399):
            self.put(f"f/{number}", b"")
        self.assertEqual(len(self.names()), 400)
        self.put("f/more", b"")
        self.assertIn("more than 400 files", self.refused())

    def test_16_mib_in_all(self):
        head = (self.skill / "SKILL.md").stat().st_size
        for number in range(3):
            self.put(f"big{number}", bytes(4 * MIB))
        last = self.put("big3", bytes(4 * MIB - head))
        self.assertEqual(self.stage().total, 16 * MIB)
        last.write_bytes(bytes(4 * MIB - head + 1))
        self.assertIn("larger than 16 MiB", self.refused())

    def test_4_mib_per_file(self):
        big = self.put("big", bytes(4 * MIB))
        self.assertEqual(len(self.stage().files), 2)
        big.write_bytes(bytes(4 * MIB + 1))
        self.assertIn("big is larger than 4 MiB", self.refused())

    def test_16_folders_deep(self):
        deep = "/".join("d" * 1 for _ in range(16))
        self.put(f"{deep}/x")
        self.assertIn(f"{deep}/x", self.names())
        self.put(f"{deep}/d/x")
        self.assertIn(f"{deep}/d is more than 16 folders deep", self.refused())


    def test_400_folders(self):
        for number in range(400):
            (self.skill / f"d{number}").mkdir()
        self.assertEqual(self.names(), ["SKILL.md"])
        (self.skill / "d0" / "more").mkdir()
        self.assertIn("more than 400 folders", self.refused())


class ListingTests(TreeCase):
    """`inspect`, which only looks at names, kinds and sizes."""

    def refused(self, **_options) -> str:
        with (
            mock.patch.object(skill_tree.os, "open", side_effect=AssertionError("opened")),
            self.assertRaises(Refused) as caught,
        ):
            skill_tree.inspect(self.skill, "demo-path")
        return str(caught.exception)

    def test_no_file_is_opened(self):
        self.put("sub/notes", SECRET.encode())
        with mock.patch.object(skill_tree.os, "open", side_effect=AssertionError("opened")):
            self.assertIsNone(skill_tree.inspect(self.skill, "demo-path"))

    def test_the_names_and_the_sizes_are_checked(self):
        self.put(".env")
        self.assertIn(".env is a kind of file", self.refused())
        (self.skill / ".env").unlink()
        self.put("big", bytes(4 * MIB + 1))
        self.assertIn("big is larger than 4 MiB", self.refused())
        self.put("big", bytes(4 * MIB))
        for number in range(3):
            self.put(f"more{number}", bytes(4 * MIB))
        self.assertIn("larger than 16 MiB", self.refused())

    def test_what_is_no_regular_file_is_refused(self):  # on every system
        with mock.patch.object(skill_tree.stat, "S_ISREG", lambda _mode: False):
            self.assertIn("SKILL.md inside the skill is not a regular file", self.refused())

    def test_no_skill_file(self):
        (self.skill / "SKILL.md").unlink()
        self.assertIn("has no SKILL.md file", self.refused())


class ReadingTests(TreeCase):
    def test_a_file_too_large_is_not_read_at_all(self):
        self.put("big", bytes(4 * MIB + 1))
        real = os.fdopen

        def only_small(handle, *args, **options):
            self.assertLessEqual(os.fstat(handle).st_size, 4 * MIB)
            return real(handle, *args, **options)

        with mock.patch.object(skill_tree.os, "fdopen", only_small):
            self.assertIn("big is larger than 4 MiB", self.refused())

    def test_a_file_that_grows_while_it_is_read_is_refused(self):
        self.put("big", bytes(4 * MIB + 1))
        real = os.fstat

        def smaller(handle):
            fields = list(real(handle))
            fields[6] = 1
            return os.stat_result(fields)

        with mock.patch.object(skill_tree.os, "fstat", smaller):
            self.assertIn("big is larger than 4 MiB", self.refused())

    def test_no_memory_is_set_aside_for_a_small_file(self):
        for number in range(5):
            self.put(f"f{number}")
        tracemalloc.start()
        self.addCleanup(tracemalloc.stop)
        self.stage()
        self.assertLess(tracemalloc.get_traced_memory()[1], MIB)


class ContentTests(TreeCase):
    def test_a_certain_secret_in_a_text(self):
        self.put("notes", f"one\r\ntoken: {SECRET}\r\n".encode())
        reason = self.refused(scan=True)
        self.assertIn("notes line 2 looks like it holds a real secret", reason)
        self.assertNotIn(SECRET, reason)

    def test_a_certain_secret_after_a_byte_order_mark(self):
        self.put("notes", b"\xef\xbb\xbf" + SECRET.encode())
        self.assertIn("notes line 1", self.refused(scan=True))

    def test_a_certain_secret_in_a_binary_file(self):
        self.put("blob", b"\xff\x00\x01" + SECRET.encode() + b"\x00\xfe")
        reason = self.refused(scan=True)
        self.assertIn("the file blob holds what looks like a real secret", reason)
        self.assertNotIn(SECRET, reason)

    def test_a_certain_secret_in_utf_16_and_utf_32(self):
        for codec in ("utf-16-le", "utf-16-be", "utf-32-le", "utf-32-be"):
            with self.subTest(codec=codec):
                self.put("notes", f"\ufeffone\r\ntoken: {SECRET}\r\n".encode(codec))
                reason = self.refused(scan=True)
                self.assertIn("notes line 2 looks like it holds a real secret", reason)

    def test_a_warned_line_of_a_utf_16_file(self):
        self.put("notes", "db_password = ask-the-team-lead-about-it\n".encode("utf-16"))
        (warning,) = self.stage(scan=True).warnings
        self.assertEqual((warning.line, warning.text), (1, "db_password = ***"))

    def test_a_byte_order_mark_is_no_part_of_the_first_line(self):
        self.put("notes", b"\xef\xbb\xbfdb_password = ask-the-team-lead-about-it\n")
        (warning,) = self.stage(scan=True).warnings
        self.assertEqual((warning.line, warning.text), (1, "db_password = ***"))

    def test_a_secret_in_bytes_that_only_start_like_utf_16(self):
        self.put("blob", b"\xff\xfe\x01\x00" + SECRET.encode() + b"\x00")
        self.assertIn("the file blob holds", self.refused(scan=True))

    def test_a_secret_in_a_file_of_another_code_page(self):
        self.put("latin.md", b"caf\xe9\ntoken: " + SECRET.encode() + b"\n")
        reason = self.refused(scan=True)
        self.assertIn("the file latin.md holds what looks like a real secret", reason)
        self.assertNotIn("binary", reason)

    def test_a_line_that_only_looks_like_one(self):
        self.put("notes", b"a\ndb_password = ask-the-team-lead-about-it\n")
        warnings = self.stage(scan=True).warnings
        self.assertEqual([(w.file, w.line) for w in warnings], [("notes", 2)])
        self.assertNotIn("ask-the-team-lead-about-it", warnings[0].text)

    def test_a_warned_line_of_a_windows_file_has_no_carriage_return(self):
        self.put("notes", b"a\r\ndb_password = ask-the-team-lead-about-it\r\n")
        (warning,) = self.stage(scan=True).warnings
        self.assertEqual(warning.text, "db_password = ***")

    def test_a_binary_file_gives_no_warning(self):
        self.put("blob", b"\xff\x00db_password = ask-the-team-lead-about-it\x00")
        self.assertEqual(self.stage(scan=True).warnings, ())

    def test_the_executable_bit_is_kept_where_there_is_one(self):
        self.put("run.bat").chmod(0o755)  # Windows calls a `.bat` executable by itself
        found = []
        for is_windows in (True, False):
            with mock.patch.object(fsops, "IS_WINDOWS", is_windows):
                staged = self.stage()
            env = mock.Mock(config_dir=self.root / "config")
            modes = {op.path.name: op.mode for op in import_ops(env, "demo", staged.files)}
            found.append((staged.digest, modes["run.bat"]))
        self.assertEqual([mode for _digest, mode in found], [None, 0o755])
        self.assertNotEqual(found[0][0], found[1][0])

    def test_a_long_warned_line_is_cut(self):
        self.put("notes", b"db_password = ask-the-team-lead-about-it " + b"word " * 500)
        (warning,) = self.stage(scan=True).warnings
        self.assertLessEqual(len(warning.text), 203)

    def test_without_a_scan_the_content_is_read_only(self):
        self.put("notes", SECRET.encode())
        with mock.patch.object(skill_tree, "scan_text") as scan:
            staged = self.stage()
        scan.assert_not_called()
        self.assertEqual(staged.files[1][1], SECRET.encode())

    def test_the_digest_follows_names_content_and_modes(self):
        notes = self.put("notes", b"abc")
        first = self.stage().digest
        notes.write_bytes(b"abd")
        self.assertNotEqual(self.stage().digest, first)
        notes.write_bytes(b"abc")
        self.assertEqual(self.stage().digest, first)
        notes.rename(self.skill / "other")
        self.assertNotEqual(self.stage().digest, first)
        if os.name != "nt":
            (self.skill / "other").rename(notes)
            notes.chmod(0o755)
            self.assertNotEqual(self.stage().digest, first)
            self.assertTrue(dict((r, x) for r, _d, x in self.stage().files)["notes"])


class DestinationTests(TreeCase):
    def setUp(self) -> None:
        super().setUp()
        self.env = mock.Mock(config_dir=self.root / "config")
        self.env.config_dir.mkdir()
        self.source = mock.Mock(skills=())

    def problem(self, name: str = "demo") -> str | None:
        return destination_problem(self.env, self.source, name)

    def test_a_free_name(self):
        self.assertIsNone(self.problem())
        (self.env.config_dir / "skills" / "other").mkdir(parents=True)
        self.assertIsNone(self.problem())

    def test_a_taken_name_in_any_case(self):
        (self.env.config_dir / "skills" / "Demo").mkdir(parents=True)
        self.assertIn("has a folder named demo already", self.problem())
        self.assertIn("has a folder named DEMO already", self.problem("DEMO"))

    def test_a_file_of_that_name(self):
        (self.env.config_dir / "skills").mkdir()
        (self.env.config_dir / "skills" / "demo").write_bytes(b"")
        self.assertIn("already", self.problem())

    def test_a_name_of_this_run(self):
        self.source = mock.Mock(skills=(mock.Mock(),))
        self.source.skills[0].name = "Demo"
        self.assertIn("already", self.problem())

    def test_names_that_the_loader_skips(self):
        for name in (".hidden", "a/b", "a\\b", SECRET):
            self.assertIn("cannot be copied safely", self.problem(name), name)

    def test_a_skills_folder_that_leads_out(self):
        (self.root / "out").mkdir()
        try:
            fsops.create_dir_link(self.env.config_dir / "skills", self.root / "out")
        except (OSError, NotImplementedError):
            self.skipTest("this machine cannot create a directory link")
        self.assertEqual(self.problem(), resolve.SKILL_SHARED_FOLDER)

    def test_a_skills_folder_that_leads_inside(self):
        (self.env.config_dir / "real").mkdir()
        try:
            fsops.create_dir_link(self.env.config_dir / "skills", self.env.config_dir / "real")
        except (OSError, NotImplementedError):
            self.skipTest("this machine cannot create a directory link")
        self.assertIsNone(self.problem())

    def test_the_staged_bytes_are_written(self):
        notes = self.put("sub/notes", b"first")
        staged = self.stage()
        notes.write_bytes(b"second")
        ops = import_ops(self.env, "demo", staged.files)
        place = self.env.config_dir / "skills" / "demo"
        self.assertEqual([op.path for op in ops], [place / "SKILL.md", place / "sub" / "notes"])
        self.assertEqual(ops[1].transform(None), b"first")
        self.assertEqual([op.expect_sha256 for op in ops], [None, None])


if __name__ == "__main__":
    unittest.main()
