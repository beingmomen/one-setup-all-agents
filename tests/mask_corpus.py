"""Compatibility cases for the secret masking grammars in issue #5."""

REFERENCES = ("${TOKEN}", "{env:TOKEN}", "{{TOKEN}}", "{{$TOKEN}}", "$TOKEN", "%TOKEN%")

TEXT_CASES = (
    ("token=abc\" tail\"", "token=***"),
    ('curl "token=${TOKEN}" "next"', 'curl "token=${TOKEN}" "next"'),
    ('token="${TOKEN}"demo-suffix', 'token="***'),
    ('token="demo\\\r\nnext', 'token="***\r\nnext'),
    ('token="demo\\\"value" next', 'token="***" next'),
    ('Bearer "demo\\\"value" next', 'Bearer "***" next'),
    ("curl -H 'Cookie: sid=demo; part=2' https://demo.test", "curl -H 'Cookie: ***' https://demo.test"),
    ('Authorization: "Bearer ${TOKEN}" demo-suffix', 'Authorization: ***'),
    ("Authorization: Bearer ${TOKEN}", "Authorization: Bearer ${TOKEN}"),
    ("https://demo.test?api_key=demo&x=1", "https://demo.test?api_key=***&x=1"),
    ("https://demo.test?token={env:TOKEN}&x=1", "https://demo.test?token={env:TOKEN}&x=1"),
    (r"${NAME:-a\}demo}", "${NAME:-***}"),
    ("${NAME:-'a\n}demo'} next", "${NAME:-***} next"),
    ("${NAME:-don't}\nnext", "${NAME:-***}\nnext"),
    ("${NAME:-${OTHER}demo}", "${NAME:-***}"),
    ("${NAME:-demo", "${NAME:-***}"),
)

ARGV_CASES = (
    (["--api-key", "demo", "--mode", "test"], ["--api-key", "***", "--mode", "test"]),
    (["--token", "--other", "-123"], ["--token", "--other", "-123"]),
    (["--token", "-123"], ["--token", "***"]),
    (["-H", "Cookie: sid=demo"], ["-H", "Cookie: ***"]),
    (['--config={"z":1,"a":2}'], ['--config={"z":1,"a":2}']),
    (['  {"z":1,"a":2}  '], ['  {"z":1,"a":2}  ']),
    (['--config={"token":"demo","mode":"on"}'], ['--config={"mode": "on", "token": "***"}']),
    (['--token', '{"mode":1}'], ['--token', '***']),
    (['{"token":"demo","token":"${NAME}"}'], ['***']),
    (['{"env":{"PWD":"/demo"}}'], ['{"env":{"PWD":"/demo"}}']),
)

JSON_CASES = (
    ({"env": {"PWD": "/demo"}}, {"env": {"PWD": "/demo"}}),
    ({"pwd": "/demo"}, {"pwd": "***"}),
    ({"headers": {"Authorization": "Bearer ${TOKEN}"}}, {"headers": {"Authorization": "Bearer ${TOKEN}"}}),
    ({"env": {"API_TOKEN": "Token ${TOKEN}"}}, {"env": {"API_TOKEN": "***"}}),
    ({"args": ["--token", {"nested": 1}, "other"]}, {"args": ["--token", "***", "other"]}),
)

ENV_CASES = (
    (("PWD", "/demo"), False),
    (("API_TOKEN", ""), False),
    (("API_TOKEN", "demo"), True),
    (("MODE", "${MODE:-***}"), True),
    (("APP_CONFIG", '{"api_key":"demo"}'), True),
)
