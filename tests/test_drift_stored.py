"""The diff of a stored entry names every value, and shows none that may be private."""

import json
import unittest

import _bootstrap  # noqa: F401  (adds src/ to sys.path)
from one_setup_all_agents.drift.stored import entry_diff, known_values
from one_setup_all_agents.model import HeaderRef, McpServer

SECRET, OTHER = "ghp_" + "Ab1" * 12, "ghp_" + "Zy9" * 12


def lines(before, after, known=(), clean=str) -> list[str]:
    """The changed and kept lines, without the head of the diff."""
    sides = [None if entry is None else json.dumps(entry).encode() for entry in (before, after)]
    return entry_diff(*sides, ("now", "after"), clean, known)[3:]


class EntryDiffTests(unittest.TestCase):
    def test_every_leaf_is_a_line(self):
        entry = {"env": {"A": "plain", "PIN": 1234}, "extra": {"deep": [{"x": "y"}]}, "n": 5}
        shown = lines(entry, None)
        self.assertEqual(
            [line[1:].strip() for line in shown],
            ["{", '"env": {', '"A": "***",', '"PIN": "*** (2)"', "},", '"extra": {', '"deep": [',
             "{", '"x": "*** (3)"', "}", "]", "},", '"n": 5', "}"],
        )
        self.assertTrue(all(line.startswith("-") for line in shown))

    def test_what_stays_is_there_too_and_not_marked(self):
        before = {"a": {"b": 1}, **{f"k{n}": True for n in range(20)}, "z": 1}
        shown = lines(before, {**before, "z": 2})
        self.assertIn('     "b": 1', shown)
        self.assertEqual([x for x in shown if x[0] != " "], ['-  "z": 1', '+  "z": 2'])

    def test_two_values_never_look_the_same(self):
        shown = lines({"env": {"DEMO_TOKEN": SECRET}}, {"env": {"DEMO_TOKEN": OTHER}})
        changed = [line.strip() for line in shown if line[0] in "+-"]
        self.assertEqual(changed, ['-    "DEMO_TOKEN": "***"', '+    "DEMO_TOKEN": "*** (2)"'])
        self.assertEqual(lines({"a": SECRET}, {"a": SECRET}), [])
        shown = lines({"a": SECRET, "b": SECRET}, None)
        self.assertEqual(sum('"***"' in line for line in shown), 2, "one value, one look")

    def test_two_names_that_are_masked_are_two_lines(self):
        shown = "\n".join(lines({"env": {SECRET: True, OTHER: False}}, None))
        self.assertIn('"***": true', shown)
        self.assertIn('"*** (2)": false', shown)

    def test_a_value_is_shown_only_when_the_neutral_model_has_it(self):
        server = McpServer(
            name="demo", command="npx", args=("--token", "abc", "-y"), env=(("A", "on"),),
            env_vars=("DEMO",), cwd="/demo",
        )
        known = known_values([server, None])
        shown = "\n".join(
            lines(
                {
                    "type": "stdio", "command": "npx.cmd", "args": ["--token", "abc", "-y"],
                    "env": {"A": "on", "B": "private"}, "cwd": "/demo", "env_vars": ["DEMO"],
                    "note": "private",
                },
                None,
                known,
            )
        )
        for text in ("stdio", "npx.cmd", "--token", "-y", '"A": "on"', "/demo", "DEMO"):
            self.assertIn(text, shown)
        self.assertNotIn("private", shown)
        self.assertNotIn("abc", shown)

    def test_a_header_shows_only_a_reference(self):
        known = known_values(
            [McpServer(name="demo", url="https://example.test", headers=(HeaderRef("X", "V"),))]
        )
        headers = {"A": "Bearer ${T}", "B": "{env:T}", "C": "letmein", "D": f"{SECRET} ${{T}}"}
        shown = "\n".join(lines({"headers": headers, "var": "V"}, None, known))
        for text in ('"A": "Bearer ${T}"', '"B": "{env:T}"', '"C": "***"', '"var": "V"'):
            self.assertIn(text, shown)
        self.assertNotIn("letmein", shown)
        self.assertNotIn(SECRET, shown)

    def test_below_a_secret_name_every_value_is_named(self):
        shown = "\n".join(lines({"credentials": {"id": 1, "list": ["a", "b"]}}, None, ("a", "b")))
        self.assertIn('"id": "***"', shown)
        self.assertIn('"*** (2)"', shown)
        self.assertIn('"*** (3)"', shown)

    def test_without_known_values_only_secrets_are_hidden(self):
        shown = "\n".join(lines({"description": "demo", "env": {"API_KEY": "x"}}, None, None))
        self.assertIn('"description": "demo"', shown)
        self.assertIn('"API_KEY": "***"', shown)

    def test_the_home_folder_is_shortened(self):
        shown = lines({"cwd": "/home/demo/x"}, None, None, lambda t: t.replace("/home/demo", "~"))
        self.assertIn('-  "cwd": "~/x"', shown)

    def test_an_entry_that_is_no_object(self):
        self.assertEqual(lines("text", None), ['-"***"'])


if __name__ == "__main__":
    unittest.main()
