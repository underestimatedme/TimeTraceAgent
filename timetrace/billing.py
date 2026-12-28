"""Zero-additional-spend verification for the dispatch gate (R4 billing checks).

The product rule (total plan §Global Constraints): unattended execution and
automatic resume are allowed only when running a task cannot create new
charges. For the two coding CLIs that is true exactly when

1. the CLI is logged in through a flat-rate subscription (Claude.ai plan for
   Claude Code, ChatGPT plan for Codex), not an API key; and
2. no API-key billing path is reachable from the dispatched process: no
   provider key / token / alternative endpoint in the environment, no
   `apiKeyHelper` or key in Claude's settings, no stored key in Codex's auth file,
   no other model endpoint in Codex's configuration or extra arguments.

The check is read-only (`claude auth status`, `codex login status`); it never
starts a model run, so verifying costs nothing. Anything unknown stays
unverified with a machine-readable reason. Verdicts are cached briefly and
re-checked right before a spawn.

The ACP agents (Gemini CLI, Cursor) have no verifier: their zero-spend and
credential isolation could not be verified, so their adapters carry a fixed
unverified verdict and are never dispatched. Their billing variables are still
listed below, so check commands and any ACP child never inherit them.
"""
import json
import os
import re
import subprocess
import threading
import time
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Callable, Dict, Iterator, List, Mapping, Optional, Sequence, Tuple
from urllib.parse import urlsplit

try:
    import tomllib
except ImportError:  # Python 3.9 and 3.10: the same parser as a dependency (setup.cfg)
    try:
        import tomli as tomllib
    except ImportError:
        tomllib = None

# Environment variables through which each CLI could bill an API key or route to
# a metered endpoint. Removing them from the dispatched process closes the
# fallback even if the shell that started the runner had them.
BILLING_ENV_KEYS: Dict[str, Tuple[str, ...]] = {
    "claude": (
        "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL",
        "CLAUDE_CODE_USE_BEDROCK", "CLAUDE_CODE_USE_VERTEX", "CLAUDE_CODE_USE_FOUNDRY",
    ),
    "codex": ("OPENAI_API_KEY", "CODEX_API_KEY", "OPENAI_BASE_URL"),
    # Gemini CLI: an API key, Vertex AI, a service account or a Cloud project each moves a run off the personal
    # Google login onto metered or organisation billing; the base URLs reroute it to another endpoint.
    "gemini": (
        "GEMINI_API_KEY", "GOOGLE_API_KEY", "GOOGLE_GENAI_USE_VERTEXAI", "GOOGLE_GENAI_USE_GCA",
        "GOOGLE_APPLICATION_CREDENTIALS", "GOOGLE_CLOUD_PROJECT", "GOOGLE_CLOUD_PROJECT_ID",
        "GOOGLE_GEMINI_BASE_URL", "GOOGLE_VERTEX_BASE_URL",
    ),
    "cursor": ("CURSOR_API_KEY",),
}

STATUS_TIMEOUT_SECONDS = 20.0
# Upper bound for the wait a caller holding a lease may grant a status probe (probe_budget). A fresh status command
# on a heavily loaded runner can take longer than STATUS_TIMEOUT_SECONDS. (On 2026-12-04 two running jobs lost their
# lease after held renewals that each took about 21-25 s; 0.6.18 logged no sub-reason, so that the probe ran into
# its timeout there is inferred from timing, not recorded.)
STATUS_TIMEOUT_MAX_SECONDS = 60.0
# The reason when a lease-bounded probe has no time left: nothing was started.
NO_LEASE_TIME = "auth_status_unavailable:no_lease_time"
# While an AI process the gate already let start is running, how old a verified answer from the status command may
# be and still stand in for a later status command that only ran out of time. On 2026-12-11 a runner swapping heavily
# took 52 s to answer `claude auth status` and then timed out, stopping a run whose login had been verified minutes
# earlier; idle, the same command answers in well under a second. Only a timeout is bridged, only inside
# reuse_recent_answer() (renewals of a running process, never a gate before a spawn), and never from a reused answer.
VERIFIED_REUSE_SECONDS = 600.0
# A status command that ran out of time, or that the lease could not afford to start: neither says anything about
# the login. With a recent answer to stand in, such a command never gets the reserve the renewal itself needs
# (status_timeout), so a hung command cannot use up the lease.
_BRIDGEABLE_REASONS = frozenset(("auth_status_unavailable:TimeoutExpired", NO_LEASE_TIME))

