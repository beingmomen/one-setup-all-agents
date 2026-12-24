"""Which values of a tool are not copied into the shared config (`drift/taken.py`)."""

import unittest

import _bootstrap  # noqa: F401  (adds src/ to sys.path)
from one_setup_all_agents.config_source import server_secret_problems
from one_setup_all_agents.drift.taken import suspects
from one_setup_all_agents.model import McpServer

URL = "https://example.test/mcp"


def names(server: McpServer, old: McpServer | None = None) -> list[tuple[str, str | None]]:
    return [(found.field, found.name) for found in suspects(server, old)]


def with_env(**env: str) -> McpServer:
    return McpServer(name="demo", command="x", env=tuple(env.items()))


def with_args(*args: str) -> McpServer:
    return McpServer(name="demo", command="x", args=args)


def with_url(url: str) -> McpServer:
    return McpServer(name="demo", url=url)


class SuspectTests(unittest.TestCase):
    def test_the_name_of_a_variable(self):
        for name in ("DB_PASS", "PGPASS", "PASSPHRASE", "PAT", "DEMO_PAT", "NPM_AUTH", "SSH_KEY",
                     "APP_KEY", "KEY", "KEY_2", "demoKey", "sshkey"):
            with self.subTest(name=name):
                server = with_env(**{name: "x"})
                self.assertEqual(names(server), [("env", name)])
                self.assertEqual(server_secret_problems(server), [], "the loader takes it")
                self.assertNotIn("'x'", repr(suspects(server)))
                for value in ("", "${DEMO}", "true", "False"):
                    self.assertEqual(names(with_env(**{name: value})), [], value)
        for name in ("PATH", "AUTHOR", "MONKEY", "BYPASS", "COMPASS", "KEYBOARD", "KEY_FILE",
                     "PASSED", "PATTERN", "DEMO"):
            with self.subTest(name=name):
                self.assertEqual(names(with_env(**{name: "x"})), [])

    def test_a_port_is_no_secret(self):
        for args in (
            ("--server", "auth:8080"), ("auth:1",), ("auth:65535",), ("auth:8080/demo",),
            ("(auth:8080)",), ("{auth:8080}",), ("[auth:8080]/demo",), ("auth:8080 demo",),
            ("auth:8080,demo",),
        ):
            with self.subTest(args=args):
                self.assertEqual(names(with_args(*args)), [])
        for args, name in (
            (("pass: 12345",), "pass"), (('{"pass": 12345}',), "pass"),
            (('{"pass":12345}',), "pass"), (("pass:12345678",), "pass"), (("pass:123456",), "pass"),
            (('pass:"1234"',), "pass"), (("pass:'1234'",), "pass"), (('"pass":1234',), "pass"),
            (("pass :1234",), "pass"), (("pass:\t1234",), "pass"), (("auth:x8080",), "auth"),
            (("auth:8080x",), "auth"), (("auth:8080)x",), "auth"), (("auth=8080",), "auth"),
        ):
            with self.subTest(args=args):
                self.assertEqual(names(with_args(*args)), [("args", name)])

    def test_a_word_that_holds_nothing(self):
        for word in ("none", "basic", "Bearer", "OAuth", "oauth2"):
            with self.subTest(word=word):
                for server in (
                    with_env(DEMO_PAT=word),
                    with_args("--auth", word),
                    with_args(f"--auth={word}"),
                    with_args(f'{{"auth": "{word}"}}'),
                    with_args(f"--header auth: {word}"),
                    with_url(f"{URL}?auth={word}"),
                ):
                    self.assertEqual(names(server), [], server)
        for word in ("nonesuch", "oauth3", "bearer-x"):
            with self.subTest(word=word):
                self.assertEqual(names(with_env(DEMO_PAT=word)), [("env", "DEMO_PAT")])

    def test_the_name_in_an_argument(self):
        for args, name in (
            (("--pat", "x"), "--pat"),
            (("--key", "x"), "--key"),
            (("-key", "x"), "-key"),
            (("run --key x --quiet",), "--key"),
            (("--key=x",), "--key"),
            (("--ssh-key='x'",), "--ssh-key"),
            (("-e", "DB_PASS=x"), "DB_PASS"),
            (("DB_PASS=x demo",), "DB_PASS"),
            (("host=demo;pass=x",), "pass"),
            (("--header", "X-Demo-Key: x"), "X-Demo-Key"),
            (("--header", "X-Demo-Key:x"), "X-Demo-Key"),
            (('{"demo": {"pat" : "x"}}',), "pat"),
            ((f"{URL}?key=x",), "key"),
        ):
            with self.subTest(args=args):
                self.assertEqual(names(with_args(*args)), [("args", name)])
                self.assertEqual(server_secret_problems(with_args(*args)), [], "the loader")
        for args in (
            ("--key", "--quiet"), ("--key", "-q"), ("--key", "${DEMO}"), ("--key", "true"),
            ("--key",), ("--key", ""), ("--key=",), ("--key=${DEMO}",), ("--no-auth", "x"),
            ("key", "x"), ("-v", "/demo/key:/key"), ("C:\\demo\\key:x",), ("--author", "x"),
        ):
            with self.subTest(args=args):
                self.assertEqual(names(with_args(*args)), [])

    def test_the_name_in_a_url(self):
        for part, name in (
            ("?key=x", "key"), ("?a=1&auth=x", "auth"), ("#key=x", "key"), ("?k%65y=x", "key"),
            ("?k%2565y=x", "key"), ("?next=%2Fdemo%3Fkey%3Dx", "key"), ("?project_key=demo-1",
            "project_key"),
        ):
            with self.subTest(part=part):
                self.assertEqual(names(with_url(URL + part)), [("url", name)])
        for part in ("?key=", "?key=${DEMO}", "?monkey=x", "/key/x", "?q=key"):
            with self.subTest(part=part):
                self.assertEqual(names(with_url(URL + part)), [])

    def test_the_form_of_a_value(self):
        random = "aB3dE5fG7hJ9kL1mN3pQ_5rS7tU9vW1xY3z"
        for server, where in (
            (with_url(f"{URL}?code={random}"), "url"),
            (with_url(f"{URL}#code={random}"), "url"),
            (with_args(f"{URL}?code={random}"), "args"),
            (with_env(DEMO_URL=f"{URL}?code={random}"), "env"),
            (with_url(f"{URL}?a=%67hp_{'Ab1' * 8}"), "url"),
            (McpServer(name="demo", command="x", cwd=f"/demo?code={random}"), "cwd"),
            (McpServer(name="demo", command=f"demo?code={random}"), "command"),
        ):
            with self.subTest(server=server):
                self.assertEqual(names(server), [(where, None)])
                self.assertEqual(server_secret_problems(server), [], "the loader takes it")

    def test_what_the_shared_config_has_already(self):
        old = McpServer(name="demo", command="x", args=("--key", "x"), env=(("DB_PASS", "x"),))
        new = McpServer(name="demo", command="y", args=("--key", "x"), env=(("DB_PASS", "x"),))
        self.assertEqual(names(new, old), [])
        newer = McpServer(name="demo", command="y", args=("--key", "z"), env=(("DB_PASS", "z"),))
        self.assertEqual(names(newer, old), [("env", "DB_PASS"), ("args", "--key")])


if __name__ == "__main__":
    unittest.main()
