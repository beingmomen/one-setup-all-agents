"""The scan of whole texts: what it refuses, what it only warns about, and what it lets pass.

Every value that looks real is made here from a seeded generator, so that no file holds one.
"""

import random
import string
import time
import unittest

import _bootstrap  # noqa: F401  (adds src/ to sys.path)
from one_setup_all_agents._core import secret_text
from one_setup_all_agents._core.secret_text import (
    Hit,
    hide,
    looks_random,
    masked_lines,
    scan_text,
)

_RNG = random.Random(20261224)
MIXED = string.ascii_letters + string.digits
UPPER = string.ascii_uppercase + string.digits


def rand(length: int, alphabet: str = MIXED) -> str:
    """A value with every character picked at random, sure to hold a letter and a digit."""
    body = "".join(_RNG.choice(alphabet) for _ in range(length - 2))
    return "q" + body + "7" if alphabet is not UPPER else "Q" + body + "7"


BEGIN = "-----BEGIN " + "OPENSSH PRIVATE KEY-----"
END = "-----END " + "OPENSSH PRIVATE KEY-----"
JWT = f"ey{'J'}{rand(20)}.{rand(30)}.{rand(25)}"
UUID = "3f2a9c1b-e04d-5f6a-7b8c-9d0e1f2a3b4c"

#: line -> the kind of the certain hit
REFUSED = {
    f"token {'ghp'}_{rand(36)}": "token",
    f"ANTHROPIC_API_KEY=sk-ant-api03-{rand(40)}": "token",
    f"AKIA{rand(16, UPPER)}": "token",
    JWT: "token",
    BEGIN: "private key",
    "-----BEGIN " + "PRIVATE KEY-----": "private key",
    "-----BEGIN " + "PGP PRIVATE KEY BLOCK-----": "private key",
    f"postgres://admin:{rand(20)}@db/x": "url password",
    f"DB_PASSWORD={rand(20)}": "assignment",
    f'"api_key": "{rand(32)}",': "assignment",
    f"client_secret: {rand(24)}": "assignment",
    f"Authorization: Bearer {rand(40)}": "assignment",
    f"Authorization: Basic {rand(24)}==": "assignment",
    f"--token {rand(30)}": "assignment",
    f"--api-key={rand(28)}": "assignment",
    f"SECRET_KEY={rand(40, '0123456789abcdef')}": "assignment",
    f"password => '{rand(20)}'": "assignment",
    f'auth-key = "{rand(20)}"': "assignment",
    f"export PASSPHRASE={rand(20)};": "assignment",
    f"  signature: {rand(20)}": "assignment",
    f"{{pwd: {rand(20)}}}": "assignment",
    f"[credential = {rand(20)}]": "assignment",
    f"ACCESS_KEY={rand(20)}": "assignment",
    f"private_key: {rand(20)}": "assignment",
    f"`--client-secret` `x`, run --client-secret {rand(20)}": "assignment",
    f"secret_key: {rand(10)}/{rand(20)}+{rand(9)}=": "assignment",  # base64
    f"- token: **{rand(32)}**": "assignment",
    f"token: *{rand(32)}*": "assignment",
    f"https://hooks.slack.com/services/T{rand(8, UPPER)}/B{rand(8, UPPER)}/{rand(24)}": "token",
    f"Stripe {'sk'}_live_{rand(24)}": "token",
    f"{'rk'}_live_{rand(24)}": "token",
    f"{'npm'}_{rand(36)}": "token",
}

