"""The runner never reads Claude Code's login, and still knows the plan and the sign-in state.

Anthropic's Claude Code terms say developers may not collect, store or intermediate Claude.ai credentials, so the
credentials file and the Keychain item stay Claude Code's own: only `claude auth status` is asked."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from timetrace import billing, health
from timetrace.adapters.claude import ClaudeAdapter
from timetrace.billing import BillingVerifier, StaticBilling

STATUS = {"loggedIn": True, "authMethod": "claude.ai", "apiProvider": "firstParty", "subscriptionType": "max"}


class LoginUntouchedTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name)
        (self.home / ".claude").mkdir()
        self.login = self.home / ".claude" / ".credentials.json"
        self.login.write_text(json.dumps({"claudeAiOauth": {"accessToken": "sk-ant-secret", "subscriptionType": "pro"}}))
        self.commands = []

    def adapter(self, code=0, status=None, cfg=None):
        def run(command, timeout):
            self.commands.append(list(command))
            return code, json.dumps(STATUS if status is None else status)
        verifier = BillingVerifier(lambda now: billing.verify_claude(
            {}, run=run, env={}, settings_path=str(self.home / "none.json"), now=now))
        return ClaudeAdapter(dict({"claude_json_path": str(self.home / ".claude.json")}, **(cfg or {})), billing=verifier)

    def test_inventory_quota_and_health_never_open_the_login_or_the_network(self):
        opened = []
        real = Path.read_text

        def read_text(path, *args, **kwargs):
            opened.append(str(path))
            return real(path, *args, **kwargs)
        adapter = self.adapter()
        with patch.object(Path, "home", lambda: self.home), patch.object(Path, "read_text", read_text), \
                patch("subprocess.run", side_effect=AssertionError("no command but `claude auth status`")), \
                patch("urllib.request.OpenerDirector.open", side_effect=AssertionError("no network")):
            self.assertEqual(adapter.plan_tier(), "max")            # from auth status, not the file's "pro"
            self.assertFalse(adapter.capabilities()["can_read_quota"])
            self.assertIsNone(adapter.read_limits())
            adapter.quota_unavailable_reason()
            adapter.account_key()
            self.assertEqual(health.claude_login(adapter), "ok")
        self.assertNotIn(str(self.login), opened)
        self.assertEqual({tuple(c) for c in self.commands}, {("claude", "auth", "status")})

    def test_dispatch_and_resume_do_not_depend_on_reading_quota(self):
        for cfg in ({}, {"quota_probe": False}):
            caps = self.adapter(cfg=cfg).capabilities()
            self.assertTrue(caps["can_dispatch"] and caps["can_resume"] and caps["can_enforce_zero_spend"])

    def test_plan_is_unknown_unless_a_subscription_is_verified(self):
        self.assertIsNone(self.adapter(status=dict(STATUS, authMethod="console")).plan_tier())
        self.assertIsNone(self.adapter(1, {"loggedIn": False, "authMethod": "none"}).plan_tier())
        self.assertIsNone(ClaudeAdapter({}, billing=StaticBilling(True)).plan_tier())

    def test_signed_out_is_expired_only_when_an_account_had_signed_in(self):
        signed_out = {"loggedIn": False, "authMethod": "none", "apiProvider": "firstParty"}
        self.assertEqual(health.claude_login(self.adapter(1, signed_out)), "missing")
        (self.home / ".claude.json").write_text(json.dumps({"oauthAccount": {"accountUuid": "u-1"}}))
        self.assertEqual(health.claude_login(self.adapter(1, signed_out)), "expired")

    def test_says_where_quota_comes_from(self):
        self.assertIn("状态栏钩子", self.adapter().quota_unavailable_reason())
        self.assertIn("已关闭 Claude 余量嗅探", self.adapter(cfg={"quota_probe": False}).quota_unavailable_reason())


if __name__ == "__main__":
    unittest.main()
