"""Codex's subscription tier and opaque account digests, from the tools' own local files.

Only the tier string and digests leave this module. Codex's ID token is parsed for one claim
and discarded; nothing here logs, returns, or raises with credential material. Claude Code's
login (credentials file, Keychain item) is not read: its plan comes from `claude auth status`.
"""
import base64
import hashlib
import json
from pathlib import Path
from typing import Any, Dict, Optional


def _jwt_claims(token: str) -> Dict[str, Any]:
    parts = token.split(".")
    if len(parts) < 2:
        return {}
    payload = parts[1] + "=" * (-len(parts[1]) % 4)
    try:
        claims = json.loads(base64.urlsafe_b64decode(payload.encode("ascii")).decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return {}
    return claims if isinstance(claims, dict) else {}


def _parse(raw: Optional[str]) -> Dict[str, Any]:
    if not raw:
        return {}
    try:
        doc = json.loads(raw)
    except ValueError:
        return {}
    return doc if isinstance(doc, dict) else {}


def _load(path: Path) -> Dict[str, Any]:
    try:
        return _parse(Path(path).read_text(encoding="utf-8"))
    except OSError:
        return {}


def _clean(value: Any) -> Optional[str]:
    text = str(value or "").strip().lower()
    return text[:40] or None


def codex_plan_tier(auth_path: Path) -> Optional[str]:
    """`chatgpt_plan_type` from the ID token in ~/.codex/auth.json."""
    tokens = _load(auth_path).get("tokens") or {}
    claims = _jwt_claims(str(tokens.get("id_token") or "")) if isinstance(tokens, dict) else {}
    auth = claims.get("https://api.openai.com/auth") or {}
    return _clean(auth.get("chatgpt_plan_type")) if isinstance(auth, dict) else None


def _digest(value: Any, length: int = 8) -> Optional[str]:
    text = str(value or "").strip()
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:length] if text else None


def codex_account_key(auth_path: Path, digest_length: int = 8) -> Optional[str]:
    """Opaque 8-hex digest of the ChatGPT account the Codex login uses. Two
    computers on one account share a quota pool; different accounts do not."""
    tokens = _load(auth_path).get("tokens") or {}
    if not isinstance(tokens, dict):
        return None
    account = tokens.get("account_id")
    if not account:
        claims = _jwt_claims(str(tokens.get("id_token") or ""))
        auth = claims.get("https://api.openai.com/auth") or {}
        account = auth.get("chatgpt_account_id") if isinstance(auth, dict) else None
    return _digest(account, digest_length)


def claude_account_key(claude_json: Path, digest_length: int = 8) -> Optional[str]:
    """Opaque digest of the Claude account (`oauthAccount.accountUuid` in ~/.claude.json)."""
    account = _load(claude_json).get("oauthAccount") or {}
    return _digest(account.get("accountUuid"), digest_length) if isinstance(account, dict) else None

