"""Zero-additional-spend verification (R4 billing checks).

An adapter may raise `can_enforce_zero_spend` only when the tool is logged in
through a flat-rate subscription AND no API-key billing path can be reached
from the dispatched process. Everything else stays unverified with a reason.
"""
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from timetrace import billing, scheduler
from timetrace.adapters.codex import CodexAdapter

SYSTEM_CONFIGS = billing.CODEX_SYSTEM_CONFIGS

CLAUDE_OK = json.dumps({"loggedIn": True, "authMethod": "claude.ai", "apiProvider": "firstParty",
                        "subscriptionType": "team", "email": "someone@example.com"})


CLAUDE_SIGNED_OUT = json.dumps({"loggedIn": False, "authMethod": "none", "apiProvider": "firstParty"})


def runner(outputs):
    """Fake subprocess runner: maps the first two argv words to (code, stdout)."""
    calls = []

    def run(cmd, timeout):
        calls.append(list(cmd))
        code, out = outputs.get(" ".join(cmd[1:3]), (1, ""))
        return code, out
    run.calls = calls
    return run


class SanitizedEnvTest(unittest.TestCase):
    def test_drops_only_billing_keys_for_the_provider(self):
        env = {"PATH": "/bin", "ANTHROPIC_API_KEY": "k", "ANTHROPIC_AUTH_TOKEN": "t", "ANTHROPIC_BASE_URL": "u",
               "CLAUDE_CODE_USE_BEDROCK": "1", "OPENAI_API_KEY": "o", "HOME": "/h"}
        claude_env = billing.sanitized_env("claude", env)
        self.assertEqual(set(claude_env), {"PATH", "HOME", "OPENAI_API_KEY"})
        codex_env = billing.sanitized_env("codex", env)
        self.assertNotIn("OPENAI_API_KEY", codex_env)
        self.assertIn("ANTHROPIC_API_KEY", codex_env)
        self.assertEqual(env["ANTHROPIC_API_KEY"], "k", "input mapping is not mutated")

    def test_unknown_provider_drops_every_known_billing_key(self):
        env = {"ANTHROPIC_API_KEY": "k", "OPENAI_API_KEY": "o", "PATH": "/bin"}
        self.assertEqual(set(billing.sanitized_env("other", env)), {"PATH"})


class ClaudeVerificationTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.settings = os.path.join(self.tmp.name, "settings.json")

    def tearDown(self):
        self.tmp.cleanup()

    def verify(self, output=CLAUDE_OK, code=0, env=None, settings=None):
        if settings is not None:
            with open(self.settings, "w", encoding="utf-8") as fh:
                json.dump(settings, fh)
        run = runner({"auth status": (code, output)})
        return billing.verify_claude({"bin": "claude"}, run=run, env=env or {}, settings_path=self.settings, now=1000.0)

    def test_subscription_login_without_api_key_path_is_verified(self):
        verdict = self.verify()
        self.assertTrue(verdict.verified)
        self.assertEqual(verdict.reason, "")
        self.assertEqual(verdict.auth_method, "claude.ai/team")
        self.assertEqual(verdict.verified_at, 1000.0)
        self.assertEqual(verdict.provider, "claude")

    def test_api_key_in_environment_blocks_even_when_logged_in(self):
        for key in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "CLAUDE_CODE_USE_BEDROCK", "CLAUDE_CODE_USE_VERTEX"):
            with self.subTest(key=key):
                verdict = self.verify(env={key: "x"})
                self.assertFalse(verdict.verified)
                self.assertEqual(verdict.reason, "api_key_fallback_in_env:" + key)

    def test_api_key_helper_or_env_in_settings_blocks(self):
        self.assertEqual(self.verify(settings={"apiKeyHelper": "/bin/echo"}).reason, "api_key_helper_configured")
        self.assertEqual(self.verify(settings={"env": {"ANTHROPIC_API_KEY": "x"}}).reason,
                         "api_key_fallback_in_settings:ANTHROPIC_API_KEY")
        self.assertTrue(self.verify(settings={"model": "opus", "env": {"FOO": "1"}}).verified)

    def test_not_logged_in_or_api_key_login_is_unverified(self):
        self.assertEqual(self.verify(json.dumps({"loggedIn": False})).reason, "not_logged_in")
        api = json.dumps({"loggedIn": True, "authMethod": "apiKey", "apiProvider": "firstParty"})
        self.assertEqual(self.verify(api).reason, "auth_method_not_subscription:apiKey")
        third = json.dumps({"loggedIn": True, "authMethod": "claude.ai", "apiProvider": "bedrock", "subscriptionType": "max"})
        self.assertEqual(self.verify(third).reason, "api_provider_not_first_party:bedrock")
        no_plan = json.dumps({"loggedIn": True, "authMethod": "claude.ai", "apiProvider": "firstParty"})
        self.assertEqual(self.verify(no_plan).reason, "subscription_unknown")

    def test_cli_failure_or_garbage_is_unverified_not_an_exception(self):
        self.assertEqual(self.verify("", code=1).reason, "auth_status_unavailable:exit_1")
        self.assertEqual(self.verify("not json").reason, "auth_status_unparseable")

        def boom(cmd, timeout):
            raise OSError("missing binary")
        verdict = billing.verify_claude({"bin": "claude"}, run=boom, env={}, settings_path=self.settings, now=1.0)
        self.assertFalse(verdict.verified)
        self.assertTrue(verdict.reason.startswith("auth_status_unavailable:"))

    # `claude auth status` exits 1 when nobody is logged in and still prints its JSON on stdout. That one exact
    # answer is a classification; every other non-success exit stays "cannot verify" and can never verify.
    def test_signed_out_status_json_with_exit_one_is_not_logged_in(self):
        for out in (CLAUDE_SIGNED_OUT, json.dumps({"loggedIn": False}), CLAUDE_SIGNED_OUT + "\n"):
            with self.subTest(out=out):
                verdict = self.verify(out, code=1)
                self.assertFalse(verdict.verified)
                self.assertEqual(verdict.reason, "not_logged_in")

    def test_only_the_signed_out_answer_is_reclassified_everything_else_fails_closed(self):
        for code, out in (
            (1, ""), (1, "not json"), (1, "Error: something went wrong"),
            (1, json.dumps({"authMethod": "none"})),                       # no loggedIn
            (1, json.dumps({"loggedIn": "false"})), (1, json.dumps({"loggedIn": None})), (1, json.dumps({"loggedIn": 0})),
            (1, json.dumps([{"loggedIn": False}])), (1, json.dumps("loggedIn")),
            (1, CLAUDE_SIGNED_OUT + "\nwarning: stderr noise"),             # not a clean single answer
            (1, "warning: stderr noise\n" + CLAUDE_SIGNED_OUT),
            (1, CLAUDE_OK),                                                # looks fine, but the exit says otherwise
            (2, CLAUDE_SIGNED_OUT), (3, CLAUDE_SIGNED_OUT), (126, CLAUDE_SIGNED_OUT), (127, CLAUDE_SIGNED_OUT),
            (137, CLAUDE_SIGNED_OUT), (-9, CLAUDE_SIGNED_OUT), (255, CLAUDE_SIGNED_OUT),
        ):
            with self.subTest(code=code, out=out[:40]):
                verdict = self.verify(out, code=code)
                self.assertFalse(verdict.verified)
                self.assertEqual(verdict.reason, "auth_status_unavailable:exit_%d" % code)

    def test_no_non_success_exit_ever_verifies(self):
        for code in (1, 2, 3, 126, 127, 137, -9, 255):
            with self.subTest(code=code):
                verdict = self.verify(CLAUDE_OK, code=code)
                self.assertFalse(verdict.verified)
                self.assertEqual(verdict.reason, "auth_status_unavailable:exit_%d" % code)

    def test_signed_out_json_does_not_relax_the_billing_gate_when_an_api_key_path_exists(self):
        # the zero-spend checks that come first still win
        self.assertEqual(self.verify(CLAUDE_SIGNED_OUT, code=1, env={"ANTHROPIC_API_KEY": "x"}).reason,
                         "api_key_fallback_in_env:ANTHROPIC_API_KEY")
        self.assertEqual(self.verify(CLAUDE_SIGNED_OUT, code=1, settings={"apiKeyHelper": "/bin/echo"}).reason,
                         "api_key_helper_configured")

    def test_status_command_is_invoked_with_configured_binary(self):
        run = runner({"auth status": (0, CLAUDE_OK)})
        billing.verify_claude({"bin": "/opt/claude"}, run=run, env={}, settings_path=self.settings, now=1.0)
        self.assertEqual(run.calls, [["/opt/claude", "auth", "status"]])


class CodexVerificationTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.auth = os.path.join(self.tmp.name, "auth.json")

    def tearDown(self):
        self.tmp.cleanup()

    def verify(self, output="Logged in using ChatGPT\n", code=0, env=None, auth=None):
        if auth is not None:
            with open(self.auth, "w", encoding="utf-8") as fh:
                json.dump(auth, fh)
        run = runner({"login status": (code, output)})
        return billing.verify_codex({"bin": "codex"}, run=run, env=env or {}, auth_path=self.auth, now=2000.0)

    def test_chatgpt_login_without_api_key_is_verified(self):
        verdict = self.verify(auth={"auth_mode": "chatgpt", "OPENAI_API_KEY": None, "tokens": {}})
        self.assertTrue(verdict.verified)
        self.assertEqual(verdict.auth_method, "chatgpt")
        self.assertEqual(verdict.provider, "codex")
        self.assertEqual(verdict.verified_at, 2000.0)

    def test_api_key_login_or_key_in_auth_file_blocks(self):
        self.assertEqual(self.verify("Logged in using an API key\n").reason, "auth_method_not_subscription:api_key")
        self.assertEqual(self.verify(auth={"auth_mode": "chatgpt", "OPENAI_API_KEY": "sk-live"}).reason,
                         "api_key_fallback_in_auth_file")
        self.assertEqual(self.verify(auth={"auth_mode": "apikey"}).reason, "auth_method_not_subscription:apikey")

    def test_environment_key_blocks(self):
        self.assertEqual(self.verify(env={"OPENAI_API_KEY": "x"}).reason, "api_key_fallback_in_env:OPENAI_API_KEY")

    def test_not_logged_in_and_cli_failure(self):
        self.assertEqual(self.verify("Not logged in\n", code=1).reason, "not_logged_in")
        self.assertEqual(self.verify("something else", code=0).reason, "auth_status_unparseable")

    def test_nonzero_exit_never_trusts_the_success_phrase(self):
        # Only exit 0 may verify, whatever the text says (mirrors the Claude rule).
        for code in (1, 2, 126, 127, 137, -9, 255):
            verdict = self.verify("Logged in using ChatGPT\n", code=code,
                                  auth={"auth_mode": "chatgpt", "OPENAI_API_KEY": None})
            self.assertFalse(verdict.verified, "exit %d verified" % code)
            self.assertNotEqual(verdict.reason, "", "exit %d has no reason" % code)

    def test_other_nonzero_exits_are_status_unavailable_not_logged_out(self):
        # Only an explicit "Not logged in" may claim a signed-out tool; any other failing exit, including one that
        # prints a contradictory success phrase, cannot say "log in again".
        for code in (1, 2, 126, 127, 137, -9, 255):
            for output in ("Logged in using ChatGPT\n", "boom\n", ""):
                verdict = self.verify(output, code=code, auth={"auth_mode": "chatgpt", "OPENAI_API_KEY": None})
                self.assertFalse(verdict.verified)
                self.assertEqual(verdict.reason, "auth_status_unavailable:exit_%d" % code, (code, output))

    def test_explicit_not_logged_in_keeps_the_signed_out_reason(self):
        self.assertEqual(self.verify("Not logged in\n", code=1).reason, "not_logged_in")

    def test_nonzero_exit_keeps_the_api_key_refusal(self):
        verdict = self.verify("Logged in using an API key\n", code=1)
        self.assertFalse(verdict.verified)
        self.assertEqual(verdict.reason, "auth_method_not_subscription:api_key")