#: lines that are only shown to the person
WARNED = (
    "Send a bearer token in the Authorization header.",
    'headers = {"Authorization": f"Bearer {token}"}',
    "API_KEY=your-key",
    "OPENAI_API_KEY=sk-" + "x" * 20,
    "Authorization: Bearer <your-token>",
    "Basic tests cover the rest.",
    "maxTokens: Math.floor(limit / 2)",  # hidden on screen, for the name
    f"maxTokens: {rand(20)}(limit)",
    "api_key: 2024-01-01",
    "password: hunter2abc",
    "password: correct-horse-battery-staple",
    "pass: swordfish",
    "token: 1234567",  # a digit too long to be shown
    # behind the name of a password, nothing is too short
    "password: hunter",
    "DB_PASS=abc",
    "pin: 1234",
    "pin:1234",  # no port behind such a name
    "user_pin=0000",
    "secret: value",
    "client-secret = 'abc'",
    "Passwd: abc",
    "PWD=abc",
    "pass.phrase: abc",
    "run --db-pass abc",
    "DB_PASSWORD_PROD=hunter",
    "DB_PASSWORD_PROD: letmein",
    "ADMIN_PASSWORD_2: hunter",
    "PASSWORD1=letmein",
    "password_value: qwerty",
    "passcode: 482913",
    "PASSCODE=482913",
    "db_pass_prod=letmein",
    "db_pass_prod: letmein",
    "pin_code: 4821",
    "pinCode: 4821",
    "PIN2: 4821",
    "export PGPASSWORD=letmein",
    "DBPASS=abc",
    "clientsecret: abc",
    "* **password**: letmein",
    "| password | letmein |",
    f"build {rand(40, '0123456789abcdef')} passed",  # a long opaque word
    "see flask-restful-api-v2-patterns",  # `sk-` inside a word
    "task-manager-config-v12",
    "risk-assessment-tool-v2-2024",
    "https://user:password@localhost",
    "postgresql://postgres:postgres@localhost",
    f"postgres://admin:{rand(15)}@db/x",
    "token=access_token_value",
    f"ref={rand(40, '0123456789abcdef')}",
    f"project_id={UUID}",
    "sk-ant-Example-Something",
    "sk-" + "".join(_RNG.choice(string.ascii_lowercase) for _ in range(20)),  # no digit
    "AKIA" + "A" * 15 + "1",  # the shape without the variety of a key
)

#: lines that are nothing at all
IGNORED = (
    "TOKEN=${GITHUB_TOKEN}",
    'os.environ["API_KEY"]',
    "{{ secrets.DB_PASSWORD }}",
    "TOKEN=***",
    # too short and plain to be a secret worth a warning
    "max_tokens: 4096",
    "max_tokens=4096",
    "Key: value pairs",
    "The token: it is refreshed",
    "api key: abc",
    "token: 123456",
    "passes: 3",
    "bypass: true",
    "bypass: abc",
    "compass=north",
    "spin: fast",
    "| token | yes |",
    "| secret | where it is kept |",
    "| Name | letmein |",
    "run --token-limit 4096 now",
    # a link made of short parts
    "See [the commands](0018-commands-v1-sync-status-undo.md).",
    "Keep the answers short.",
)


#: Paths, addresses and names of models behind a name that says secret: never certain
NAMES_AND_PATHS = (
    "--password-file /etc/secrets/db_password_2024.txt",
    "token_url: https://oauth2.googleapis.com/token",
    "TOKEN_ENDPOINT=https://login.microsoftonline.com/common/oauth2/v2.0/token",
    "secretName: my-app-secrets-v2-prod",
    "credentials: /srv/keys/service-account-2024.json",
    "credentials_file=./config/gcp/sa-key-prod-01.json",
    "token_path: ~/.cache/tool/oauth2_token_v3.json",
    "signature: HMAC-SHA256/v1.2-RFC2104",
    "api_key_header: X-Api-Key-V2-Header",
    "--token-file=$HOME/x",
    "AUTH_TOKEN_TTL=3600:minutes/2weeks",
    "password_policy: min12-max64-upper1-digit1",
    "Use `--api-key-file keys/openai-2025-03.txt` for the CLI.",
    "private_key_path: certs/server-2048bit.pem",
    "access_key_id_format: AKIA/ASIA-prefixed-20chars",
    "token: gpt-4o-mini-2024-07-18",
    "token_model: claude-3-5-sonnet-20241022",
    "apiKeyEnv: OPENAI_API_KEY_PROD2",
    "pwd: /home/dev/projects/app2024",
    "cwd and pwd= /usr/local/lib/python3.11/site-packages",
    "Bearer tokens look like eyJhbGciOi... see docs",
)

_LETTERS = string.ascii_uppercase


