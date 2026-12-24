"""The pure rules of `resolve`: actions per state, selectors, and what `promote` takes over."""

import unittest
from dataclasses import replace

import _bootstrap  # noqa: F401  (adds src/ to sys.path)
from one_setup_all_agents.drift import resolve
from one_setup_all_agents.drift.model import Record, State, item_id
from one_setup_all_agents.drift.resolve import (
    Choice,
    Finding,
    Refused,
    SelectorError,
    choices_for,
    common_choices,
    differs,
    limits_of,
    promoted,
    select,
    why_no_choice,
    with_references,
)
from one_setup_all_agents.model import HeaderRef, ItemRef, Kind, McpServer

HTTP = frozenset({"url", "headers", "enabled"})
STDIO = frozenset({"command", "args", "env", "env_vars", "enabled"})
SHARED = McpServer(name="demo", command="old", args=("1",), env_vars=("A", "B"))
TURNED = replace(SHARED, env_vars=("B", "A"))


def record(kind=Kind.MCP, state=State.DIFFERENT, owned=True, key="demo", **more) -> Record:
    return Record("one", kind, ItemRef("one", kind, key), state, owned=owned, **more)


class ActionTests(unittest.TestCase):
    def test_the_matrix(self):
        cases = {
            (State.LOCAL_ONLY, True): (Choice.APPLY_SHARED, Choice.IMPORT),
            (State.LOCAL_ONLY, False): (Choice.DELETE_LOCAL, Choice.IMPORT),
            (State.SHARED_ONLY, True): (Choice.INSTALL, Choice.REMOVE_SHARED),
            (State.SHARED_ONLY, False): (Choice.INSTALL, Choice.REMOVE_SHARED),
            (State.DIFFERENT, True): (Choice.APPLY_SHARED, Choice.PROMOTE, Choice.REMOVE_SHARED),
            (State.DIFFERENT, False): (Choice.APPLY_SHARED, Choice.PROMOTE, Choice.REMOVE_SHARED),
            (State.UNREADABLE, None): (),
        }
        for (state, owned), expected in cases.items():
            with self.subTest(state=state, owned=owned):
                self.assertEqual(choices_for(record(state=state, owned=owned)), expected)

    def test_words_agree_with_the_number_of_tools(self):
        one = resolve.about_tools(resolve.SAME_ENTRY_LOSE, ["One"], path="p")
        self.assertEqual(one, "One reads the same folder p, so it loses this skill too.")
        two = resolve.about_tools(resolve.SAME_ENTRY_GET, ["One", "Two"], path="p")
        self.assertEqual(two, "One, Two read the same folder p, so they get this skill too.")
        wanted = resolve.about_tools(resolve.SKILL_WANTED, ["One", "Two"], path="p")
        self.assertIn("gives it to them", wanted)

    def test_the_actions_of_skills(self):
        offered = {
            (State.LOCAL_ONLY, False): (Choice.IMPORT, Choice.DELETE_LOCAL),
            (State.LOCAL_ONLY, True): (Choice.IMPORT, Choice.DELETE_LOCAL),
            (State.SHARED_ONLY, False): (Choice.INSTALL,),
            (State.SHARED_ONLY, True): (Choice.INSTALL,),
            (State.DIFFERENT, True): (Choice.APPLY_SHARED,),
            (State.DIFFERENT, False): (),
            (State.UNREADABLE, None): (),
        }
        for (state, owned), expected in offered.items():
            with self.subTest(state=state, owned=owned):
                row = record(Kind.SKILLS, state, owned=owned)
                self.assertEqual(choices_for(row), expected)
        row = record(Kind.SKILLS, State.DIFFERENT, owned=False)
        self.assertIn("demo-path was not made by all-agents", why_no_choice(row, "demo-path")[0])

    def test_the_actions_of_instructions(self):
        offered = {
            State.LOCAL_ONLY: (Choice.IMPORT,),
            State.SHARED_ONLY: (Choice.APPLY_SHARED,),
            State.DIFFERENT: (Choice.APPLY_SHARED, Choice.PROMOTE),
        }
        for state in State:
            for owned in (False, True):  # nothing is deleted, also not what all-agents wrote
                row = record(Kind.INSTRUCTIONS, state, owned=owned)
                self.assertEqual(choices_for(row), offered.get(state, ()))
        row = record(Kind.INSTRUCTIONS, State.UNREADABLE, blockers=("demo reason",))
        self.assertEqual(why_no_choice(row)[0], "demo reason")
        self.assertEqual(len(why_no_choice(row)), 2)

    def test_an_item_that_cannot_be_read_says_why(self):
        row = record(state=State.UNREADABLE, owned=None, blockers=("demo reason",))
        self.assertEqual(why_no_choice(row)[0], "demo reason")
        self.assertEqual(len(why_no_choice(row)), 2)

    def test_only_what_every_item_can_do_is_common(self):
        both = Finding(record(), (Choice.APPLY_SHARED, Choice.PROMOTE))
        one = Finding(record(), (Choice.APPLY_SHARED, Choice.REMOVE_SHARED))
        self.assertEqual(common_choices([both, one]), [Choice.APPLY_SHARED])
        self.assertEqual(common_choices([both, Finding(record())]), [])