class CodexRerouteTest(unittest.TestCase):
    """`codex login status` says "Logged in using ChatGPT" whatever config.toml says. What reroutes and what does not
    was observed with codex-cli 0.180.0-alpha.5.1 against a local server (fake login, no external network)."""
    GATEWAY = '"http://127.0.0.1:3425/v1"'
    TABLE = '[model_providers.magpie]\nname = "magpie"\nbase_url = %s\nwire_api = "responses"\n' % GATEWAY

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name) / "codex"
        self.home.mkdir()
        (self.home / "auth.json").write_text('{"auth_mode": "chatgpt", "OPENAI_API_KEY": null}')
        self.system = [Path(self.tmp.name) / name for name in ("system.toml", "managed.toml")]
        patcher = patch.object(billing, "CODEX_SYSTEM_CONFIGS", tuple(self.system))
        patcher.start()
        self.addCleanup(patcher.stop)

    def reason(self, config=None, extra_args=(), name="config.toml"):
        if config is not None:
            (self.home / name).write_text(config, encoding="utf-8")
        run = runner({"login status": (0, "Logged in using ChatGPT\n")})
        verdict = billing.verify_codex({"bin": "codex", "extra_args": list(extra_args)}, run=run, env={},
                                       auth_path=str(self.home / "auth.json"), now=2000.0)
        self.assertEqual(verdict.verified, verdict.reason == "")
        # A refusal needs no status command; a verified login always has one.
        self.assertEqual(len(run.calls), 1 if verdict.verified else 0)
        return verdict.reason

    def test_a_login_changed_while_the_status_command_runs_blocks(self):
        for auth, reason in (({"auth_mode": "apikey", "OPENAI_API_KEY": "k"}, "auth_method_not_subscription:apikey"),
                             ({"auth_mode": "chatgpt", "OPENAI_API_KEY": "k"}, "api_key_fallback_in_auth_file")):
            with self.subTest(reason=reason):
                (self.home / "auth.json").write_text('{"auth_mode": "chatgpt", "OPENAI_API_KEY": null}')

                def run(cmd, timeout):
                    (self.home / "auth.json").write_text(json.dumps(auth))
                    return 0, "Logged in using ChatGPT\n"
                verdict = billing.verify_codex({"bin": "codex"}, run=run, env={},
                                               auth_path=str(self.home / "auth.json"), now=1.0)
                self.assertEqual((verdict.verified, verdict.reason), (False, reason))

    def test_other_endpoint_or_provider_blocks(self):
        cases = (
            ("openai_base_url = %s\n" % self.GATEWAY, "openai_base_url"),
            ('"openai_base_url" = %s\n' % self.GATEWAY, "openai_base_url"),
            ("chatgpt_base_url = %s\n" % self.GATEWAY, "chatgpt_base_url"),
            ('model = "gpt-6.1-sol"\nmodel_provider = "magpie"  # gateway\n' + self.TABLE, "model_provider"),
            ('profile = "m"\n[profiles.m]\nmodel_provider = "magpie"\n' + self.TABLE, "model_provider"),
        )
        for config, key in cases:
            with self.subTest(config=config):
                self.assertEqual(self.reason(config), "codex_config_reroute:" + key)

    def test_configuration_that_does_not_reroute_stays_verified(self):
        cases = ("", 'model = "gpt-6.1-sol"\n[projects."/work"]\ntrust_level = "trusted"\n', self.TABLE,
                 'model_provider = "openai"  # default\n' + self.TABLE,
                 "# openai_base_url = %s\n" % self.GATEWAY)
        for config in cases:
            with self.subTest(config=config):
                self.assertEqual(self.reason(config), "")

    def test_harmless_mentions_are_told_apart(self):
        for config in ('openai_base_url = ""\n', 'chatgpt_base_url = "https://chatgpt.com/backend-api/"\n',
                       'developer_instructions = """\nnever set\nopenai_base_url = "x"\n"""\n',
                       '[mcp_servers.x.env]\nopenai_base_url = "x"\n',
                       '"model_provider" = "openai"\n', 'model = "x" # openai_base_url\n',
                       '[profiles.m]\nmodel_provider = "magpie"\n',
                       'profile = "safe"\n[profiles.safe]\nmodel_provider = "openai"\n'
                       '[profiles.other]\nmodel_provider = "magpie"\n'):
            with self.subTest(config=config):
                self.assertEqual(self.reason(config), "")
        self.assertEqual(self.reason('"openai\\u005fbase_url" = %s\n' % self.GATEWAY),
                         "codex_config_reroute:openai_base_url")
        self.assertEqual(self.reason('profiles = {m = {"model\\u005fprovider" = "magpie"}}\nprofile = "m"\n'),
                         "codex_config_reroute:model_provider")

    def test_only_the_official_chatgpt_address_is_the_default(self):
        for value in ("http://chatgpt.com/backend-api/", "https://chatgpt.com.example.invalid/", "https://u@chatgpt.com/",
                      "https://chatgpt.com@example.invalid/", "https://[", 1):
            with self.subTest(value=value):
                self.assertEqual(self.reason("chatgpt_base_url = %s\n" % json.dumps(value)),
                                 "codex_config_reroute:chatgpt_base_url")

    def test_without_a_parser_a_configuration_is_not_verified(self):
        with patch.object(billing, "tomllib", None):
            self.assertEqual(self.reason(), "")  # nothing to read
            self.assertEqual(self.reason('model = "gpt-6.1-sol"\n'), "codex_config_unreadable")

    def test_unreadable_configuration_is_not_verified(self):
        (self.home / "config.toml").write_bytes(b"\xff\xfe")
        self.assertEqual(self.reason(), "codex_config_unreadable")
        (self.home / "config.toml").unlink()
        (self.home / "config.toml").mkdir()
        self.assertEqual(self.reason(), "codex_config_unreadable")

    def test_malformed_configuration_is_not_verified(self):
        for config in ("model = \n", "x = " + "[" * 5000 + "]" * 5000):
            with self.subTest(config=config[:20]):
                self.assertEqual(self.reason(config), "codex_config_unreadable")

    def test_an_unreadable_auth_file_is_a_reason_not_an_exception(self):
        with patch.object(Path, "read_text", side_effect=PermissionError):
            self.assertEqual(self.reason(), "auth_file_unreadable")

    def test_a_relative_codex_home_is_not_verified(self):
        # Codex would resolve it in the task's directory, where another config.toml may be.
        run = runner({"login status": (0, "Logged in using ChatGPT\n")})
        verdict = billing.verify_codex({"bin": "codex"}, run=run, env={"CODEX_HOME": "relative"}, now=1.0)
        self.assertEqual((verdict.verified, verdict.reason, run.calls), (False, "codex_config_unreadable", []))

    def test_a_reroute_written_while_the_status_command_runs_blocks(self):
        def run(cmd, timeout):
            (self.home / "config.toml").write_text("openai_base_url = %s\n" % self.GATEWAY)
            return 0, "Logged in using ChatGPT\n"
        verdict = billing.verify_codex({"bin": "codex"}, run=run, env={}, auth_path=str(self.home / "auth.json"), now=1.0)
        self.assertEqual((verdict.verified, verdict.reason), (False, "codex_config_reroute:openai_base_url"))

    def test_system_configuration_is_read_too(self):
        self.assertEqual([str(path) for path in SYSTEM_CONFIGS],
                         ["/etc/codex/config.toml", "/etc/codex/managed_config.toml"])
        for path in self.system:
            with self.subTest(path=path.name):
                path.write_text("openai_base_url = %s\n" % self.GATEWAY)
                self.assertEqual(self.reason('model = "gpt-6.1-sol"\n'), "codex_config_reroute:openai_base_url")
                path.unlink()

    def test_extra_arguments_that_reroute_block(self):
        for args in (["-c", "openai_base_url=" + self.GATEWAY], ["-copenai_base_url=x"], ["--config=model_provider=x"],
                     ["--config", "chatgpt_base_url=x"], ["--oss"], ["-p"], ["-p", "../elsewhere"],
                     ["--remote", "ws://127.0.0.1:9"], ["--remote=ws://127.0.0.1:9"], ["--cloud"],
                     ["-c", 'model_provider="openai"', "-c", 'model_provider="magpie"'], ["-c", "profile=m"],
                     ["-c", 'profiles.m.model_provider="magpie"'], ["-c", '"model\\u005fprovider"="magpie"']):
            with self.subTest(args=args):
                self.assertEqual(self.reason(extra_args=args), "codex_args_reroute")
        for args in (["-c", 'model_reasoning_effort="high"', "--ignore-rules"], ["-c", 'model_provider="openai"'],
                     ["-c", "model_provider=openai"], ["-c", 'model_providers.magpie.name="magpie"'],
                     ["-c", 'developer_instructions="never set openai_base_url=x"']):
            with self.subTest(args=args):
                self.assertEqual(self.reason(extra_args=args), "")

    def test_a_selected_profile_file_is_read(self):
        self.reason("openai_base_url = %s\n" % self.GATEWAY, name="gateway.config.toml")
        self.reason('model_reasoning_effort = "high"\n', name="deep.config.toml")
        self.assertEqual(self.reason(), "")  # not selected
        for args in (["-p", "gateway"], ["-pgateway"], ["--profile", "gateway"], ["--profile=gateway"]):
            with self.subTest(args=args):
                self.assertEqual(self.reason(extra_args=args), "codex_config_reroute:openai_base_url")
        self.assertEqual(self.reason(extra_args=["-p", "deep"]), "")
        # An older Codex reads the name as a table of config.toml.
        self.assertEqual(self.reason('[profiles.deep]\nmodel_provider = "magpie"\n', extra_args=["-p", "deep"]),
                         "codex_config_reroute:model_provider")

    def test_the_log_names_the_setting_and_never_its_value(self):
        verdict = billing.BillingVerdict("codex", False, "codex_config_reroute:openai_base_url", "chatgpt", 1.0)
        self.assertEqual(billing.log_summary(verdict), "codex_config_reroute:openai_base_url")
        odd = billing.BillingVerdict("codex", False, "codex_config_reroute:http://user:pw@host", "chatgpt", 1.0)
        self.assertEqual(billing.log_summary(odd), "codex_config_reroute")

    def verifier(self):
        run = runner({"login status": (0, "Logged in using ChatGPT\n")})
        return billing.BillingVerifier(lambda now: billing.verify_codex(
            {"bin": "codex"}, run=run, env={}, auth_path=str(self.home / "auth.json"), now=now))

    def test_a_reroute_added_later_ends_the_verified_answer(self):
        verifier = self.verifier()
        self.assertTrue(verifier.verdict(force=True).verified)
        (self.home / "config.toml").write_text("openai_base_url = %s\n" % self.GATEWAY)
        with billing.reuse_recent_answer():
            self.assertFalse(verifier.verdict(force=True).verified)
        self.assertFalse(verifier.verdict().verified)

    def test_the_local_queue_checks_again_where_the_tool_starts(self):
        # The answer cached for capabilities() is up to five minutes old; the start boundary must not stand on it.
        adapter = CodexAdapter({"bin": "codex"}, billing=self.verifier())
        authority = scheduler._start_authority(None, adapter, False, 1)
        with patch.object(scheduler, "_prerequisite_problem", return_value=""):
            self.assertEqual(authority(), "")
            (self.home / "config.toml").write_text("openai_base_url = %s\n" % self.GATEWAY)
            self.assertEqual(authority(), "billing_unverified")


class VerifierCacheTest(unittest.TestCase):
    def test_caches_within_ttl_and_reverifies_after(self):
        clock = [100.0]
        calls = []

        def check(now):
            calls.append(now)
            return billing.BillingVerdict(provider="claude", verified=True, reason="", auth_method="claude.ai/team", verified_at=now)
        verifier = billing.BillingVerifier(check, ttl_seconds=60, clock=lambda: clock[0])
        self.assertTrue(verifier.verdict().verified)
        self.assertTrue(verifier.verdict().verified)
        self.assertEqual(calls, [100.0])
        clock[0] = 161.0
        verifier.verdict()
        self.assertEqual(calls, [100.0, 161.0])
        verifier.verdict(force=True)
        self.assertEqual(len(calls), 3)

    def test_static_verdict_is_for_tests_and_management_mode(self):
        self.assertFalse(billing.StaticBilling(False, "management_only").verdict().verified)
        self.assertEqual(billing.StaticBilling(False, "management_only").verdict().reason, "management_only")
        self.assertTrue(billing.StaticBilling(True).verdict().verified)


if __name__ == "__main__":
    unittest.main()