_probe_budget: ContextVar[Optional[Tuple[float, float]]] = ContextVar("timetrace_billing_probe_budget", default=None)
_reuse_recent: ContextVar[Optional["ReuseScope"]] = ContextVar("timetrace_billing_reuse_recent_answer", default=None)
_short_probe: ContextVar[bool] = ContextVar("timetrace_billing_short_probe", default=False)


class ReuseScope:
    """One reuse_recent_answer() block. `used` turns true once a check in it was answered by a reused verdict: what
    that block let through stands on no status answer of its own, so it must not release new provider input."""
    __slots__ = ("used",)

    def __init__(self):
        self.used = False


@contextmanager
def reuse_recent_answer():
    """Within this block (on this thread) a verifier may answer a status command that only timed out with its latest
    verified answer, if that answer is younger than VERIFIED_REUSE_SECONDS. For renewals while an already started AI
    process runs; a gate before any spawn never enters it, so a spawn always needs an answer of its own. Yields the
    block's ReuseScope."""
    scope = ReuseScope()
    token = _reuse_recent.set(scope)
    try:
        yield scope
    finally:
        _reuse_recent.reset(token)


@contextmanager
def probe_budget(deadline: Optional[float], reserve: float = 0.0):
    """Bound a status probe started in this block (on this thread) by the caller's lease, which ends at `deadline`
    (epoch seconds): see status_timeout. Only the wait changes. The answer must still come from a fresh probe and
    still pass every check below; nothing is cached or assumed while waiting. None: no lease, the default wait."""
    token = _probe_budget.set(None if deadline is None else (float(deadline), float(reserve)))
    try:
        yield
    finally:
        _probe_budget.reset(token)


def status_timeout() -> float:
    """How long the next status probe may take. Without a probe_budget: STATUS_TIMEOUT_SECONDS. Within one: the
    lease time left less `reserve` when that is longer (at most STATUS_TIMEOUT_MAX_SECONDS), and never more than the
    lease time actually left; zero or less means no probe may start."""
    budget = _probe_budget.get()
    if budget is None:
        return STATUS_TIMEOUT_SECONDS
    deadline, reserve = budget
    left = deadline - time.time()
    if _short_probe.get():
        # A recent verified answer can stand in for a timeout (reuse_recent_answer): the probe may use what the lease
        # affords up to the cap, but never the reserve, which stays with the renewal request itself.
        return min(STATUS_TIMEOUT_MAX_SECONDS, left - reserve)
    return min(left, max(STATUS_TIMEOUT_SECONDS, min(left - reserve, STATUS_TIMEOUT_MAX_SECONDS)))


@dataclass(frozen=True)
class BillingVerdict:
    provider: str
    verified: bool
    reason: str            # "" when verified; otherwise a stable machine-readable code
    auth_method: str       # what the tool reported, for doctor output / logs
    verified_at: float     # epoch seconds of this check
    probe_seconds: Optional[float] = None  # how long the status command took; None when it was not run
    # Epoch seconds of the verified answer this verdict reuses because its own status command timed out (see
    # reuse_recent_answer); None for a verdict that stands on its own answer.
    reused_from: Optional[float] = None