class SelectorTests(unittest.TestCase):
    def setUp(self) -> None:
        self.server = ItemRef("one", Kind.MCP, "demo")
        self.skill = ItemRef("one", Kind.SKILLS, "demo")
        self.other = ItemRef("one", Kind.MCP, "other")

    def test_by_id_and_by_exact_name_without_repeats(self):
        refs = [self.server, self.skill, self.other]
        self.assertEqual(
            select([item_id(self.skill), "other", item_id(self.other)], refs),
            [self.skill, self.other],
        )

    def test_unknown(self):
        for text in ("Other", "oth", "", "nothing"):
            with self.subTest(text=text), self.assertRaisesRegex(SelectorError, "unknown item"):
                select([text], [self.other])

    def test_a_name_of_two_items(self):
        with self.assertRaisesRegex(SelectorError, "more than one item") as raised:
            select(["demo"], [self.server, self.skill])
        self.assertIn(item_id(self.server), str(raised.exception))

    def test_a_name_that_is_the_id_of_another_item(self):
        trap = ItemRef("one", Kind.MCP, item_id(self.other))
        with self.assertRaisesRegex(SelectorError, "more than one item"):
            select([item_id(self.other)], [self.other, trap])

    def test_a_secret_is_not_repeated(self):
        token = "ghp_" + "Ab1" * 12
        with self.assertRaises(SelectorError) as raised:
            select([token], [self.other])
        self.assertNotIn(token, str(raised.exception))


class PromoteTests(unittest.TestCase):
    def take(self, local: McpServer, shared=SHARED, stdio=STDIO, http=HTTP) -> McpServer:
        def stored(server):
            return http if server.url else stdio

        def normalize(server):  # the tool gives back what it stores, and defaults for the rest
            empty = McpServer(name=server.name)
            lost = [f for f in McpServer.__dataclass_fields__ if f not in {*stored(server), "name"}]
            return replace(server, **{f: getattr(empty, f) for f in lost})

        return promoted(shared, local, stored, normalize)

    def test_only_changed_fields_are_taken(self):
        shared = replace(SHARED, cwd="/demo", startup_timeout_sec=5, auth="none")
        got = self.take(replace(SHARED, command="new"), shared)
        self.assertEqual(got, replace(shared, command="new"))

    def test_an_order_that_means_nothing_keeps_the_shared_one(self):
        self.assertEqual(self.take(replace(TURNED, command="new")), replace(SHARED, command="new"))

    def test_an_order_that_is_the_only_difference_is_taken(self):
        self.assertEqual(self.take(TURNED), TURNED)

    def test_the_order_of_arguments_always_counts(self):
        shared = replace(SHARED, args=("1", "2"))
        local = replace(shared, command="new", args=("2", "1"))
        self.assertEqual(self.take(local, shared).args, ("2", "1"))

    def test_on_and_off_is_not_promoted(self):
        with self.assertRaisesRegex(Refused, "turned off"):
            self.take(replace(SHARED, command="new", enabled=False))

    def test_a_tool_that_does_not_say_what_it_stores(self):
        with self.assertRaisesRegex(Refused, "does not know"):
            self.take(replace(SHARED, command="new"), stdio=frozenset())

    def test_a_tool_that_cannot_hold_the_server(self):
        with self.assertRaisesRegex(Refused, "cannot hold"):
            promoted(SHARED, SHARED, lambda _s: STDIO, lambda _s: None)

    def test_another_transport_drops_what_the_tool_knew(self):
        remote = McpServer(name="demo", url="https://example.test/mcp")
        self.assertEqual(self.take(remote), remote)
        shared = replace(remote, headers=(HeaderRef("X-Demo", "DEMO"),))
        self.assertEqual(self.take(SHARED, shared), SHARED)

    def test_another_transport_with_a_field_the_tool_never_had(self):
        remote = McpServer(name="demo", url="https://example.test/mcp")
        cases = (
            (remote, replace(SHARED, cwd="/demo"), "cwd"),
            (SHARED, replace(remote, auth="oauth"), "auth"),
        )
        for local, shared, name in cases:
            with self.subTest(name=name), self.assertRaisesRegex(Refused, name):
                self.take(local, shared)
        headers = replace(remote, headers=(HeaderRef("X-Demo", "DEMO"),))
        with self.assertRaisesRegex(Refused, "headers"):
            self.take(SHARED, headers, http=HTTP - {"headers"})

    def test_a_variable_by_value_and_by_name(self):
        """The tool has the value; the shared config passes the name, which this tool cannot hold."""
        shared = McpServer(name="demo", command="old", env_vars=("A",))
        local = McpServer(name="demo", command="old", env=(("A", "1"),))
        with self.assertRaises(Refused):
            self.take(local, shared, stdio=STDIO - {"env_vars"})


class VariantTests(unittest.TestCase):
    def test_order_is_no_other_version_and_arguments_are(self):
        self.assertFalse(differs(SHARED, TURNED))
        self.assertTrue(differs(SHARED, replace(SHARED, args=("2",))))

    def test_a_version_the_tool_cannot_hold_is_another_one(self):
        self.assertTrue(differs(None, SHARED))


