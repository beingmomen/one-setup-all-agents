"""Values that are secret by the name in front of them (`_core/named.py`)."""

import unittest

import _bootstrap  # noqa: F401  (adds src/ to sys.path)
from one_setup_all_agents._core.named import Apart, mask_command, mask_deep, mask_named


class TextTests(unittest.TestCase):
    def test_the_value_is_hidden_and_the_rest_stays(self):
        for text, shown in (
            ('# DB_PASS = "a b"', '# DB_PASS = "***"'),
            ("# DB_PASS='a b'", "# DB_PASS='***'"),
            ("DB_PASS=x demo", "DB_PASS=*** demo"),
            ("run --pat x --quiet", "run --pat *** --quiet"),
            ('"args": ["--pat", "x"]', '"args": ["--pat", "***"]'),
            ('{"npm_auth": "x"}', '{"npm_auth": "***"}'),
            ("--pat DB_PASS=x", "--pat ***"),  # two finds in one place
            ('--pat "DB_PASS=x y"', '--pat "***"'),  # one find inside another
            ("pass: x, pat: y", "pass: ***, pat: ***"),
            ("pass: 12345", "pass: ***"),
            ('{"pass": 12345, "a": 1}', '{"pass": ***, "a": 1}'),
            ("pass:12345678", "pass:***"),
            ("https://example.test/?a=1&auth=x", "https://example.test/?a=1&auth=***"),
            ("https://example.test/?k%65y=x%20y", "https://example.test/?k%65y=***"),
            ("%APP_KEY=x", "%APP_KEY=***"),
        ):
            with self.subTest(text=text):
                self.assertEqual(mask_named(text), shown)

    def test_a_long_value_is_hidden_to_its_end(self):
        long = "a1" * 400
        for text, shown in (
            (f"DB_PASS={long} demo", "DB_PASS=*** demo"),
            (f"pass: pat:{long}, x", "pass: ***, x"),
            (f"run --pat {long}", "run --pat ***"),
            (f'DB_PASS="{long}"', 'DB_PASS="***"'),
            (f"pass={long} pat={long};", "pass=*** pat=***;"),
        ):
            with self.subTest(text=text[:16]):
                self.assertEqual(mask_named(text), shown)

    def test_what_is_left_as_it_is(self):
        for text in (
            "auth:8080", "--auth none", "(auth: none)", "DB_PASS=${DEMO}", "pat == x", "--no-auth x",
            "-v /demo/key:/key", "--author x", "a plain line",
        ):
            with self.subTest(text=text):
                self.assertEqual(mask_named(text), text)


class ParsedTests(unittest.TestCase):
    def test_variables_and_the_values_of_flags(self):
        value = {
            "env": {"DB_PASS": "x y", "NOTE": "x", "PAT": 5, "EMPTY_PASS": ""},
            "args": ["--pat", "x", "--quiet"],
            "demo": {"DB_PASS": "x"},
        }
        self.assertEqual(mask_deep(value, Apart()), {
            "env": {"DB_PASS": "***", "NOTE": "x", "PAT": "*** (2)", "EMPTY_PASS": ""},
            "args": ["--pat", "*** (3)", "--quiet"],
            "demo": {"DB_PASS": "x"},  # only what the entry holds under `env` is a variable
        })

    def test_two_values_stay_two_and_one_stays_one(self):
        apart = Apart()
        found = [mask_deep(["--pat", value], apart)[1] for value in ("a", "b", "a")]
        self.assertEqual(found, ["***", "*** (2)", "***"])
        self.assertEqual(mask_deep("DB_PASS=a", apart), "DB_PASS=***")
        self.assertEqual(mask_deep("DB_PASS=b", apart), "DB_PASS=*** (2)")

    def test_a_command_line(self):
        argv = ["demo", "--pat", "x", '{"env": {"NPM_AUTH": "y"}}', "DB_PASS=z", "{broken", "[1]"]
        self.assertEqual(mask_command(argv, Apart()), [
            "demo", "--pat", "***", '{"env": {"NPM_AUTH": "*** (2)"}}', "DB_PASS=***",
            "{broken", "[1]",
        ])

    def test_a_document_with_nothing_to_hide_keeps_its_text(self):
        argv = ['{"b":1,"a":2}']
        self.assertEqual(mask_command(argv, Apart()), argv)


if __name__ == "__main__":
    unittest.main()