# What a log line may say about a verdict's reason: one of these fixed categories, with its detail only where the
# detail is itself fixed (a variable name listed in BILLING_ENV_KEYS), an exit status or an exception class name.
# A detail taken from a tool's output or a credential file (an auth method, an API provider) is never logged.
_REASON_CATEGORIES = frozenset((
    "api_key_fallback_in_env", "settings_unreadable", "api_key_helper_configured", "api_key_fallback_in_settings",
    "auth_status_unavailable", "not_logged_in", "auth_method_not_subscription", "api_provider_not_first_party",
    "subscription_unknown", "auth_status_unparseable", "auth_file_unreadable", "api_key_fallback_in_auth_file",
    "codex_config_reroute", "codex_config_unreadable", "codex_args_reroute",
))
# The Codex settings that decide where its requests go (see _codex_route_problem).
CODEX_ROUTE_KEYS = ("openai_base_url", "chatgpt_base_url", "model_provider")
_ENV_KEY_REASONS = ("api_key_fallback_in_env", "api_key_fallback_in_settings")
_ALL_ENV_KEYS = frozenset(key for keys in BILLING_ENV_KEYS.values() for key in keys)
_UNAVAILABLE_DETAIL = re.compile(r"exit_-?\d{1,3}|no_lease_time|[A-Z][A-Za-z0-9_]{0,63}")


def log_summary(verdict: object) -> str:
    """A verdict as a log line may carry it: "verified", or the reason's fixed category (see _REASON_CATEGORIES;
    "other" for any other reason), then "after N.Ns" when the status command ran. "not_run" without a verdict."""
    if not isinstance(verdict, BillingVerdict):
        return "not_run"
    reused = verdict.reused_from
    if verdict.verified is True and isinstance(reused, (int, float)) and not isinstance(reused, bool):
        age = verdict.verified_at - reused
        text = "verified by reusing the answer from %.0fs earlier (status timed out" % age if 0 <= age < 10_000 \
            else "verified by reusing an earlier answer (status timed out"
        seconds = verdict.probe_seconds
        if isinstance(seconds, (int, float)) and not isinstance(seconds, bool) and 0 <= seconds < 10_000:
            text += " after %.1fs" % seconds
        return text + ")"
    if verdict.verified is True:
        text = "verified"
    else:
        category, _, detail = verdict.reason.partition(":") if isinstance(verdict.reason, str) else ("", "", "")
        if category not in _REASON_CATEGORIES:
            text = "other"
        elif (detail in _ALL_ENV_KEYS if category in _ENV_KEY_REASONS
              else detail in CODEX_ROUTE_KEYS if category == "codex_config_reroute"
              else category == "auth_status_unavailable" and _UNAVAILABLE_DETAIL.fullmatch(detail)):
            text = category + ":" + detail
        else:
            text = category
    seconds = verdict.probe_seconds
    if isinstance(seconds, (int, float)) and not isinstance(seconds, bool) and 0 <= seconds < 10_000:
        text += " after %.1fs" % seconds
    return text


def billing_env_keys(provider: str) -> Tuple[str, ...]:
    if provider in BILLING_ENV_KEYS:
        return BILLING_ENV_KEYS[provider]
    return tuple(key for keys in BILLING_ENV_KEYS.values() for key in keys)


def sanitized_env(provider: str, env: Mapping[str, str]) -> Dict[str, str]:
    """Copy of `env` without any variable that could switch the tool to API billing."""
    drop = set(billing_env_keys(provider))
    return {key: value for key, value in env.items() if key not in drop}


def _run_status(cmd: Sequence[str], timeout: float) -> Tuple[int, str]:
    proc = subprocess.run(list(cmd), capture_output=True, text=True, timeout=timeout, stdin=subprocess.DEVNULL)
    return proc.returncode, (proc.stdout or "") + (proc.stderr or "")


def _env_fallback(provider: str, env: Mapping[str, str]) -> str:
    for key in billing_env_keys(provider):
        if env.get(key):
            return "api_key_fallback_in_env:" + key
    return ""