class LimitTests(unittest.TestCase):
    def test_what_may_limit_a_server(self):
        names = ["enabled_tools", "disabledTools", "tools.run.approval_mode", "oauth.scope"]
        other = ["startup_timeout_ms", "tool_timeout_sec", "headersHelper", "oauth.clientId"]
        self.assertEqual(limits_of([*names, *other]), names)

    def test_a_setting_that_gives_a_right_is_no_limit(self):
        grants = ["autoApprove", "auto_approve", "alwaysAllow", "always_allow.demo",
                  "autoApprovedTools", "skipPermissions", "bypass_sandbox"]
        self.assertEqual(limits_of(grants), [])
        limits = ["autoApprove.denied", "tools.autoApprove", "allow_all_except"]
        self.assertEqual(limits_of(limits), limits)

    def test_a_limit_that_is_off(self):
        off = ["disabled", "sandbox", "read_only", "readOnly", "demo.restricted", "block",
               "blocked", "exclude", "excluded", "blacklist", "blacklisted"]
        self.assertEqual(limits_of(off, off), [])
        self.assertEqual(limits_of(off), off)
        limits = ["tools.demo", "tools.sandbox", "disabled.demo", "allowed", "enabledTools"]
        self.assertEqual(limits_of(limits, limits), limits)

    def test_a_name_that_says_it_blocks_or_excludes(self):
        limits = [
            "blocked_hosts", "blockedCommands", "blocklist", "block_list", "blockLists", "blocklists",
            "excluded_commands", "exclude", "excludes", "exclusions", "hosts_blocked",
            "hostsBlocked", "HOSTS_BLOCKED", "isBlocked", "demo.excludePaths", "blacklist",
            "black_list", "blacklistedHosts", "whitelist", "white_list",
        ]
        self.assertEqual(limits_of(limits), limits)
        other = [
            "unblock", "unblocked_hosts", "autoUnblock", "blocks_per_page", "blocksize",
            "blocking", "excluding_nothing",
        ]
        self.assertEqual(limits_of(other), [])

    def test_a_list_of_what_is_forbidden_counts_only_when_it_is_filled(self):
        words = ["disabled", "deny", "denied", "disallow", "disallowed", "block", "blocked",
                 "exclude", "excluded", "excludes", "exclusion", "exclusions", "blacklist",
                 "blacklisted", "black_list"]
        forbidding = []
        for word in words:
            title = word[0].upper() + word[1:]
            forbidding += [word, word.upper(), f"demo.{word}", f"{word}_hosts", f"{word}Hosts",
                           f"{word}list", f"{word}tools", f"hosts_{word}", f"hosts{title}",
                           f"tool_paths_{word}"]
        for name in forbidding:
            with self.subTest(name=name):
                self.assertEqual(limits_of([name]), [name], "filled")
                self.assertEqual(limits_of([name], empty=[name]), [], "empty")
        for name in ("whitelist", "white_list", "hostWhitelist", "allowlist", "enabled_tools"):
            with self.subTest(name=name):
                self.assertEqual(limits_of([name], empty=[name]), [name])

    def test_a_list_that_is_empty(self):
        empty = ["disabledTools", "disabled_tools", "deny", "demo.deniedCommands",
                 "excludeTools", "disallowedTools", "denylist"]
        self.assertEqual(limits_of(empty, empty=empty), [])
        self.assertEqual(limits_of(empty), empty)
        limits = ["enabled_tools", "allowedTools", "tools", "tools.deny_by_default", "disabled.demo",
                  "scopes", "tools.disabled", "permissions.deny", "enabled_for_deny"]
        self.assertEqual(limits_of(limits, empty=limits), limits)


class ReferenceTests(unittest.TestCase):
    def test_a_reference_in_the_way_of_a_tool(self):
        for text in ("a/${DEMO}", "a {env:DEMO}", "{file:~/demo}"):
            for field, new in (
                ("command", McpServer(name="demo", command=text)),
                ("args", McpServer(name="demo", command="x", args=("1", text))),
                ("cwd", McpServer(name="demo", command="x", cwd=text)),
                ("env.DEMO", McpServer(name="demo", command="x", env=(("DEMO", text),))),
                ("url", McpServer(name="demo", url=f"https://example.test/{text}")),
            ):
                with self.subTest(text=text, field=field):
                    self.assertEqual(with_references(new, None), [field])
                    self.assertEqual(with_references(new, new), [], "it was there before")

    def test_what_is_no_reference(self):
        server = McpServer(name="demo", command="x", args=("$HOME", "{}", "{a:b}", "100%"))
        self.assertEqual(with_references(server, None), [])

    def test_a_new_one_beside_an_old_one(self):
        old = McpServer(name="demo", command="x", args=("${OLD}",))
        self.assertEqual(with_references(replace(old, args=("${OLD}", "new")), old), [])
        self.assertEqual(with_references(replace(old, args=("${OLD}", "${NEW}")), old), ["args"])


if __name__ == "__main__":
    unittest.main()
