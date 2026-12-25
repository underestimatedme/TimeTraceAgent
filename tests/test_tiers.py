import base64
import json
import tempfile
import unittest
from pathlib import Path

from timetrace import tiers


def jwt_with(claims):
    seg = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=")
    return "hdr." + seg + ".sig"


class TierTest(unittest.TestCase):
    def test_codex_plan_from_id_token(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "auth.json"
            p.write_text(json.dumps({"tokens": {"id_token": jwt_with({"https://api.openai.com/auth": {"chatgpt_plan_type": "Plus"}})}}))
            self.assertEqual(tiers.codex_plan_tier(p), "plus")

    def test_codex_missing_or_malformed_is_none(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertIsNone(tiers.codex_plan_tier(Path(d) / "missing.json"))
            p = Path(d) / "auth.json"
            p.write_text(json.dumps({"tokens": {"id_token": "not-a-jwt"}}))
            self.assertIsNone(tiers.codex_plan_tier(p))
            p.write_text("{not json")
            self.assertIsNone(tiers.codex_plan_tier(p))


class AccountKeyTest(unittest.TestCase):
    def test_codex_account_key_is_an_opaque_digest(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "auth.json"
            p.write_text(json.dumps({"tokens": {"account_id": "aece85c3-d92e-4f53"}}))
            key = tiers.codex_account_key(p)
            self.assertEqual(len(key), 8)
            self.assertNotIn("aece", key)
            self.assertEqual(key, tiers.codex_account_key(p))
            self.assertIsNone(tiers.codex_account_key(Path(d) / "none.json"))

    def test_claude_account_key_from_claude_json(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / ".claude.json"
            p.write_text(json.dumps({"oauthAccount": {"accountUuid": "u-1", "emailAddress": "a@b.c"}}))
            self.assertEqual(len(tiers.claude_account_key(p)), 8)
            other = Path(d) / "other.json"
            other.write_text(json.dumps({"oauthAccount": {"accountUuid": "u-2"}}))
            self.assertNotEqual(tiers.claude_account_key(p), tiers.claude_account_key(other))