def _unverified(provider: str, reason: str, auth_method: str, now: float) -> BillingVerdict:
    return BillingVerdict(provider=provider, verified=False, reason=reason, auth_method=auth_method, verified_at=now)


def _whole_json_object(output: str) -> Optional[dict]:
    """The output as one JSON object, or None: no text before or after it."""
    try:
        value = json.loads(output.strip())
    except ValueError:
        return None
    return value if isinstance(value, dict) else None


def verify_claude(cfg: Mapping[str, object], run: Callable[[Sequence[str], float], Tuple[int, str]] = _run_status,
                  env: Optional[Mapping[str, str]] = None, settings_path: Optional[str] = None,
                  now: Optional[float] = None) -> BillingVerdict:
    now = time.time() if now is None else now
    env = os.environ if env is None else env
    reason = _env_fallback("claude", env)
    if reason:
        return _unverified("claude", reason, "", now)

    settings_file = Path(settings_path or (Path.home() / ".claude" / "settings.json"))
    try:
        settings = json.loads(settings_file.read_text(encoding="utf-8")) if settings_file.exists() else {}
    except (OSError, ValueError):
        return _unverified("claude", "settings_unreadable", "", now)
    if not isinstance(settings, dict):
        settings = {}
    if settings.get("apiKeyHelper"):
        return _unverified("claude", "api_key_helper_configured", "", now)
    settings_env = settings.get("env") if isinstance(settings.get("env"), dict) else {}
    for key in billing_env_keys("claude"):
        if settings_env.get(key):
            return _unverified("claude", "api_key_fallback_in_settings:" + key, "", now)

    return _status_probe("claude", [str(cfg.get("bin", "claude")), "auth", "status"], run, "", now,
                         lambda code, output: _claude_status_verdict(code, output, now))


def _status_probe(provider: str, cmd: Sequence[str], run: Callable[[Sequence[str], float], Tuple[int, str]],
                  auth_method: str, now: float, classify: Callable[[int, str], BillingVerdict]) -> BillingVerdict:
    """Run the status command once within status_timeout() and classify its answer, recording how long it took. With
    no lease time left the command is not started (and probe_seconds stays None)."""
    timeout = status_timeout()
    if timeout <= 0:
        return _unverified(provider, NO_LEASE_TIME, auth_method, now)
    started = time.monotonic()
    try:
        code, output = run(cmd, timeout)
    except Exception as exc:  # missing binary, timeout, permission: all mean "cannot verify"
        verdict = _unverified(provider, "auth_status_unavailable:" + type(exc).__name__, auth_method, now)
    else:
        verdict = classify(code, output)
    return replace(verdict, probe_seconds=round(time.monotonic() - started, 2))


def _claude_status_verdict(code: int, output: str, now: float) -> BillingVerdict:
    if code != 0:
        # `claude auth status` exits 1 when nobody is logged in and still prints its JSON. That exact answer (exit 1,
        # the whole output one JSON object, loggedIn strictly false) is a classification; any other non-success
        # exit stays "cannot verify". Neither can ever verify: only exit 0 reaches the checks below.
        if code == 1:
            signed_out = _whole_json_object(output)
            if signed_out is not None and signed_out.get("loggedIn") is False:
                return _unverified("claude", "not_logged_in", str(signed_out.get("authMethod") or ""), now)
        return _unverified("claude", "auth_status_unavailable:exit_%d" % code, "", now)
    try:
        status = json.loads(output[output.index("{"):]) if "{" in output else None
    except ValueError:
        status = None
    if not isinstance(status, dict):
        return _unverified("claude", "auth_status_unparseable", "", now)

    method = str(status.get("authMethod") or "")
    provider_kind = str(status.get("apiProvider") or "")
    plan = str(status.get("subscriptionType") or "")
    if status.get("loggedIn") is not True:
        return _unverified("claude", "not_logged_in", method, now)
    if method != "claude.ai":
        return _unverified("claude", "auth_method_not_subscription:" + (method or "unknown"), method, now)
    if provider_kind != "firstParty":
        return _unverified("claude", "api_provider_not_first_party:" + (provider_kind or "unknown"), method, now)
    if not plan:
        return _unverified("claude", "subscription_unknown", method, now)
    return BillingVerdict(provider="claude", verified=True, reason="", auth_method=method + "/" + plan, verified_at=now)


