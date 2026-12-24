"""Tests for _core.mask: credential and path masking."""

import itertools
import json
import unittest

import _bootstrap  # noqa: F401
from mask_corpus import ARGV_CASES, ENV_CASES, JSON_CASES, REFERENCES, TEXT_CASES
from one_setup_all_agents._core import mask


class MaskTests(unittest.TestCase):
    def test_compatibility_corpus(self):
        cases = (
            (mask.mask_text, TEXT_CASES),
            (mask.mask_args, ARGV_CASES),
            (mask.mask_json, JSON_CASES),
            (lambda entry: mask.env_value_looks_secret(*entry), ENV_CASES),
        )
        for render, examples in cases:
            for supplied, expected in examples:
                with self.subTest(render=render.__name__, supplied=supplied):
                    self.assertEqual(render(supplied), expected)
        for reference in REFERENCES:
            with self.subTest(reference=reference):
                self.assertTrue(mask.is_env_ref(reference))
                self.assertEqual(mask.mask_args(["--token", reference]), ["--token", reference])
                self.assertFalse(mask.has_secret_argv(["--token", reference]))

    def test_tokenizer_never_reveals_a_planted_value_or_changes_an_already_masked_value(self):
        marker = "demo-planted-private"
        payloads = (
            marker,
            f'"{marker}"',
            f"'a\\'{marker}'",
            f"a\\ {marker}",
            f'"${{TOKEN}}"{marker}',
            f"${{NAME:-${{DEFAULT}}{marker}}}",
        )
        for head, payload, tail in itertools.product(
            ("token=", "Bearer ", "Cookie: "), payloads, ("", "\r\nnext")
        ):
            text = head + payload + tail
            with self.subTest(text=text):
                rendered = mask.mask_text(text)
                self.assertNotIn(marker, rendered)
                self.assertTrue(rendered.endswith(tail))
                self.assertEqual(mask.mask_text(rendered), rendered)

    def test_enclosing_quotes_keep_the_argument_after_a_masked_value(self):
        for command, expected in (
            ('tool "token=demo-marker another-word" next', 'tool "token=***" next'),
            ('tool "token=${TOKEN}"demo-marker next', 'tool "token=***" next'),
            ('tool "token="${TOKEN}"demo-marker" next', 'tool "token=***" next'),
            ("tool 'token='one demo-marker one'' next", "tool 'token=***' next"),
            ("tool 'Bearer 'one demo-marker one'' next", "tool 'Bearer ***' next"),
        ):
            with self.subTest(command=command):
                rendered = mask.mask_text(command)
                self.assertEqual(rendered, expected)
                self.assertEqual(mask.mask_text(rendered), rendered)

    def test_prose_apostrophe_does_not_hide_the_start_of_a_quoted_credential(self):
        text = "it's token=' demo-marker' next"
        expected = "it's token='***' next"
        self.assertEqual(mask.mask_text(text), expected)
        self.assertEqual(mask.mask_text(expected), expected)
        self.assertTrue(mask.has_secret_text(text))
        self.assertTrue(mask.has_secret_argv([text]))
        for empty_value in ("echo 'token=' 'other'", "echo 'token=' other"):
            with self.subTest(empty_value=empty_value):
                self.assertEqual(mask.mask_text(empty_value), empty_value)
                self.assertFalse(mask.has_secret_text(empty_value))
                self.assertFalse(mask.has_secret_argv([empty_value]))

    def test_bracketed_query_credentials_mask_all_parts_and_keep_adjacent_arguments(self):
        values = (
            "[a;demo-marker]",
            "[a;demo-marker]glued-demo-marker",
            '{"value":["a]&demo-marker",5]}',
            r"[a\];demo-marker]",
            "demo-marker",
        )
        url = "https://demo.test?token="
        for value, template in itertools.product(values, ('url "{}" next', "url {} next")):
            with self.subTest(value=value, template=template):
                text = template.format(url + value + "&mode=on")
                expected = template.format(url + "***&mode=on")
                self.assertEqual(mask.mask_text(text), expected)
                self.assertEqual(mask.mask_text(expected), expected)
                self.assertTrue(mask.has_secret_text(text))
                self.assertTrue(mask.has_secret_argv([text]))
        malformed = 'url "' + url + '[a;demo-marker}&mode=on" next\r\nuntouched'
        expected = 'url "' + url + '***\r\nuntouched'
        self.assertEqual(mask.mask_text(malformed), expected)
        self.assertEqual(mask.mask_text(expected), expected)
        for reference in ("${TOKEN}", "{env:TOKEN}", "{{TOKEN}}"):
            with self.subTest(reference=reference):
                text = f'url "{url}{reference}&mode=on" next'
                self.assertEqual(mask.mask_text(text), text)
                self.assertFalse(mask.has_secret_text(text))
                self.assertFalse(mask.has_secret_argv([text]))

    def test_quoted_url_respects_inner_quote_boundaries_before_query_separators(self):
        url = "https://demo.test?token="
        values = (
            ("'a;demo-marker'", "'***'"),
            ("'a&demo-marker'", "'***'"),
            (r"'a\'&demo-marker'", "'***'"),
            ("'a;demo-marker'glued-demo-marker", "***"),
            ("'a;demo-marker' more-demo-marker", "***"),
        )
        for (value, redacted), separator in itertools.product(values, "&;"):
            with self.subTest(value=value, separator=separator):
                tail = f'{separator}mode=on" next\r\nuntouched'
                text = f'url "{url}{value}{tail}'
                expected = f'url "{url}{redacted}{tail}'
                self.assertEqual(mask.mask_text(text), expected)
                self.assertEqual(mask.mask_text(expected), expected)
                self.assertTrue(mask.has_secret_argv([text]))

        for reference in REFERENCES:
            text = f'url "{url}\'{reference}\'&mode=on" next'
            with self.subTest(reference=reference):
                self.assertEqual(mask.mask_text(text), text)
                self.assertFalse(mask.has_secret_argv([text]))

    def test_unclosed_inner_query_quote_consumes_up_to_outer_boundary(self):
        text = 'url "https://demo.test?token=\'a;demo-marker&mode=on" next\r\nuntouched'
        expected = 'url "https://demo.test?token=***" next\r\nuntouched'
        self.assertEqual(mask.mask_text(text), expected)
        self.assertEqual(mask.mask_text(expected), expected)
        self.assertTrue(mask.has_secret_argv([text]))

    def test_quoted_header_punctuation_masks_glued_payload_and_keeps_real_separator(self):
        for quote, punctuation in itertools.product(("'", '"', "`"), "&;,"):
            with self.subTest(quote=quote, punctuation=punctuation):
                header = f"{quote}X-Api-Key: "
                text = f"-H {header}{quote}{punctuation}demo-marker next"
                expected = f"-H {header}***{quote} next"
                self.assertEqual(mask.mask_text(text), expected)
                self.assertEqual(mask.mask_text(expected), expected)
                self.assertTrue(mask.has_secret_argv([text]))
                bare_header = f"{header}{quote}{punctuation}demo-marker"
                self.assertNotIn("demo-marker", mask.mask_args([bare_header])[0])
                self.assertTrue(mask.has_secret_argv([bare_header]))
                for tail in (punctuation, punctuation + " next", punctuation + "\r\nnext"):
                    reference = f"-H {header}${{TOKEN}}{quote}{tail}"
                    self.assertEqual(mask.mask_text(reference), reference)
                    self.assertFalse(mask.has_secret_argv([reference]))

    def test_header_prose_treats_unicode_spacing_as_payload(self):
        for spacing, glued in itertools.product(("\u00a0", "\u2003"), ("", "&", ";part", ",part")):
            with self.subTest(spacing=spacing, glued=glued):
                text = f"-H 'X-Api-Key: '{glued}{spacing}demo-marker next\r\nuntouched"
                expected = "-H 'X-Api-Key: ***' next\r\nuntouched"
                self.assertEqual(mask.mask_text(text), expected)
                self.assertEqual(mask.mask_text(expected), expected)
                self.assertTrue(mask.has_secret_text(text))

    def test_standalone_header_argument_masks_payload_through_its_end(self):
        for spacing in (" ", "\t"):
            with self.subTest(spacing=spacing):
                header = f"'X-Api-Key: '&part{spacing}demo-marker"
                args = ["-H", header, "--mode=on"]
                expected = ["-H", "'X-Api-Key: ***", "--mode=on"]
                self.assertEqual(mask.mask_args(args), expected)
                self.assertEqual(mask.mask_args(expected), expected)
                self.assertTrue(mask.has_secret_argv(args))
                self.assertEqual(mask.mask_text("-H " + header), f"-H 'X-Api-Key: ***'{spacing}demo-marker")

    def test_standalone_header_argument_preserves_complete_references(self):
        for header in (
            "X-Api-Key: \t ",
            "X-Api-Key: ${TOKEN}",
            'Authorization: "Bearer ${TOKEN}"',
            "'Authorization: Bearer ${TOKEN}'\t",
            "'X-Api-Key: \"${TOKEN}\"'",
        ):
            with self.subTest(header=header):
                args = ["-H", header, "--mode=on"]
                self.assertEqual(mask.mask_args(args), args)
                self.assertFalse(mask.has_secret_argv(args))

    def test_glued_header_payload_in_one_argument_stays_masked_after_internal_space(self):
        prefixes = (" \t", "-H", "--header=", "--options=")
        for prefix, space, tail in itertools.product(prefixes, (" ", "\t"), ("", "\r\nnext")):
            with self.subTest(prefix=prefix, space=space, tail=tail):
                start = f"{prefix}'X-Api-Key: "
                header = f"{start}'&part{space}demo-marker{tail}"
                args = [header, "--mode=on"]
                expected = [f"{start}***{tail}", "--mode=on"]
                self.assertEqual(mask.mask_args(args), expected)
                self.assertEqual(mask.mask_args(expected), expected)
                self.assertTrue(mask.has_secret_argv(args))
                self.assertEqual(mask.mask_text(header), f"{start}***'{space}demo-marker{tail}")

        for prefix in prefixes:
            with self.subTest(prefix=prefix):
                args = [f"{prefix}'X-Api-Key: ${{TOKEN}}'& next", "--mode=on"]
                self.assertEqual(mask.mask_args(args), args)
                self.assertFalse(mask.has_secret_argv(args))

    def test_structured_arguments_mask_complete_values_and_keep_neighboring_fields(self):
        marker = "demo-planted-private"
        for assignment in ("--token", "API_TOKEN"):
            with self.subTest(assignment=assignment):
                args = [f"{assignment}=a value with {marker}", "--mode=on"]
                self.assertEqual(mask.mask_args(args), [f"{assignment}=***", "--mode=on"])
                self.assertTrue(mask.has_secret_argv(args))
        config = json.dumps({"api_key": marker, "mode": "on", "env": {"PWD": "/demo"}})
        [shown] = mask.mask_args(["--config=" + config])
        self.assertEqual(
            json.loads(shown.removeprefix("--config=")),
            {"api_key": "***", "mode": "on", "env": {"PWD": "/demo"}},
        )
        self.assertEqual(mask.mask_args([shown]), [shown])

    def test_an_uninspectable_json_argument_is_never_displayed_as_prose(self):
        for arg in ('{"token":"demo-unclosed"', '--config=[{"token":"demo-unclosed"}'):
            with self.subTest(arg=arg):
                self.assertTrue(mask.has_secret_argv([arg]))
                self.assertNotIn("demo-unclosed", mask.mask_args([arg])[0])
        self.assertEqual(mask.mask_args(["[::1]", "{{TOKEN}}"]), ["[::1]", "{{TOKEN}}"])

    def test_detection_is_independent_of_whether_the_rendered_marker_changes(self):
        args = ["--token", "***"]
        self.assertEqual(mask.mask_args(args), args)
        self.assertTrue(mask.has_secret_argv(args))
        self.assertTrue(mask.has_secret_text("${NAME:-***}"))

    def test_token_shapes_built_at_runtime(self):
        shapes = [
            "ghp_" + "Ab1" * 8,
            "github_pat_" + "Ab1_" * 6,
            "nfp_" + "Zy9" * 8,
            "sk-" + "Qw3" * 8,
            "AIza" + "Rt5" * 9,
            "glpat-" + "aB3" * 7,
            "AKIA" + "Q7" * 8,
            "ASIA" + "7Q" * 8,
            "eyJ" + "a" * 12 + "." + "b" * 12 + "." + "c" * 12,
        ]
        for t in shapes:
            out = mask.mask_text(f"prefix {t} suffix")
            self.assertNotIn(t, out)
            self.assertIn(mask.MASK, out)

    def test_bearer_and_userinfo_and_query(self):
        self.assertEqual(mask.mask_text("Bearer FAKE-1"), "Bearer ***")
        self.assertEqual(mask.mask_text("Bearer ${TOKEN_ENV}"), "Bearer ${TOKEN_ENV}")
        self.assertEqual(mask.mask_text("Bearer {env:TOKEN_ENV}"), "Bearer {env:TOKEN_ENV}")
        self.assertEqual(
            mask.mask_text("https://user:FAKE-PW@host.test/x"), "https://user:***@host.test/x"
        )
        self.assertEqual(
            mask.mask_text("https://h.test/m?api_key=FAKE-K&x=1"),
            "https://h.test/m?api_key=***&x=1",
        )
        self.assertEqual(mask.mask_text("--api-key=FAKE-K"), "--api-key=***")
        self.assertEqual(mask.mask_text("GITHUB_TOKEN=FAKE-T"), "GITHUB_TOKEN=***")
        self.assertEqual(
            mask.mask_text("GITHUB_TOKEN=${GITHUB_TOKEN}"), "GITHUB_TOKEN=${GITHUB_TOKEN}"
        )
        self.assertEqual(mask.mask_text("Authorization: FAKE-RAW"), "Authorization: ***")

    def test_a_random_value_in_a_url(self):
        url = "https://example.test/mcp?x=1&{}={}"
        for name, value in (
            ("key", "aB3" * 6),
            ("demo_key", "a1b2c3d4-e5f6a7b8"),
            ("key", "123e4567-e89b-12d3-a456-426614174000"),
            ("token", "0123456789abcdef" * 2),
            ("t", "aB3dE5fG7hJ9kL1mN3pQ_5rS7tU9vW1xY3z"),
        ):
            with self.subTest(name=name, value=value):
                text = url.format(name, value)
                self.assertEqual(mask.mask_text(text), url.format(name, mask.MASK))
                self.assertTrue(mask.has_random_parameter(text))
                # a config that a person wrote is refused only for the name of a credential
                self.assertEqual(mask.has_secret_text(text), name == "token")
        for text in (
            "https://example.test/mcp?key=${DEMO_KEY}",
            "https://example.test/mcp?key=demo",
            "https://example.test/mcp?key=demo-public-documents",
            "https://example.test/mcp?project=abcdefghijklmnopqrst&read_only=true",
            "https://example.test/mcp?account_id=" + "0123456789abcdef" * 2,
            "https://example.test/mcp?ref=3f2a9c1be04d5f6a7b8c9d0e1f2a3b4c5d6e7f80",
            "https://example.test/mcp?ref=release-3f2a9c1be04d5f6a7b8c9d0e1f2a3b4c5d6e7f80",
            "https://example.test/mcp?project_key=my-team-project-2024",
            "https://example.test/mcp?name=demo-server-for-documents-and-more-v2beta",
            "https://example.test/mcp?sort_key=created_at_2024-01-01",
            "https://example.test/mcp?id=123e4567-e89b-12d3-a456-426614174000",
            "https://example.test/mcp?tools=read-files,write-files-2,search-in-files-3,list",
            "https://example.test/mcp?id=demoserver20261224archive",
            "https://example.test/mcp?name=internationalizationservice-2026-12-rc1",
            "https://example.test/mcp?release=demo-server-with-a-long-name-2026.12.24-rc1",
            "@demo/a-long-package-name-with-words@2026.12.24",
            "DEMOAKIA" + "Q7" * 8,
            "monkey=" + "aB3" * 6,
        ):
            with self.subTest(text=text):
                self.assertEqual(mask.mask_text(text), text)
                self.assertFalse(mask.has_random_parameter(text))

    def test_value_after_secret_flag(self):
        self.assertEqual(
            mask.mask_args(["x", "--token", "FAKE-V", "--next"]),
            ["x", "--token", "***", "--next"],
        )
        self.assertEqual(mask.mask_args(["--password", "${PW}"]), ["--password", "${PW}"])
        self.assertEqual(mask.mask_args(["--token", "--other"]), ["--token", "--other"])

    def test_ordinary_values_are_untouched(self):
        keep = [
            "--package=@demo/mcp@latest",
            "demo-npx-mcp",
            "/c",
            "cmd",
            "npx.cmd",
            r"C:\demo\scripts\demo-browser-a-shared.cmd",
            "https://demo-remote.example.test/api/mcp",
            "@modelcontextprotocol/server-github",
            "--browserUrl=http://127.0.0.1:9222",
            "--author=someone",
        ]
        for k in keep:
            self.assertEqual(mask.mask_text(k), k)

    def test_long_opaque_argument_is_masked(self):
        self.assertEqual(mask.mask_text("a1" * 20), "***")

    def test_a_fallback_after_a_reference_is_masked_and_a_plain_reference_is_kept(self):
        for text, want in (
            ("Bearer ${T}", "Bearer ${T}"),
            ("Bearer ${T:-demo-pass}", "Bearer ***"),
            ("token=${T}&x=1", "token=${T}&x=1"),
            ("token=${T:-demo-pass}&x=1", "token=***&x=1"),
            ("https://u:${P}@host", "https://u:${P}@host"),
            ("https://u:${P:-demo}@host", "https://u:***@host"),
            ("token=${TOKEN:-demo&42}", "token=***"),
            ("${UPSTREAM:-demo42}", "${UPSTREAM:-***}"),
            ("https://u:${PREFIX};demo-suffix@host", "https://u:***@host"),
            ("${PRIMARY:-${PREFIX}demo-suffix}", "${PRIMARY:-***}"),
            ("${UNCLOSED:-demo", "${UNCLOSED:-***}"),
            ("Bearer ${T}x", "Bearer ***"),
            ("Bearer %20demo%", "Bearer ***"),
            ("https://u:%2Fdemo%@host", "https://u:***@host"),
            ("Bearer %TOKEN%", "Bearer %TOKEN%"),
        ):
            with self.subTest(text=text):
                self.assertEqual(mask.mask_text(text), want)
        self.assertEqual(mask.mask_args(["--token", "${T:-demo-pass}"]), ["--token", "***"])
        self.assertEqual(mask.mask_args(["--token", "${T}"]), ["--token", "${T}"])

    def test_a_fallback_is_masked_across_escaped_braces_and_lines(self):
        self.assertEqual(mask.mask_text(r"${V:-prefix\}demo-tail}"), "${V:-***}")
        self.assertEqual(mask.mask_fallbacks("a ${V:-x\ndemo-tail} b"), "a ${V:-***} b")

    def test_a_json_argument_is_masked_field_by_field(self):
        self.assertEqual(
            mask.mask_args(['{"api_key":"demo-short"}', '{"mode":"x"}']),
            ['{"api_key": "***"}', '{"mode":"x"}'],
        )

    def test_mask_json_allows_a_scheme_only_in_headers_and_reads_lists_as_command_lines(self):
        cases = (
            ({"env": {"API_TOKEN": "demo2 ${FOO}"}}, {"env": {"API_TOKEN": "***"}}),
            ({"headers": {"Authorization": "Bearer ${T}"}}, {"headers": {"Authorization": "Bearer ${T}"}}),
            ({"headers": {"Authorization": "demo\n${X}"}}, {"headers": {"Authorization": "***"}}),
            ({"env": {"API_TOKEN": ""}}, {"env": {"API_TOKEN": ""}}),
            ({"args": ["--token", "demo2", {"a": 1}]}, {"args": ["--token", "***", {"a": 1}]}),
            ({"extra": ["--token", {"v": "demo2"}]}, {"extra": ["--token", "***"]}),
        )
        for doc, want in cases:
            with self.subTest(doc=doc):
                self.assertEqual(mask.mask_json(doc), want)

    def test_the_scheme_rule_matches_the_model(self):
        from one_setup_all_agents.model import HEADER_SCHEME_PATTERN

        self.assertEqual(mask._SCHEME.pattern, r"\A" + HEADER_SCHEME_PATTERN + r"\Z")

    def test_a_json_key_written_twice_masks_the_whole_argument(self):
        doc = '{"api_key":"demo-literal","api_key":"${API_KEY}"}'
        self.assertEqual(mask.mask_args([doc]), ["***"])
        with self.assertRaises(mask.DuplicateKeyError):
            mask.loads_strict(doc)

    def test_cookie_and_authorization_flags_and_assignments_are_secret(self):
        self.assertEqual(mask.mask_args(["--cookie", "session=demo"]), ["--cookie", "***"])
        self.assertEqual(mask.mask_args(["--authorization", "demo"]), ["--authorization", "***"])
        self.assertEqual(mask.mask_text("cookie=demo-session"), "cookie=***")

    def test_json_the_parser_cannot_inspect_is_masked_whole(self):
        huge = '{"api_key": "demo-value", "n": ' + "9" * 4400 + "}"
        self.assertEqual(mask.mask_args([huge]), ["***"])
        deep = "[" * 1100 + "]" * 1100
        self.assertEqual(mask.mask_args([deep]), ["***"])

    def test_a_dash_value_after_a_secret_flag_is_masked_but_a_flag_is_not(self):
        self.assertEqual(mask.mask_args(["--token", "-123456"]), ["--token", "***"])
        self.assertEqual(mask.mask_args(["--token", "--verbose"]), ["--token", "--verbose"])
        self.assertEqual(mask.mask_args(["--token", "-v"]), ["--token", "-v"])
        self.assertEqual(mask.mask_args(["--token", "-demo-value"]), ["--token", "***"])
        self.assertEqual(mask.mask_json({"args": ["--token", "-123456"]})["args"][1], "***")

    def test_json_attached_to_a_flag_is_judged_field_by_field(self):
        self.assertEqual(
            mask.mask_args(['--config={"api_key": "demo"}', '--config={"mode": "x"}']),
            ['--config={"api_key": "***"}', '--config={"mode": "x"}'],
        )
        self.assertEqual(mask.mask_args(['--token={"a": "demo"}']), ["--token=***"])
        token = "ghp_" + "Ab1" * 8  # a token misfiled as the flag name
        self.assertNotIn(token, mask.mask_args([f"--{token}=" + '{"mode": "x"}'])[0])
        self.assertNotIn(token, mask.mask_args([f"--token_{token}=" + '{"a": 1}'])[0])
        self.assertEqual(mask.mask_args(["--token={env:DEMO_TOKEN}"]), ["--token={env:DEMO_TOKEN}"])
        self.assertEqual(mask.mask_args(['{"pwd": "demo"}']), ['{"pwd": "***"}'])
        self.assertEqual(mask.mask_args(['{"env": {"PWD": "/work"}}']), ['{"env": {"PWD": "/work"}}'])
        self.assertTrue(mask.env_value_looks_secret("X", '--headers={"X-Api-Key": "demo"}'))

    def test_a_clean_json_document_is_never_changed_by_text_patterns(self):
        doc = '{"url":"https://demo.example.test:3000","pkg":"@scope/demo-server"}'
        self.assertEqual(mask.mask_args([doc]), [doc])
        self.assertFalse(mask.env_value_looks_secret("APP_CONFIG", doc))

    def test_a_credential_header_value_is_masked_whole_unless_it_is_a_reference(self):
        for text, want in (
            ("Authorization: Token demo_value_1", "Authorization: ***"),
            ("Authorization: ApiKey demo_value_1", "Authorization: ***"),
            ("Cookie: sid=demo_value_1; b=2", "Cookie: ***"),
            ("curl -H 'Cookie: sid=demo' https://h.test", "curl -H 'Cookie: ***' https://h.test"),
            ("Authorization: Token ${DEMO_TOKEN}", "Authorization: Token ${DEMO_TOKEN}"),
            ("Authorization: Bearer ${DEMO_TOKEN}", "Authorization: Bearer ${DEMO_TOKEN}"),
            ("Cookie: ${DEMO_COOKIE}", "Cookie: ${DEMO_COOKIE}"),
            ("`Authorization: Bearer ${NAME}` (header X)", "`Authorization: Bearer ${NAME}` (header X)"),
        ):
            with self.subTest(text=text):
                self.assertEqual(mask.mask_text(text), want)
        self.assertEqual(mask.mask_args(["-H", "Cookie: sid=demo"]), ["-H", "Cookie: ***"])
        for text, want in (
            ('Authorization: "demo-value"', 'Authorization: "***"'),
            ("Authorization: 'Bearer ${DEMO_TOKEN}'", "Authorization: 'Bearer ${DEMO_TOKEN}'"),
            ('Authorization: demo"tail', "Authorization: ***"),
        ):
            with self.subTest(text=text):
                self.assertEqual(mask.mask_text(text), want)
        self.assertTrue(mask.env_value_looks_secret("EXTRA", 'Authorization: "demo-value"'))
        self.assertTrue(mask.env_value_looks_secret("EXTRA", "Cookie: sid=demo"))

    def test_an_underscore_flag_after_a_secret_flag_is_a_flag(self):
        self.assertEqual(
            mask.mask_args(["--no-password", "--api_key", "demo-value"]),
            ["--no-password", "--api_key", "***"],
        )
        self.assertEqual(
            mask.mask_args(["--no-password", "--api.key", "demo-value"]),
            ["--no-password", "--api.key", "***"],
        )
        for flag in ("--auth.key", "--auth_key", "--auth-key"):
            with self.subTest(flag=flag):
                self.assertEqual(mask.mask_args([flag, "demo"]), [flag, "***"])
        self.assertEqual(mask.mask_json({"auth.key": "demo"}), {"auth.key": "***"})
        self.assertTrue(mask.env_value_looks_secret("AUTH_KEY", "demo"))

    def test_a_header_value_with_more_after_a_quote_is_masked_whole(self):
        for text, want in (
            ('Authorization: "Bearer ${DEMO_TOKEN}" demo-tail', "Authorization: ***"),
            ('Cookie: "a" "demo-tail"', "Cookie: ***"),
            ('Cookie: a="1" b="demo-tail"', "Cookie: ***"),
            ('Authorization: Digest realm="x" response="demo-tail"', "Authorization: ***"),
            ("curl -H 'Cookie: a=\"1\" b=demo-tail' https://h.test", "curl -H 'Cookie: ***' https://h.test"),
        ):
            with self.subTest(text=text):
                self.assertEqual(mask.mask_text(text), want)

    def test_a_quoted_value_after_a_scheme_or_a_secret_name_is_judged(self):
        for text, want in (
            ('api_key="demo-tail"', 'api_key="***"'),
            ("token='demo-tail'", "token='***'"),
            ('Bearer "demo-tail"', 'Bearer "***"'),
            ('token="${DEMO_TOKEN}"', 'token="${DEMO_TOKEN}"'),
            ('token="a\\"b" tail', 'token="***" tail'),
            ('token="never closed', 'token="***'),
            ('token="never closed ends in \\', 'token="***'),
            ('Bearer "never closed ends in \\', 'Bearer "***'),
            ('token="${DEMO_TOKEN}"demo-tail', 'token="***'),
            ('Bearer "${DEMO_TOKEN}"demo-tail', 'Bearer "***'),
            ('token="a"demo-tail', 'token="***'),
            ('token=abc"demo-tail', "token=***"),
            ('{"h": "Bearer demo"}', '{"h": "Bearer ***"}'),
            ("curl -H 'X-Api-Key: 'demo-tail", "curl -H 'X-Api-Key: ***"),
            ('curl -H "Authorization: ${DEMO_TOKEN}"demo-tail', 'curl -H "Authorization: ***'),
            ('curl -H "Authorization: Token "demo-tail', 'curl -H "Authorization: ***'),
            ('token=abc"my demo-tail"', "token=***"),
            ('token=abc" demo-tail"', "token=***"),
            ('token=abc"a\\"b demo-tail"', "token=***"),
            ('"token=abc" next', '"token=***" next'),
            ('curl "token=${DEMO_TOKEN}" "https://h.test"', 'curl "token=${DEMO_TOKEN}" "https://h.test"'),
            ('{"a": "Bearer ${DEMO_TOKEN}", "b": "plain"}', '{"a": "Bearer ${DEMO_TOKEN}", "b": "plain"}'),
            ('curl "token=${DEMO_TOKEN}" "password=demo"', 'curl "token=${DEMO_TOKEN}" "password=***"'),
            ("https://h.test?token={env:DEMO_TOKEN}&x=1", "https://h.test?token={env:DEMO_TOKEN}&x=1"),
            ("'--token={env:DEMO_TOKEN}' --mode=1", "'--token={env:DEMO_TOKEN}' --mode=1"),
            ('Bearer abc"my demo-tail"', "Bearer ***"),
            ("X-Auth-Key: demo-tail", "X-Auth-Key: ***"),
            ("-H 'Auth-Key: demo-tail'", "-H 'Auth-Key: ***'"),
            ('token="abc\\\r\nnext line', 'token="***\r\nnext line'),
            ('--token={"a": "demo-tail"}', "--token=***"),
        ):
            with self.subTest(text=text):
                self.assertEqual(mask.mask_text(text), want)

    def test_authorization_and_cookie_names_hold_secrets(self):
        self.assertTrue(mask.env_value_looks_secret("COOKIE", "session123"))
        self.assertTrue(mask.env_value_looks_secret("AUTHORIZATION", "demo"))
        self.assertFalse(mask.env_value_looks_secret("COOKIE", "${COOKIE}"))

    def test_a_json_env_value_holding_a_secret_looks_secret(self):
        self.assertTrue(mask.env_value_looks_secret("APP_CONFIG", '{"api_key":"demo-literal"}'))
        self.assertFalse(mask.env_value_looks_secret("APP_CONFIG", '{"mode":"test"}'))

    def test_a_reference_with_a_fallback_is_not_a_plain_reference(self):
        self.assertTrue(mask.env_value_looks_secret("DB_PASSWORD", "${DB_PASSWORD:-demo-pass}"))
        self.assertTrue(mask.env_value_looks_secret("API_TOKEN", "{env:API_TOKEN:demo}"))
        self.assertTrue(mask.env_value_looks_secret("LOG_LEVEL", "${LOG_LEVEL:-***}"))
        self.assertTrue(mask.env_value_looks_secret("API_KEY", "%not a var%"))
        self.assertTrue(mask.env_value_looks_secret("ghp_" + "d4" * 12, "demo"))
        long_name = "a1b2c3d4e5f6g7h8i9j0k1l2m3n4o5p6"
        self.assertTrue(mask.env_value_looks_secret("API_KEY", "${" + long_name + "}"))
        self.assertEqual(mask.mask_text("Bearer ${" + long_name + "}"), "Bearer ***")
        for text, want in (
            ("--key=${" + long_name + "}", "--key=${***}"),
            ("{env:" + long_name + "}", "{env:***}"),
            ("$" + long_name, "$***"),
            ("%" + long_name + "%", "%***%"),
            ("${PATH}/bin and $HOME/x", "${PATH}/bin and $HOME/x"),
            ("${" + long_name + ":-fb}", "${***:-***}"),
            ("${" + long_name + "-fb}", "${***-***}"),
            ("{env:" + long_name + ":fb}", "{env:***:***}"),
            ("prefix$" + long_name, "prefix$***"),
            ("${VAR:-'demo}tail-value'}", "${VAR:-***}"),
            ("US$100 and $HOME", "US$100 and $HOME"),
        ):
            with self.subTest(text=text):
                self.assertEqual(mask.mask_text(text), want)
        self.assertTrue(mask.looks_like_credential("  " + long_name + "  "))
        self.assertEqual(mask.mask_name(" " + long_name + " "), "***")
        self.assertEqual(mask.mask_name("API_KEY"), "API_KEY")
        self.assertEqual(mask.mask_text('${V:-"a\\"b}demo-tail"}'), "${V:-***}")
        self.assertEqual(
            mask.mask_fallbacks("line1 ${V:-don't}\nline2 kept"), "line1 ${V:-***}\nline2 kept"
        )
        self.assertEqual(mask.mask_fallbacks("${V:-'a\n}demo-marker'} x"), "${V:-***} x")
        # a stray apostrophe never swallows the lines after it
        text = "a ${V:-don't} b\nkey 'c' stays\nlast"
        self.assertEqual(mask.mask_fallbacks(text), "a ${V:-***} b\nkey 'c' stays\nlast")
        self.assertFalse(mask.looks_like_credential("  API_KEY  "))
        for ref in ("${HOME}", "{env:TOKEN}", "%PATH%", "$USER"):
            with self.subTest(ref=ref):
                self.assertTrue(mask.is_env_ref(ref))
        self.assertFalse(mask.ENV_REF.match("${TOKEN}" + chr(10)))
        for ref in ("${DB_PASSWORD}", "{env:DB_PASSWORD}", "$DB_PASSWORD", "%DB_PASSWORD%"):
            with self.subTest(ref=ref):
                self.assertFalse(mask.env_value_looks_secret("DB_PASSWORD", ref))


if __name__ == "__main__":
    unittest.main()
