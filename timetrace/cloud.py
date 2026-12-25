"""Small Valley HTTP client using only the Python standard library.

Transport rules: https only (plain http is accepted for loopback test
servers), certificate verification by the default SSL context, no redirects
(urllib would replay the Authorization header to the new location), a
timeout on every call and a bounded response size."""
import ipaddress
import json
import re
import threading
import time
from datetime import datetime, timezone
import uuid
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Callable, Dict, Optional

from timetrace import questions

MAX_RESPONSE_BYTES = 1024 * 1024
LOOPBACK_HOSTS = ("localhost",)


class CloudError(RuntimeError):
    """`code`: Valley's numeric envelope code. `reason`: a named refusal reason when Valley gave one (a non-numeric
    envelope code, or `code` / `reason_code` / `error_code` inside `data` or `details`), else ""."""

    def __init__(self, message: str, status: int = 0, code: int = 0, reason: str = "",
                 retry_after: Optional[int] = None):
        super().__init__(message)
        self.status = status
        self.code = code
        self.reason = reason
        # Whole seconds a refusal asked the caller to wait (Retry-After), when it said so.
        self.retry_after = retry_after


def _retry_after(headers) -> Optional[int]:
    """Valley sends Retry-After as whole seconds; an HTTP date or nonsense is ignored."""
    try:
        seconds = int(str(headers.get("Retry-After", "")).strip())
    except (AttributeError, ValueError):
        return None
    return min(seconds, 3600) if seconds >= 0 else None


class LoginExpired(CloudError):
    """Valley refused the refresh credential itself: the computer's pairing login expired, or the computer was unbound
    from the phone (Valley answers both the same way). Only `timetrace cloud login` brings it back. The credentials stay
    in the Keychain: the next login reuses their runner id."""


def refresh_refused(exc: Exception) -> bool:
    """A refresh Valley answered with its own 401 envelope (40100 for `/runner-auth/refresh`; 40101 / 40102 for the
    account refresh). No answer, a 5xx, or a 401 without Valley's envelope (a proxy, a captive portal) is not one."""
    return isinstance(exc, CloudError) and exc.status == 401 and 40100 <= exc.code <= 40199


class _RefuseRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise urllib.error.HTTPError(req.full_url, code, "redirect refused: %s" % msg, headers, fp)


def no_redirect_opener() -> Callable:
    """urlopen-compatible callable that treats any 3xx as an error."""
    return urllib.request.build_opener(_RefuseRedirect()).open


def read_bounded(stream: Any, limit: int = MAX_RESPONSE_BYTES) -> bytes:
    """At most `limit` bytes; anything longer is an error, not a truncation."""
    data = stream.read(limit + 1) if stream is not None else b""
    if len(data or b"") > limit:
        raise ValueError("response larger than %d bytes" % limit)
    return data or b""


def check_base_url(base_url: str) -> str:
    parts = urllib.parse.urlsplit(base_url or "")
    host = (parts.hostname or "").lower()
    if not host:
        raise ValueError("cloud_base_url must be an absolute https URL: %r" % base_url)
    if parts.scheme == "https":
        return base_url
    if parts.scheme == "http":
        try:
            loopback = ipaddress.ip_address(host).is_loopback
        except ValueError:
            loopback = host in LOOPBACK_HOSTS
        if loopback:
            return base_url
    raise ValueError("cloud_base_url must use https (plain http only for localhost): %r" % base_url)


def _segment(value: Any) -> str:
    return urllib.parse.quote(str(value), safe="")