# Read by Codex besides $CODEX_HOME/config.toml, on a Mac that has them. (Settings an organisation pushes through macOS
# managed preferences, com.openai.codex, are not read here.)
CODEX_SYSTEM_CONFIGS = (Path("/etc/codex/config.toml"), Path("/etc/codex/managed_config.toml"))


# Options that hand the run to another provider or another machine, whose login `codex login status` says nothing about.
_CODEX_ELSEWHERE_OPTIONS = ("--oss", "--remote", "--cloud")


def _codex_route_problem(cfg: Mapping[str, object], home: Path) -> str:
    """Why a dispatched `codex` might not send its requests to OpenAI on the ChatGPT login, or "".

    `codex login status` answers "Logged in using ChatGPT" whatever the configuration says, while `openai_base_url`
    or `model_provider` sends every model request somewhere else (a local gateway such as magpie, which may hold
    metered keys). `chatgpt_base_url` moves the account requests Codex asks how to route a workspace. A
    [model_providers.x] table nothing selects changes nothing for a new run (a thread started on it is refused by the
    provider the adapter names, see adapters/codex.py). Values are never put in the reason: an address may carry a
    credential."""
    args = cfg.get("extra_args") or []
    if not isinstance(args, (list, tuple)):
        return "codex_args_reroute"
    profiles: List[str] = []
    remaining = iter([str(arg) for arg in args])
    for arg in remaining:
        if arg.split("=", 1)[0] in _CODEX_ELSEWHERE_OPTIONS:
            return "codex_args_reroute"
        override = _option_value(arg, remaining, "-c", "--config")
        if override is not None and _codex_override_reroutes(override):
            return "codex_args_reroute"
        profile = _option_value(arg, remaining, "-p", "--profile")
        if profile is not None:
            if not re.fullmatch(r"[A-Za-z0-9_-]+", profile):
                return "codex_args_reroute"
            profiles.append(profile)
    # `-p NAME` layers $CODEX_HOME/NAME.config.toml on top of config.toml.
    for path in [*CODEX_SYSTEM_CONFIGS, home / "config.toml", *(home / (name + ".config.toml") for name in profiles)]:
        try:
            text = path.read_text(encoding="utf-8")
        except FileNotFoundError:
            continue
        except (OSError, ValueError):
            return "codex_config_unreadable"
        try:
            key = _codex_route_key(text, profiles)
        except (ValueError, RecursionError):  # not TOML, or nested beyond what the parser follows
            return "codex_config_unreadable"
        if key:
            return "codex_config_reroute:" + key
    return ""


def _option_value(arg: str, remaining: Iterator[str], short: str, long: str) -> Optional[str]:
    """The value of this option when `arg` is it (taking the next argument if needed), else None."""
    if arg in (short, long):
        return next(remaining, "")
    if arg.startswith(long + "="):
        return arg[len(long) + 1:]
    if arg.startswith(short) and not arg.startswith("--"):
        value = arg[len(short):]
        return value[1:] if value.startswith("=") else value
    return None


def _codex_override_reroutes(override: str) -> bool:
    """Whether a `-c key=value` sets where requests go. The value is TOML, or plain text when it does not parse."""
    key, _, value = override.partition("=")
    key = re.sub(r"[\s\"']", "", key)
    if "\\" in key or key == "profile":
        return True
    if key.startswith("profiles."):
        key = key.rsplit(".", 1)[-1]
    if key not in CODEX_ROUTE_KEYS:
        return False
    return not _codex_default_route(key, value.strip().strip("\"'"))