class TableTests(unittest.TestCase):
    def test_paths_addresses_and_model_names_are_not_certain(self):
        for line in NAMES_AND_PATHS:
            with self.subTest(line=line[:40]):
                self.assertEqual([hit for hit in scan_text(line) if hit.certain], [])

    def test_a_real_looking_secret_is_certain(self):
        for line, kind in REFUSED.items():
            with self.subTest(kind=kind, line=line[:12]):
                self.assertEqual(scan_text(line), [Hit(1, kind, True)])

    def test_what_mask_would_change_is_only_a_warning(self):
        for line in WARNED:
            with self.subTest(line=line[:30]):
                self.assertEqual(scan_text(line), [Hit(1, "maybe", False)])

    def test_variables_code_and_prose_are_nothing(self):
        for line in IGNORED:
            with self.subTest(line=line[:30]):
                self.assertEqual(scan_text(line), [])

    def test_lines_are_counted_from_one_and_each_line_once(self):
        first, second = rand(24), rand(24)
        text = f"# Demo\n\ntoken: {first} password: {second}\r\nAPI_KEY=your-key\n"
        self.assertEqual(scan_text(text), [Hit(3, "assignment", True), Hit(4, "maybe", False)])

    def test_an_assignment_behind_another_one_is_found(self):
        for line in (f"env: token={rand(20)}", f"a=b:password:{rand(20)}"):
            with self.subTest(line=line[:10]):
                self.assertEqual([hit.certain for hit in scan_text(line)], [True])

    def test_long_lines_are_cheap(self):
        # a pattern that starts anew at each letter, or a value that is read again for each name in
        # front of it, would take minutes here
        lines = ["-" * 100_000, "a." * 50_000, "a:" * 20_000, "token." * 10_000]
        lines += ["password=" * 20_000, "key:" * 40_000, "--password=" * 10_000]
        lines += ["pwd=aB3" * 30_000]  # with a letter and a digit, so that each value is judged
        start = time.monotonic()
        scan_text("\n".join(lines))
        self.assertLess(time.monotonic() - start, 60)

    def test_a_token_shape_inside_a_word_is_not_certain(self):
        key = f"{'sk'}-{rand(30)}"
        for line in (f"key={key}", f'\\"{key}\\"', f"({'ghp'}_{rand(36)})", f"_{key}", f"a-{key}"):
            with self.subTest(line=line[:6]):
                self.assertEqual([hit.certain for hit in scan_text(line)], [True])
        self.assertEqual([hit.certain for hit in scan_text(f"task-{rand(20)}")], [False])

    def test_every_line_that_is_shown_changed_has_a_hit(self):
        body = [f"{rand(20)}/{rand(20)}" for _ in range(2)]
        lines = [*REFUSED, *WARNED, *IGNORED, BEGIN, *body, END]
        lines += ["a ${DEMO:-first", "second", "third} b", "plain words"]
        changed = {
            number
            for number, (line, shown) in enumerate(zip(lines, masked_lines(lines), strict=True), 1)
            if line != shown
        }
        self.assertIn(len(lines) - 2, changed)  # the second line of the fallback
        self.assertLessEqual(changed, {hit.line for hit in scan_text("\n".join(lines))})


class LooksRandomTests(unittest.TestCase):
    #: 16 characters with 12 different ones, four of them twice: exactly 3.5 bits per character
    AT_THE_EDGE = "aabbccdd1234EFGH"

    def test_length(self):
        value = "aB3dE5fG7hJ9kL1m"
        self.assertTrue(looks_random(value))
        self.assertFalse(looks_random(value[:-1]))

    def test_entropy(self):
        self.assertTrue(looks_random(self.AT_THE_EDGE))
        self.assertFalse(looks_random("aaabbccd1234EFGH"))  # 3.45 bits
        self.assertFalse(looks_random("aabbccddee12345F"))  # 3.375 bits

    def test_needs_a_letter_and_a_digit(self):
        self.assertFalse(looks_random("aBcDeFgHiJkLmNoPqRsT"))
        self.assertFalse(looks_random("qW+eR/tY=uI~oP+aS"))  # varied, no word, and no digit
        self.assertFalse(looks_random("12345678901234567890"))
        self.assertFalse(looks_random("1234-5678.9012:3456"))

    def test_one_part_between_the_marks_must_be_random_by_itself(self):
        part = "aB3dE5fG7hJ9kL1m"
        for mark in "/:.~_+=-":
            with self.subTest(mark=mark):
                # both halves are too short, and together they would be long and varied
                self.assertFalse(looks_random(f"{part[:8]}{mark}{part[8:]}"))
                self.assertTrue(looks_random(f"ab{mark}{part}"))

    def test_every_placeholder_word_and_mark(self):
        value = "aB3dE5fG7hJ9kL1mN2pQ"
        words = (
            "your", "example", "sample", "dummy", "placeholder", "changeme", "change_me",
            "redacted", "replace", "insert", "here", "test", "fake", "xxx",
        )
        marks = ("...", "***", "<", ">", "{", "}", "$", "%", "[", "]")
        self.assertTrue(looks_random(value))
        for word in (*words, *(w.upper() for w in words), *marks):
            with self.subTest(word=word):
                self.assertFalse(looks_random(value + word))
                self.assertFalse(looks_random(word + value))

    def test_a_token_shape_with_a_placeholder_is_only_a_warning(self):
        line = f"ghp_example{rand(30)}"
        self.assertEqual(scan_text(line), [Hit(1, "maybe", False)])


