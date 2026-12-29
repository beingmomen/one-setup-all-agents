"""The edit of `mcp.jsonc` for `resolve`: exact, or refused (docs/decisions/0026)."""

import shutil
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest import mock

import _bootstrap  # noqa: F401  (adds src/ to sys.path)
from one_setup_all_agents.config_source import (
    MCP_NAME,
    SOURCE_CONFIG_NAME,
    ServerEntry,
    load_source,
    render_source_config,
)
from one_setup_all_agents.drift import source_edit
from one_setup_all_agents.drift.source_edit import (
    SourceChangedError,
    SourceEditError,
    plan_source_edit,
)
from one_setup_all_agents.model import Env, McpServer

ONE = ServerEntry(McpServer(name="one", command="x"))


class SourceEditCase(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp(prefix="osaa-source-")).resolve()
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        self.config = self.root / "config"
        self.config.mkdir()
        self.env = Env(self.root, "linux", {}, self.config, self.root / "state")
        (self.config / SOURCE_CONFIG_NAME).write_text(render_source_config({}), "utf-8")
        self.file = self.config / MCP_NAME

    def write(self, servers: str, rest: str = "") -> None:
        self.file.write_bytes(('{"version": 1, "servers": ' + servers + rest + "}\n").encode())

    def edit(self, **targets):
        return plan_source_edit(self.env, load_source(self.config, ["demo"]), ["demo"], targets)

    def after(self, **targets) -> str:
        """The new text. The plan itself writes nothing."""
        before = self.file.read_bytes() if self.file.exists() else None
        op = self.edit(**targets).op
        self.assertEqual(self.file.read_bytes() if self.file.exists() else None, before)
        return op.transform(before).decode("utf-8")

    def refused(self, says: str, **targets) -> None:
        with self.assertRaisesRegex(SourceEditError, says):
            self.edit(**targets)


class EditTests(SourceEditCase):
    def test_policy_comments_and_empty_selectors_survive(self):
        for ids in ((), ("demo",)):
            raw = '["demo"]' if ids else "[]"
            selector = '"disabled_for": /* keep */ ' + raw
            other = '"two": {"command":"y", "disabled_for": []}'
            self.write('{"one":{"command":"old", ' + selector + "}, " + other + "}")
            text = self.after(one=replace(ONE, disabled_for=ids))
            self.assertIn(selector, text)
            self.assertIn(other, text)

    def test_unusual_layouts(self):
        for servers in ("{}", "{ }", "{\n}", '{"two": {"command": "y"}}', "{ // none\n}"):
            with self.subTest(servers=servers):
                self.write(servers)
                self.file.write_text(self.after(one=ONE), "utf-8")
                self.assertEqual(load_source(self.config, ["demo"]).servers["one"], ONE)

    def test_no_servers_member_and_no_file(self):
        self.file.write_text('{"version": 1}', "utf-8")
        self.assertIn('"one"', self.after(one=ONE))
        self.file.unlink()
        self.assertIn('"one"', self.after(one=ONE))
        self.assertIsNone(self.edit(one=ONE).op.expect_sha256)

    def test_several_servers_are_one_edit(self):
        self.write('{"one": {"command": "x"}, "two": {"command": "y"}, "three": {"command": "z"}}')
        new = ServerEntry(McpServer(name="four", command="w"))
        changed = replace(ONE, server=replace(ONE.server, command="changed"))
        text = self.after(one=changed, two=None, four=new)
        self.assertIn('"three": {"command": "z"}', text)
        self.assertNotIn("two", text)
        self.assertIn('"changed"', text)
        self.assertIn('"four"', text)

    def test_a_default_that_is_written_out(self):
        self.write('{"one": {"command": "x", "args": [], "enabled": true}}')
        changed = replace(ONE, server=replace(ONE.server, args=("1",)))
        self.file.write_text(self.after(one=changed), "utf-8")
        self.assertEqual(load_source(self.config, ["demo"]).servers["one"], changed)

    def test_a_default_that_the_new_transport_cannot_have(self):
        remote = ServerEntry(McpServer(name="one", url="https://example.test/mcp"))
        empty = '"args": [], "cwd": "", "env": {}, "env_vars": []'
        for old, new in (
            ('{"command": "x", %s}' % empty, remote),
            ('{"url": "https://example.test/mcp", "headers": {}}', ONE),
        ):
            with self.subTest(old=old):
                self.write('{"one": %s}' % old)
                self.file.write_text(self.after(one=new), "utf-8")
                self.assertEqual(load_source(self.config, ["demo"]).servers["one"], new)

    def test_an_empty_folder_that_is_written_out_stays(self):
        self.write('{"one": {"command": "x", "cwd": ""}}')
        text = self.after(one=replace(ONE, server=replace(ONE.server, args=("1",))))
        self.assertIn('"cwd": ""', text)
        self.assertIn('"1"', text)

    def test_a_comment_that_goes_away_with_its_value_is_named(self):
        servers = """{ // all
          "one": {"command": "x", "args": ["1", /* in it */ "//2" // last
          ]}, // after
          "two": {"command": "y" /* two */}
        }"""
        self.write(servers)
        old = ServerEntry(McpServer(name="one", command="x", args=("1", "//2")))
        self.assertEqual(load_source(self.config, ["demo"]).servers["one"], old)
        same = self.edit(one=replace(old, server=replace(old.server, command="new")))
        self.assertEqual(same.lost_comments, ())
        fewer = self.edit(one=replace(old, server=replace(old.server, args=("1",))))
        self.assertEqual(sorted(fewer.lost_comments), ["/* in it */", "// last"])
        self.assertIn("/* two */", self.edit(two=None).lost_comments)

    def test_the_byte_order_mark_stays(self):
        self.write('{"one": {"command": "x"}}')
        self.file.write_bytes(b"\xef\xbb\xbf" + self.file.read_bytes())
        op = self.edit(one=None).op
        self.assertTrue(op.transform(None).startswith(b"\xef\xbb\xbf{"))