def _codex_route_key(text: str, profiles: Sequence[str] = ()) -> str:
    """The setting in this config.toml that takes requests off OpenAI's own endpoints, or ""."""
    if tomllib is None:
        raise ValueError("no TOML parser")
    config = tomllib.loads(text)
    tables = [config]
    # Older Codex versions: `profile = "x"` or `-p x` selects [profiles.x]. Current ones refuse to start with it.
    legacy = config.get("profiles")
    if isinstance(legacy, dict):
        tables += [legacy[name] for name in [config.get("profile"), *profiles]
                   if isinstance(name, str) and isinstance(legacy.get(name), dict)]
    for table in tables:
        for key in CODEX_ROUTE_KEYS:
            if key in table and not _codex_default_route(key, table[key]):
                return key
    return ""


def _codex_default_route(key: str, value: object) -> bool:
    if key == "model_provider":
        return value == "openai"
    if value == "":  # Codex reads an empty address as not set
        return True
    if key == "chatgpt_base_url" and isinstance(value, str):
        try:
            url = urlsplit(value)
            return url.scheme == "https" and url.netloc == "chatgpt.com"
        except ValueError:
            return False
    return False


def verify_codex(cfg: Mapping[str, object], run: Callable[[Sequence[str], float], Tuple[int, str]] = _run_status,
                 env: Optional[Mapping[str, str]] = None, auth_path: Optional[str] = None,
                 now: Optional[float] = None) -> BillingVerdict:
    now = time.time() if now is None else now
    env = os.environ if env is None else env
    reason = _env_fallback("codex", env)
    if reason:
        return _unverified("codex", reason, "", now)

    home = Path(auth_path).parent if auth_path else Path(env.get("CODEX_HOME") or (Path.home() / ".codex"))
    mode, reason = _codex_files_problem(cfg, home)
    if reason:
        return _unverified("codex", reason, mode, now)
    verdict = _status_probe("codex", [str(cfg.get("bin", "codex")), "login", "status"], run, mode, now,
                            lambda code, output: _codex_status_verdict(code, output, mode, now))
    if verdict.verified:
        # The status command can take a minute on a loaded Mac: the login and the configuration may have changed since.
        mode, reason = _codex_files_problem(cfg, home)
        if reason:
            return replace(verdict, verified=False, reason=reason, auth_method=mode)
    return verdict


def _codex_files_problem(cfg: Mapping[str, object], home: Path) -> Tuple[str, str]:
    """(auth_mode of auth.json, why the files in `home` rule out a run on the ChatGPT login, or "")."""
    if not home.is_absolute():
        # Codex would read a relative CODEX_HOME from the task's directory, not from this one.
        return "", "codex_config_unreadable"
    auth: Dict[str, object] = {}
    try:
        loaded = json.loads((home / "auth.json").read_text(encoding="utf-8"))
        auth = loaded if isinstance(loaded, dict) else {}
    except FileNotFoundError:
        pass
    except (OSError, ValueError, RecursionError):
        return "", "auth_file_unreadable"
    mode = str(auth.get("auth_mode") or "")
    if mode and mode != "chatgpt":
        return mode, "auth_method_not_subscription:" + mode
    if auth.get("OPENAI_API_KEY"):
        return mode, "api_key_fallback_in_auth_file"
    return mode, _codex_route_problem(cfg, home)


def _codex_status_verdict(code: int, output: str, mode: str, now: float) -> BillingVerdict:
    text = output.lower()
    if code == 0 and "logged in using chatgpt" in text:
        return BillingVerdict(provider="codex", verified=True, reason="", auth_method="chatgpt", verified_at=now)
    if "api key" in text:
        return _unverified("codex", "auth_method_not_subscription:api_key", "api_key", now)
    if "not logged in" in text:
        return _unverified("codex", "not_logged_in", mode, now)
    if code != 0:
        # A failing status command that did not say "Not logged in" proves nothing about the login.
        return _unverified("codex", "auth_status_unavailable:exit_%d" % code, mode, now)
    return _unverified("codex", "auth_status_unparseable", mode, now)