class MarkupTests(unittest.TestCase):
    def test_a_name_in_the_marks_of_markdown_is_the_name(self):
        value = rand(22)
        for name in ("token", "API_KEY", "client_secret", "password"):
            for form in (
                "- **{n}**: {v}",
                "- **{n}**: `{v}`",
                "- `{n}`: {v}",
                "- `{n}` = `{v}`",
                "| {n} | {v} |",
                "| `{n}` | `{v}` | note |",
                "- **{n}:** {v}",
                "- **{n}:** `{v}`",
                "{n}: `{v}`",
                "{n}: **{v}**",
                "{n} = `{v}`",
            ):
                line = form.format(n=name, v=value)
                with self.subTest(line=form, name=name):
                    self.assertEqual([hit.certain for hit in scan_text(line)], [True])
                    (shown,) = masked_lines([line])
                    self.assertNotIn(value, shown)
                    self.assertIn(name, shown)

    def test_marks_inside_a_password_do_not_cut_it(self):
        self.assertEqual(masked_lines(["password: ab*cd`ef9"]), ["password: ***"])
        self.assertEqual(masked_lines(["**token:** abcdefghijk"]), ["**token:** ***"])


class HideTests(unittest.TestCase):
    def test_what_is_shown_as_it_is_and_what_is_not(self):
        part = rand(16, string.ascii_letters)
        for line, shown in (
            ("see 0018-commands-v1-sync-status-undo.md", "see 0018-commands-v1-sync-status-undo.md"),
            (f"see release-notes-{part}7-final.md", "see ***"),
            ("Key: value, max_tokens=4096; pass: abc", "Key: value, max_tokens=4096; pass: ***"),
            ("token=abc password=abc", "token=abc password=***"),
            ("token=$_kept0_ token=abc", "token=$_kept0_ token=***"),  # nothing is put aside
            ("token: 123456 token: 1234567", "token: 123456 token: ***"),
            ("key: password, secret: passwords", "key: password, secret: ***"),
        ):
            with self.subTest(line=line[:30]):
                self.assertEqual(masked_lines([line]), [shown])

    def test_a_value_is_judged_by_its_start(self):
        start = rand(300)
        line = f"password={start}{'a' * 4000}"  # as a whole it is not varied enough
        self.assertEqual([hit.certain for hit in scan_text(line)], [True])
        self.assertEqual(hide([line]), ["password=***"])

    def test_a_long_secret_is_hidden_to_its_end(self):
        secret = rand(2000)
        for line in (
            f"password={secret}",
            f"password=token={secret}",
            "password=" * 200 + f"token={secret}",
            f"--token {secret}",
        ):
            with self.subTest(line=line[:16], length=len(line)):
                self.assertEqual([hit.certain for hit in scan_text(line)], [True])
                (shown,) = hide([line])
                self.assertNotIn(secret[-20:], shown)
                self.assertNotIn(secret[:20], shown)

    def test_every_certain_value_is_masked(self):
        for line, kind in REFUSED.items():
            if kind == "private key":
                continue
            values = [line[a:b] for _kind, a, b in secret_text._certain(line)]
            with self.subTest(kind=kind, line=line[:12]):
                (shown,) = hide([line])
                for value in values:
                    self.assertNotIn(value, shown)
                self.assertIn("***", shown)

    def test_the_lines_of_a_private_key_are_hidden(self):
        body = [f"{rand(20)}/{rand(20)}+{rand(20)}" for _ in range(3)]
        lines = ["before", BEGIN, *body, f"{rand(8)}{END} after", "after"]
        self.assertEqual(
            hide(lines), ["before", BEGIN, "***", "***", "***", f"***{END} after", "after"]
        )
        shown = hide([f'"{BEGIN}\\n{body[0]}\\n{END}"'])
        self.assertNotIn(body[0], shown[0])

    def test_a_key_that_is_never_closed_hides_all_below(self):
        self.assertEqual(hide([BEGIN, "one", "two"]), [BEGIN, "***", "***"])

    def test_a_fallback_over_several_lines_keeps_the_number_of_lines(self):
        lines = ["a ${DEMO:-first-private", "second-private", "third-private} b", "c"]
        shown = hide(lines)
        self.assertEqual(shown, ["a ${DEMO:-***}", "***", "*** b", "c"])
        self.assertEqual(hide([]), [])


if __name__ == "__main__":
    unittest.main()