class RefusalTests(SourceEditCase):
    def test_a_name_that_is_there_twice(self):
        changed = replace(ONE, server=replace(ONE.server, env=(("A", "2"),)))
        for servers, rest, targets in (
            ('{"one": {"command": "x"}, "one": {"command": "x"}}', "", {"one": None}),
            ('{"one": {"command": "x", "command": "x"}}', "", {"one": changed}),
            ('{"one": {"command": "x", "env": {"A": "1", "A": "1"}}}', "", {"one": changed}),
            ('{"one": {"command": "x"}}', ', "version": 1', {"one": None}),
        ):
            with self.subTest(servers=servers):
                self.write(servers, rest)
                self.refused("twice", **targets)

    def test_mixed_line_endings(self):
        self.write('{\r\n"one": {"command": "x"}\n}')
        self.refused("line endings", one=None)

    def test_a_file_that_changed_since_it_was_loaded(self):
        self.write('{"one": {"command": "x"}}')
        source = load_source(self.config, ["demo"])
        self.write('{"one": {"command": "later"}}')
        for later in (None, '{"version": 1, "servers": {"one": 5}}', "{broken"):
            with self.subTest(later=later):
                if later is not None:
                    self.file.write_text(later, "utf-8")
                with self.assertRaisesRegex(SourceChangedError, "changed just now"):
                    plan_source_edit(self.env, source, ["demo"], {"one": None})
        self.file.unlink()
        with self.assertRaisesRegex(SourceChangedError, "changed just now"):
            plan_source_edit(self.env, source, ["demo"], {"one": None})

    def test_a_file_that_is_no_text_any_more(self):
        self.write('{"one": {"command": "x"}}')
        source = load_source(self.config, ["demo"])
        self.file.write_bytes(b"\xff\xfe{}")
        with self.assertRaisesRegex(SourceEditError, "not UTF-8"):
            plan_source_edit(self.env, source, ["demo"], {"one": None})

    def test_an_entry_the_loader_would_refuse(self):
        self.write("{}")
        bad = ServerEntry(McpServer(name="one", command="x"), tools=("unknown",))
        self.refused("would not be valid", one=bad)

    def test_an_edit_that_would_touch_another_server(self):
        """The same meaning is not enough: the bytes of the others must stay."""
        self.write('{"one": {"command": "x"}, "two": {"command": "y"}}')
        real = source_edit.edit_object

        def careless(*args, **options):
            return real(*args, **options).replace('{"command": "y"}', '{ "command": "y" }')

        with mock.patch.object(source_edit, "edit_object", careless):
            self.refused("more than the chosen servers", one=None)

    def test_a_text_that_the_editor_does_not_understand(self):
        self.write('{"one": {"command": "x"}}')
        broken = source_edit.EditError("demo reason")
        with mock.patch.object(source_edit, "edit_object", side_effect=broken):
            self.refused("cannot be edited safely: demo reason", one=None)

    def test_a_value_that_the_file_cannot_hold(self):
        self.write("{}")
        spaces = ServerEntry(McpServer(name="other", command="x"))  # its own name says otherwise
        self.refused("exactly", one=spaces)

    def test_half_of_a_surrogate_pair(self):
        self.write("{}")
        bad = ServerEntry(McpServer(name="one", command="x", args=("\ud800",)))
        self.refused("no text file can hold", one=bad)

    def test_a_link_out_of_the_shared_config(self):
        self.write('{"one": {"command": "x"}}')
        outside, inside = self.root / "outside.jsonc", self.config / "real.jsonc"
        shutil.copy(self.file, inside)
        shutil.copy(self.file, outside)
        with mock.patch.object(source_edit, "resolve_target", return_value=inside):
            self.assertNotIn("one", self.after(one=None))
        with mock.patch.object(source_edit, "resolve_target", return_value=outside):
            self.refused("leads out of the shared config", one=None)

    def test_a_real_link(self):
        self.write('{"one": {"command": "x"}}')
        outside = self.root / "outside.jsonc"
        shutil.move(self.file, outside)
        try:
            self.file.symlink_to(outside)
        except (OSError, NotImplementedError):
            self.skipTest("this machine cannot create a file symlink")
        self.refused("leads out of the shared config", one=None)


if __name__ == "__main__":
    unittest.main()