class BillingVerifier:
    """Cached verdict. `ttl_seconds` keeps `capabilities()` cheap; the dispatch
    gate asks with `force=True` right before spawning.

    Inside reuse_recent_answer() a forced check whose status command only timed out may be answered with the latest
    verified answer. Such a reused verdict goes to that caller alone: it is never cached, so capabilities(), another
    thread's gate and the spawn check only ever see verdicts that stand on their own answer. Any other answer that does
    not verify ends reuse at once, also for a check that was already running when it arrived (generation)."""

    def __init__(self, check: Callable[[float], BillingVerdict], ttl_seconds: float = 300.0,
                 clock: Callable[[], float] = time.time, reuse_seconds: Optional[float] = None):
        self._check = check
        self._ttl = ttl_seconds
        self._clock = clock
        self._reuse = reuse_seconds  # None: VERIFIED_REUSE_SECONDS, read when used
        self._lock = threading.Lock()
        self._cached: Optional[BillingVerdict] = None
        self._last: Optional[BillingVerdict] = None  # the latest check's verdict as handed out, reused or not: logs only
        # The latest verdict verified on a status command's own answer, and a count of the answers that ended reuse.
        self._answered: Optional[BillingVerdict] = None
        self._generation = 0

    def verdict(self, force: bool = False) -> BillingVerdict:
        now = self._clock()
        with self._lock:
            cached = self._cached
            if not force and cached is not None and now - cached.verified_at < self._ttl:
                return cached  # a cache read is no check: last() keeps naming the latest check
            answered, generation = self._answered, self._generation
        short = _reuse_recent.get() is not None and answered is not None and self._young(answered.verified_at, now)
        token = _short_probe.set(bool(short))
        try:
            fresh = self._check(now)
        finally:
            _short_probe.reset(token)
        with self._lock:
            result = self._settle(fresh, generation)
            self._last = result
            return result

    def _young(self, answered_at: float, now: float) -> bool:
        window = VERIFIED_REUSE_SECONDS if self._reuse is None else self._reuse
        return 0 <= now - answered_at < window

    def _settle(self, fresh: BillingVerdict, generation: int) -> BillingVerdict:
        """Called with the lock held. Caches `fresh` and returns what this caller may act on."""
        self._cached = fresh
        if fresh.verified:
            self._answered = fresh
            return fresh
        if fresh.reason not in _BRIDGEABLE_REASONS:
            # A definite answer (signed out, an API-key path, an unreadable file...) ends any reuse, including by a
            # check that started before it and is still waiting for its status command.
            self._answered = None
            self._generation += 1
            return fresh
        answered, scope = self._answered, _reuse_recent.get()
        if (scope is not None and generation == self._generation and answered is not None
                and self._young(answered.verified_at, self._clock())):
            scope.used = True
            return replace(fresh, verified=True, reason="", auth_method=answered.auth_method,
                           reused_from=answered.verified_at)
        return fresh

    def last(self) -> Optional[BillingVerdict]:
        """The most recent verdict, for logs only: never runs a check and never authorises anything."""
        return self._last


class StaticBilling:
    """Fixed verdict: unit tests, and explicit management-only deployments."""

    def __init__(self, verified: bool, reason: str = "", provider: str = "static"):
        self._verdict = BillingVerdict(provider=provider, verified=verified, reason="" if verified else (reason or "unverified"),
                                       auth_method="static", verified_at=0.0)

    def verdict(self, force: bool = False) -> BillingVerdict:
        return self._verdict


def claude_verifier(cfg: Mapping[str, object]) -> BillingVerifier:
    return BillingVerifier(lambda now: verify_claude(cfg, now=now))


def codex_verifier(cfg: Mapping[str, object]) -> BillingVerifier:
    return BillingVerifier(lambda now: verify_codex(cfg, now=now))