class CloudClient:
    def __init__(self, base_url: str, opener: Optional[Callable] = None, timeout: int = 30,
                 device_id: str = ""):
        self.base_url = check_base_url(base_url).rstrip("/")
        self.opener = opener or no_redirect_opener()
        self.timeout = timeout
        self.device_id = device_id
        self.previous_runner_id = ""
        self._observation_lock = threading.Lock()
        self._observation_anchor = None
        self._last_observation = None

    def _observe_server_clock(self, response) -> None:
        # The authenticated lease response timestamps the server-side operation.
        # Anchor it at receipt and advance only by monotonic elapsed time; never
        # adjust the user's clock or rewrite timestamps already in the outbox.
        raw = response.get("server_now") if isinstance(response, dict) else None
        if not isinstance(raw, str):
            return
        try:
            raw = re.sub(r"\.(\d{1,9})(?=Z$|[+-]\d{2}:\d{2}$)",
                         lambda m: "." + m.group(1)[:6].ljust(6, "0"), raw)
            parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
            if parsed.tzinfo is None:
                return
            timestamp = parsed.timestamp()
        except (ValueError, TypeError, OverflowError):
            return
        with self._observation_lock:
            # Parallel claim/renew responses may arrive out of order.
            if self._observation_anchor is None or timestamp >= self._observation_anchor[0]:
                self._observation_anchor = (timestamp, time.monotonic())

    def observed_now(self) -> str:
        with self._observation_lock:
            if self._observation_anchor is None:
                # Older servers omit server_now; retain the previous behaviour.
                observed = datetime.now(timezone.utc)
            else:
                timestamp, started = self._observation_anchor
                value = timestamp + max(0.0, time.monotonic() - started)
                value = max(value, self._last_observation or value)
                self._last_observation = value
                observed = datetime.fromtimestamp(value, timezone.utc)
        return observed.isoformat(timespec="microseconds").replace("+00:00", "Z")

    def request(self, method: str, path: str, body: Optional[Dict[str, Any]] = None,
                token: Optional[str] = None, raw: Optional[bytes] = None,
                content_type: str = "application/json", timeout: Optional[int] = None) -> Any:
        payload = raw if raw is not None else (None if body is None else json.dumps(body).encode("utf-8"))
        request = urllib.request.Request(self.base_url + path, data=payload, method=method)
        request.add_header("Accept", "application/json")
        if payload is not None:
            request.add_header("Content-Type", content_type)
        if token:
            # Never replayed by urllib to a redirect target.
            request.add_unredirected_header("Authorization", "Bearer " + token)
        try:
            try:
                with self.opener(request, timeout=timeout or self.timeout) as response:
                    status, raw = response.status, read_bounded(response)
                    wait = None
            except urllib.error.HTTPError as exc:
                status, raw, wait = exc.code, read_bounded(exc), _retry_after(exc.headers)
        except ValueError as exc:
            raise CloudError("oversized Valley response") from exc
        if status == 204:
            return None
        if 300 <= status < 400:
            raise CloudError("Valley redirect refused", status=status)
        # A refusal that is not Valley's envelope (a proxy's 429 page) still
        # carries the wait its headers asked for.
        try:
            envelope = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise CloudError("invalid Valley response", status=status, retry_after=wait) from exc
        if not isinstance(envelope, dict):
            raise CloudError("invalid Valley response", status=status, retry_after=wait)
        if status >= 400 or envelope.get("code") != 0:
            raise CloudError(str(envelope.get("message") or "Valley request failed")[:300], status,
                             _int(envelope.get("code")), _reason(envelope), retry_after=wait)
        return envelope.get("data")

    def upload_job_file(self, token: str, job_id: str, name: str, data: bytes) -> Dict[str, Any]:
        """Uploads one file a run produced (multipart field `file`); Valley keeps
        it privately for the job's work item and answers with its id."""
        boundary = "timetrace-" + uuid.uuid4().hex
        filename = "".join(ch for ch in name if ch not in '"\\\r\n') or "file"
        head = ('--%s\r\nContent-Disposition: form-data; name="file"; filename="%s"\r\n'
                "Content-Type: application/octet-stream\r\n\r\n" % (boundary, filename)).encode("utf-8")
        tail = ("\r\n--%s--\r\n" % boundary).encode("ascii")
        return self.request("POST", "/runner/jobs/%s/files" % _segment(job_id), token=token,
                            raw=head + data + tail, content_type="multipart/form-data; boundary=" + boundary,
                            timeout=max(self.timeout, 120))

    def create_device_authorization(self, name: str, platform: str, version: str) -> Dict[str, Any]:
        return self.request("POST", "/device-authorizations", {
            "device_name": name, "platform": platform, "client_version": version,
            **({"device_id": self.device_id} if self.device_id else {}),
        })

    def poll_device_authorization(self, device_code: str) -> Dict[str, Any]:
        return self.request("POST", "/device-authorizations/token", {"device_code": device_code})

    def activate(self, device_code: str, activation_code: str) -> Dict[str, Any]:
        return self.request("POST", "/device-authorizations/activate", {
            "device_code": device_code, "activation_code": activation_code,
        })

    def create_phone_authorization(self, name: str, platform: str, version: str,
                                   previous_device_code: str = "") -> Dict[str, Any]:
        value = self.request("POST", "/iphone/device-authorizations", {
            "device_name": name, "platform": platform, "client_version": version,
            "previous_device_code": previous_device_code,
            **({"device_id": self.device_id} if self.device_id else {}),
            **({"previous_runner_id": self.previous_runner_id} if self.previous_runner_id else {}),
        })
        value["pairing_version"] = 2
        return value

    def activate_phone(self, device_code: str, phone_code: str) -> Dict[str, Any]:
        return self.request("POST", "/iphone/device-authorizations/activate", {
            "device_code": device_code, "phone_code": phone_code,
        })

    def revoke_phone(self, refresh_token: str) -> Dict[str, Any]:
        return self.request("POST", "/iphone/runner/revoke", {"refresh_token": refresh_token})

    def refresh(self, refresh_token: str, idempotency_key: str) -> Dict[str, Any]:
        return self.request("POST", "/runner-auth/refresh", {
            "refresh_token": refresh_token, "idempotency_key": idempotency_key,
        })

    def update_inventory(self, token: str, workspaces: list, tools: list,
                         max_parallel: Optional[int] = None,
                         max_parallel_per_tool: Optional[Dict[str, int]] = None,
                         extras: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """`extras`: the protocol-2 fields (protocol_version, agent_version,
        accepting_local, health, reset_credits)."""
        body = {"workspaces": workspaces, "tools": tools, "workflow_inputs_version": 1, "project_directories_version": 1, "planning_version": 1, "operations_version": 1,
                "questions_version": questions.VERSION}
        if self.device_id:
            body["device_id"] = self.device_id
        for key in ("protocol_version", "agent_version", "accepting_local", "health", "reset_credits", "config_version", "workspace_candidates", "config_receipt"):
            if extras and key in extras:
                body[key] = extras[key]
        if max_parallel is not None:
            body["max_parallel"] = int(max_parallel)
        if max_parallel_per_tool is not None:
            body["max_parallel_per_tool"] = {str(k): int(v) for k, v in max_parallel_per_tool.items()}
        return self.request("PUT", "/runner/inventory", body, token)

    def work_session_retention(self, token, session_id):
        return self.request("GET", "/runner/work-sessions/%s" % _segment(session_id), token=token, timeout=2)

    def runner_config(self, token):
        return self.request("GET", "/runner/config", token=token)

    def ack_runner_config(self, token, revision, status, error_code=""):
        return self.request("POST", "/runner/config/ack", {"revision": revision, "status": status, "error_code": error_code}, token)

    def post_local_sessions(self, token: str, sessions: list) -> Dict[str, Any]:
        """Metadata of 1-100 Claude Code / Codex sessions the person ran on this computer (timetrace.local_sessions:
        no conversation text, paths or file contents). Valley overwrites a session sent again under the same
        session_key; HTTP 403 with reason local_session_import_off while the person's switch is off."""
        if not 1 <= len(sessions) <= 100:
            raise ValueError("local sessions are sent 1-100 at a time")
        return self.request("POST", "/runner/local-sessions", {"sessions": list(sessions)}, token)

    def post_quota_samples(self, token: str, samples: list) -> Dict[str, Any]:
        """Send de-identified quota readings to Valley (dedup by sample_id).
        The payload carries only opaque pool/profile ids — never credentials."""
        return self.request("POST", "/runner/quota/samples", {"samples": samples}, token)

    def claim(self, token: str, git_resume=None) -> Optional[Dict[str, Any]]:
        # memory_version 1: this Agent keeps prompts out of its run logs and kept output (checks.py, claude_stream.py), so
        # Valley may hand it a round sealed with project memory. Said on every claim: the inventory Valley holds can be
        # an older Agent's.
        body = {"wait_seconds": 0, "memory_version": 1}
        if git_resume:
            body["git_resume"] = git_resume
        value = self.request("POST", "/runner/jobs/claim", body, token)
        self._observe_server_clock(value)
        return value

    def append_events(self, token: str, job_id: str, attempt_id: str, epoch: int, events: list,
                      timeout: Optional[float] = None) -> Dict[str, Any]:
        return self.request("POST", "/runner/attempts/%s/events" % _segment(attempt_id), {
            "job_id": job_id, "lease_epoch": epoch, "events": events,
        }, token, timeout=timeout)

    def renew(self, token: str, attempt_id: str, epoch: int) -> Dict[str, Any]:
        value = self.request("POST", "/runner/attempts/%s/renew" % _segment(attempt_id), {
            "lease_epoch": epoch,
        }, token)
        self._observe_server_clock(value)
        return value


def _reason(envelope: Dict[str, Any]) -> str:
    code = envelope.get("code")
    if isinstance(code, str) and code.strip() and not code.strip().lstrip("-").isdigit():
        return code.strip()[:80]
    for holder in (envelope.get("data"), envelope.get("details")):
        if isinstance(holder, dict):
            for key in ("code", "reason_code", "error_code"):
                if isinstance(holder.get(key), str) and holder[key].strip():
                    return holder[key].strip()[:80]
    return ""


def _int(value: Any) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0
