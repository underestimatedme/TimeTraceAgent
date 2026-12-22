"""Outbound-only Valley runner loop."""
import json
import time
import uuid
import hashlib
import inspect
import os
import re
import shutil
import signal
import threading
from datetime import datetime, timezone
from concurrent.futures import ThreadPoolExecutor, TimeoutError, wait
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Dict

from timetrace import __version__
from timetrace.billing import log_summary, probe_budget, reuse_recent_answer
from timetrace.cloud import CloudError, LoginExpired
from timetrace.db import HOLD_CONFIRMED, HOLD_LEGACY_REFUSED, OUTBOX_REFUSED_PAUSE_AFTER, Database
from timetrace import (approvals, audit, checks, dev_status, folder, inheritance, local_sessions, pause, quota,
                       results, run_facts, runner_state, sync, usage, worktree)
from timetrace.remote_control import RunControl
from timetrace import approval_delivery
from timetrace.approval_delivery import ApprovalPump
from timetrace.mcp_access import parse_claim, skip_note, still_usable
from timetrace.models import RunResult
from timetrace.process import last_log_line, tail_text
from timetrace.redact import redact
from timetrace.review_evidence import source_run_evidence
from timetrace.checkpoints import WORK_SESSION_PREFIX, Checkpoint, checkpoint_problem
from timetrace.dispatch import (DispatchDenied, DispatchGate, LockBusy, UnclearedOwner, adapter_capabilities,
                           adapter_zero_spend_verified, coding_slot_lock, deny_reason, tool_slot_lock,
                           enforce_spawn_authority, plan_lock, spawn_authority, workspace_lock)


OUTPUT_TAIL_BYTES = 8000  # Valley accepts up to 8192
OUTBOX_RETENTION_SECONDS = 7 * 24 * 3600  # acknowledged events kept for diagnosis
# A batch Valley answered 409 is retried this rarely, and OUTBOX_REFUSED_PAUSE_AFTER (timetrace.db) refusals in a
# row stop its automatic sending for good (until a person asks for another round: `agent retry-results`).
OUTBOX_REFUSED_RETRY_SECONDS = 60
# A batch whose upload failed (other than 409) waits 5 s, then doubles, up to the cap.
OUTBOX_ERROR_RETRY_FIRST_SECONDS = 5
OUTBOX_ERROR_RETRY_SECONDS = 30
REPLY_BYTES = 32 * 1024  # chat_turn reply bound, UTF-8 bytes (Valley rejects more)
JOB_KINDS = ("task", "task_chat", "chat_turn", "review_turn", "check", "import_parse", "planning", "dev_status", "operations_check")
# The import record an import_parse job belongs to (Valley's id alphabet).
IMPORT_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")
# A provider session id goes into argv after --resume / `exec resume`: it must
# never be able to look like an option or carry whitespace.
SESSION_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}")
# Checkpoint `git_head` of a folder-workspace run (there is no git state).
FOLDER_HEAD = "folder"
# The block reason of a job the daemon stopped (SIGTERM / SIGINT / stop()).
STOPPED = "runner_stopped"
LEASE_OWNER_CHANGED = "lease owner changed"
# While an AI process runs, a failed renewal or gate check is retried as long
# as the current lease has more than this left; only then is the run stopped.
RENEW_HOLD_MARGIN_SECONDS = 15.0
# A renewal of a running job that takes this long, though it succeeded, is
# written to the Agent log with its login-check time (durations only).
SLOW_RENEW_LOG_SECONDS = 5.0
# An upload, or an approval request waiting to be queued, that takes this long
# is written to the Agent log (timings and ids only, never event content), so a
# slow approval can be placed on this computer or on Valley.
SLOW_UPLOAD_LOG_SECONDS = 2.0
# How long shutdown waits for workers after cancelling them. launchd sends
# SIGKILL ExitTimeOut (20 s) after SIGTERM; a killed tool group takes ≤ 2 s.
SHUTDOWN_GRACE_SECONDS = 15
# Protocol 2 (Valley docs/remote-control-protocol.md): controls, approvals,
# self-check, local pause, reset credits.
PROTOCOL_VERSION = 2
# Self-check and reset-credit reads: every 10 minutes (and at start; the
# self-check also after a failed job).
HEALTH_INTERVAL_SECONDS = 600
RESET_CREDITS_INTERVAL_SECONDS = 600
# The result-outbox summary (health.outbox) is read from the database at most this often, and the inventory is pushed
# for it only when its content changes (it holds no clock reading that changes on its own).
OUTBOX_HEALTH_INTERVAL_SECONDS = 15
# An inventory Valley refused (HTTP 400/422) while it carried health.outbox is sent again without the field, and the
# field is left out for this long before it is tried once more: an older Valley must never lose the inventory over it.
OUTBOX_HEALTH_REFUSED_SECONDS = 3600
# Below this much free disk on the workspace volume nothing new is claimed.
DISK_ERROR_GB = 1.0
# Valley's "computer version not supported" error code.
VERSION_REJECTED_CODE = 42210
# Claim outcomes after which the loop only does upkeep and waits.
HOLD_OUTCOMES = ("idle", "paused", "disk_full")
# Claim outcomes after which the loop waits for `timetrace cloud login` (checked every minute, without a restart).
LOGIN_OUTCOMES = ("revoked", "unpaired", "login_expired")
# Written once when Valley refuses the refresh credential, and once when a login works again.
LOGIN_EXPIRED_LOG = ("电脑登录已过期或已在手机上解绑：服务器拒绝续期，暂停领取任务和上报。"
                     "运行 timetrace cloud login 重新绑定；本机凭据已保留，绑定后自动恢复，无需重启 Runner。")
LOGIN_RESTORED_LOG = "电脑登录已恢复，继续领取任务和上报。"
# The message of a run the user interrupted from the phone.
INTERRUPTED_MESSAGE = "已按你的要求中断，改动保留在工作副本里"
# The instruction a resumed (previously interrupted) job continues with.
RESUME_PROMPT = ("The user interrupted this task and now asks you to continue it from where it stopped. "
                 "First look at the changes already in the working directory, then carry on.")
RESUME_NOTE = "\n\nAdditional instruction from the user:\n"


def _safe_id(value) -> str:
    """A server-chosen id reduced to a file-name alphabet."""
    return re.sub(r"[^A-Za-z0-9_-]", "_", str(value))[:120] or "_"


def local_task_id(job_key) -> int:
    """The number a task job's worktree and fallback branch (`timetrace/<n>`) use."""
    return int(hashlib.sha256(str(job_key).encode("utf-8")).hexdigest()[:12], 16)


def truncate_utf8(text: str, limit: int) -> str:
    """At most `limit` UTF-8 bytes, never cutting a character in half."""
    data = text.encode("utf-8")
    if len(data) <= limit:
        return text
    return data[:limit].decode("utf-8", errors="ignore")


def safe_reply(text) -> str:
    """The assistant's final message as it may leave this computer."""
    return truncate_utf8(redact(text or ""), REPLY_BYTES)


def install_stop_handlers(agent: "Agent") -> Dict[int, Any]:
    """SIGTERM (launchd stop) and SIGINT (Ctrl-C) call agent.stop(): no new
    claims, running jobs cancelled (process groups killed) and reported, locks
    released. Returns the previous handlers for restore_handlers()."""
    previous = {}
    for signum in (signal.SIGTERM, signal.SIGINT):
        previous[signum] = signal.signal(signum, lambda *_: agent.stop())
    return previous


def restore_handlers(previous: Dict[int, Any]) -> None:
    for signum, handler in previous.items():
        signal.signal(signum, handler)


@contextmanager
def _job_pool(cancel_event: threading.Event):
    """The one-worker pool a job runs its tool on. An interrupt (not an
    ordinary exception) cancels the tool first, so leaving the block never
    waits for a run that nobody will stop."""
    pool = ThreadPoolExecutor(max_workers=1)
    try:
        yield pool
    except BaseException as exc:
        if not isinstance(exc, Exception):
            cancel_event.set()
        raise
    finally:
        pool.shutdown(wait=True)


class ToolBusy(LockBusy):
    """Every slot of one tool is taken (or fenced: `cause`)."""

    def __init__(self, tool, cause):
        super().__init__(str(cause))
        self.tool, self.cause = tool, cause


class _Slots:
    """The slot locks one job holds, released together."""

    def __init__(self, locks):
        self.locks = list(locks)

    def release(self) -> None:
        for lock in reversed(self.locks):
            lock.release()


def _default_pool_binding(provider: str):
    """The pool a registered tool draws from. timetrace reads quota through the same
    login the tool executes with, so the reading identifies that pool: the
    profile id must equal the inventory tool id (`<provider>-default`)."""
    return "pool-" + provider, provider + "-default", True


def _capability_zero_spend(adapter: Any, job: Dict[str, Any]) -> bool:
    """Safe default: only a verified adapter capability authorises spend-free
    execution. A manual/source claim can never grant it. The billing verdict is
    re-checked (cache bypassed) right here, at the gate before any spawn, so a
    logout or a newly exported API key since the last poll closes the gate."""
    verdict = getattr(getattr(adapter, "billing", None), "verdict", None)
    if callable(verdict):
        try:
            own = verdict(force=True)
        except Exception:
            return False
        if getattr(own, "reused_from", None) is not None:
            # Answered for this gate only (billing.reuse_recent_answer: a renewal of a running process); never
            # cached, so the capability read below would not see it, and nothing else can act on it.
            return own.verified is True
    return adapter_zero_spend_verified(adapter)



def _zero_spend(inventory: Any) -> Dict[str, Any]:
    """Each tool's zero-spend flag in an (workspaces, tools, ...) inventory."""
    try:
        tools = inventory[1]
    except (IndexError, TypeError):
        return {}
    return {t.get("id"): t.get("can_enforce_zero_spend") for t in tools or [] if isinstance(t, dict)}


# The exact object Database.remote_outbox_health() returns (schema 1) and the type of each field.
_OUTBOX_COUNTS = ("paused_batches", "paused_events", "retrying_batches", "retrying_events", "set_aside_events")
_OUTBOX_TIMES = ("paused_since", "oldest_paused_event_at")
_OUTBOX_KEYS = frozenset(("schema", "paused_reason") + _OUTBOX_COUNTS + _OUTBOX_TIMES)
_NOT_READ_YET = object()  # the state of the summary before its first read: the first read is always recorded


class OutboxHealthInvalid(ValueError):
    """The database answered, but not with the schema-1 summary: nothing is sent rather than a guess."""


def _whole(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def outbox_summary(raw: Any) -> Dict[str, Any]:
    """`raw` as the anonymous outbox summary to report, or OutboxHealthInvalid. Counts, one reason code and epoch seconds
    only; a copy, so nothing queued later can change what was checked."""
    if not isinstance(raw, dict) or set(raw) != _OUTBOX_KEYS or raw["schema"] != 1 or isinstance(raw["schema"], bool):
        raise OutboxHealthInvalid("outbox health is not the schema-1 summary")
    if not all(_whole(raw[key]) for key in _OUTBOX_COUNTS):
        raise OutboxHealthInvalid("outbox health count is not a whole number")
    if not all(raw[key] is None or _whole(raw[key]) for key in _OUTBOX_TIMES):
        raise OutboxHealthInvalid("outbox health time is not epoch seconds")
    if raw["paused_reason"] not in (None, "http_409"):
        raise OutboxHealthInvalid("outbox health reason is unknown")
    return dict(raw)


def _without_outbox(extras: Dict[str, Any]) -> Dict[str, Any]:
    health = (extras or {}).get("health")
    if not isinstance(health, dict) or "outbox" not in health:
        return extras
    return dict(extras, health={key: value for key, value in health.items() if key != "outbox"})


class Agent:
    def __init__(self, db: Database, cloud: Any, adapters: Dict[str, Any], home: Path,
                 access_token: Callable[[], str], prepare_workspace: Callable = worktree.ensure,
                 heartbeat_interval: float = 30,
                 zero_spend_verified: Callable[[Any, Dict[str, Any]], bool] = _capability_zero_spend,
                 pool_binding: Callable[[str], Any] = _default_pool_binding,
                 inventory: Callable[[], Any] = None, quota_interval: float = 300,
                 log: Callable[[str], None] = None, on_revoked: Callable[[], None] = None,
                 upload_output_tail: bool = True, max_parallel: int = 1, workspace_wait: float = 0,
                 max_parallel_per_tool: Dict[str, int] = None, check_env_drop=(), check_env_keep=(),
                 report_protocol: bool = False, health_check: Callable[[], Dict[str, Any]] = None,
                 health_interval: float = HEALTH_INTERVAL_SECONDS,
                 reset_credits: Callable[[], list] = None,
                 reset_credits_interval: float = RESET_CREDITS_INTERVAL_SECONDS,
                 sleep_guard: Any = None, user_home: str = None, remote_config=None,
                 local_sessions: Any = None):
        self.db, self.cloud, self.adapters = db, cloud, adapters
        # Local AI session import (timetrace.local_sessions.Importer; None: never). It runs on the quota timer, on a
        # thread of its own, only while the last inventory answer carried `local_session_import: true`.
        self._local_sessions = local_sessions
        # The switch as the last inventory answer reported it, and as it is in effect (an upload refused as off turns
        # it off until an inventory answer says on again).
        self._local_session_reported = False
        self._local_session_import = False
        self._local_session_known = False
        self._local_sessions_due = False
        self._local_sessions_thread = None
        try:
            self._append_timeout_kw = "timeout" in inspect.signature(cloud.append_events).parameters
        except (TypeError, ValueError, AttributeError):
            self._append_timeout_kw = False
        self.remote_config = remote_config
        # Protocol 2: the inventory carries protocol/agent version, the local
        # pause, the self-check and the reset credits.
        self.report_protocol = report_protocol
        self._health_check = health_check
        self.health_interval = health_interval
        self._health: Dict[str, Any] = None
        self._last_health = None
        self._health_due = True
        self._reset_credits_reader = reset_credits
        self.reset_credits_interval = reset_credits_interval
        self._reset_credits = None
        self._last_reset_credits = None
        self._last_inventory_base = None
        # health.outbox: the last summary read (None: not read, or the read failed -- never reported as zero), when it was
        # read, what is wrong with it (class name only) and until when a Valley that refused it is spared.
        self._outbox_health: Dict[str, Any] = None
        self._outbox_read_at = None
        self._outbox_problem = _NOT_READ_YET
        self._outbox_withheld_until = 0.0
        # Keeps the Mac awake (caffeinate) while any job runs; None: never.
        self._sleep = sleep_guard
        # The user's home for the local permission rules (credential dirs).
        self.user_home = user_home
        self._controls_lock = threading.Lock()
        self._controls: Dict[str, RunControl] = {}
        # Jobs run at once (config `max_parallel`); each holds one of that
        # many coding slots. 1 keeps the loop strictly sequential.
        self.max_parallel = max(1, int(max_parallel or 1))
        # AI jobs additionally hold one of their tool's own slots (config
        # `max_parallel_per_tool`; a tool not named gets 1). None: no
        # per-tool limit, only the overall one.
        self.max_parallel_per_tool = (None if max_parallel_per_tool is None else
                                      {str(k): max(1, int(v)) for k, v in max_parallel_per_tool.items()})
        # config `check_env_drop` / `check_env_keep`: extra variables removed
        # from, or secret-named ones kept in, a check command's environment.
        self.check_env_drop, self.check_env_keep = list(check_env_drop or ()), list(check_env_keep or ())
        # Seconds a job waits for another job's worktree preparation in the
        # same repository before it is deferred.
        self.workspace_wait = max(0.0, float(workspace_wait or 0))
        # Parallel jobs share the refresh-token rotation and the outbox.
        token_lock = threading.Lock()
        def locked_token():
            with token_lock:
                return access_token()
        self._flush_lock = threading.Lock()
        self._flush_post, self._flush_batches = 0.0, 0
        # Sequence numbers of one attempt are allocated one caller at a time (the
        # supervising loop and the approval pump both queue events).
        self._report_lock = threading.Lock()
        # attempts with an approval-path upload in flight; the normal flush waits for them (bounded)
        self._fast_cond = threading.Condition()
        self._fast_inflight = {}
        # (job, attempt, epoch) → the failure last written to the log. The retry state itself is in the database
        # (remote_outbox_retry), so a restart keeps every batch's waiting time.
        self._outbox_failures_logged = {}
        # batches whose stop this process has already put in the log (one line each, whoever stopped them)
        self._paused_noted = set()
        # batches an older Runner left to be checked: the note that they will be sent once more is written once
        self._unchecked_noted = set()
        self._loop_errors = set()
        self._maintain_due = False
        # config `upload_output_tail`: false keeps run logs on this computer.
        self.upload_output_tail = upload_output_tail
        self.home, self.access_token = Path(home), locked_token
        self.prepare_workspace = prepare_workspace
        self.heartbeat_interval = heartbeat_interval
        self._zero_spend = zero_spend_verified
        self._pool_binding = pool_binding
        # Periodic upkeep: quota refresh at most every quota_interval seconds
        # (forced after a run), and a re-push of the tool inventory when it
        # changed (a tool logged out, a workspace was added).
        self._inventory = inventory
        self.quota_interval = quota_interval
        self._last_quota = 0.0
        self._last_session_retention = 0.0
        self._session_retention_after = ""
        self._last_inventory = None
        self._last_inventory_push = None  # when the last inventory reached Valley (the heartbeat clock)
        # One line per upkeep round so a silent None from an adapter is visible
        # in daemon.log; never includes tokens or exception text with paths.
        self.log = log or (lambda message: None)
        self._log_given = log is not None
        # Why a provider's quota is not being read, as last logged: a tool that
        # silently drops out of the quota round looks identical to "nothing to report".
        self._quota_skipped: Dict[str, str] = {}
        # Called once when Valley says this computer's binding was revoked
        # (unbound from the phone): the caller forgets the local credentials.
        self._on_revoked = on_revoked or (lambda: None)
        # Valley refused the refresh credential (LoginExpired): logged once, until a token works again.
        self._login_expired = False
        self._login_lock = threading.Lock()
        # Shutdown: once set, nothing new is claimed or spawned, and the
        # cancel event of every running job is set (its process group killed).
        self._stop = threading.Event()
        self._claim_wake = threading.Event()
        self._jobs_lock = threading.Lock()
        self._running = {}  # id(cancel event) → cancel event
        self._running_since = {}  # id(cancel event) → when the job started (time.time())
        self._run_sessions = {}  # id(cancel event) → provider session ids its tool runs produced (see _note_run_session)
        self._unrecorded_sessions = set()  # ids of finished runs whose database write has not succeeded yet

    @property
    def stopping(self) -> bool:
        return self._stop.is_set()

    def stop(self) -> None:
        """Stop claiming and cancel every running job. Safe from a signal
        handler: it only sets events."""
        self._stop.set()
        self._claim_wake.set()
        with self._jobs_lock:
            events = list(self._running.values())
        for event in events:
            event.set()

    def _track(self, cancel_event: threading.Event) -> None:
        with self._jobs_lock:
            self._running[id(cancel_event)] = cancel_event
            self._running_since.setdefault(id(cancel_event), time.time())
            first = len(self._running) == 1
        if first and self._sleep is not None:
            try:
                self._sleep.start()
            except Exception as exc:
                self.log("sleep prevention failed: %s" % exc.__class__.__name__)
            self._maintain_due = True
        if self._stop.is_set():
            cancel_event.set()

    def _note_run_session(self, cancel_event: threading.Event, *produced) -> None:
        """Remember the provider session id of what a tracked job's tool run produced (a RunResult, or an id), whatever
        the outcome: completed, failed, quota-blocked, interrupted or cancelled. Only memory here (this may be the
        tool's worker thread); _untrack writes them down."""
        ids = set()
        for value in produced:
            sid = value if isinstance(value, str) else getattr(value, "session_id", None)
            if isinstance(sid, str) and sid.strip():
                ids.add(sid.strip())
        if ids:
            with self._jobs_lock:
                self._run_sessions.setdefault(id(cancel_event), set()).update(ids)

    def _record_run_sessions(self, cancel_event: threading.Event = None) -> None:
        """Every provider session id the job's runs produced, recorded as a TimeTrace run BEFORE the job stops counting
        as running. The local session import reads the running state first and the recorded ids second, so a run that
        ends while it reads is caught by one or the other and is never imported as one the person ran by hand.

        An id is moved to the in-memory pending set first and leaves it only once the database holds it: a write that
        fails keeps it there (the import excludes pending ids too) and it is written again at the next _untrack or
        upkeep. Without a job (cancel_event None) only the pending ids are retried."""
        with self._jobs_lock:
            if cancel_event is not None:
                self._unrecorded_sessions |= self._run_sessions.pop(id(cancel_event), set())
            pending = sorted(self._unrecorded_sessions)
        for sid in pending:
            try:
                self.db.record_provider_session(sid)
            except Exception as exc:
                self.log("run session id not recorded yet (kept, retried later): %s" % exc.__class__.__name__)
                continue
            with self._jobs_lock:
                self._unrecorded_sessions.discard(sid)

    def _pending_run_sessions(self) -> set:
        """Run session ids not yet in the database (see _record_run_sessions)."""
        with self._jobs_lock:
            return set(self._unrecorded_sessions)

    def _untrack(self, cancel_event: threading.Event) -> None:
        self._record_run_sessions(cancel_event)
        with self._jobs_lock:
            self._running.pop(id(cancel_event), None)
            self._running_since.pop(id(cancel_event), None)
            idle = not self._running
        if idle and self._sleep is not None:
            try:
                self._sleep.stop()
            except Exception:
                pass
            self._maintain_due = True

    def _stop_reason(self) -> str:
        return STOPPED if self._stop.is_set() else ""

    def _cancel_reason(self, cancel_event) -> str:
        """Why a set cancel event stopped the run: shutdown or a cancel."""
        if not cancel_event.is_set():
            return ""
        return STOPPED if self._stop.is_set() else "cancelled"

    @property
    def db(self) -> Database:
        """The caller's database handle. SQLite connections stay on their
        thread: a parallel job's worker opens its own on the same file."""
        if threading.get_ident() == self._db_owner:
            return self._db
        local = getattr(self._db_local, "db", None)
        if local is None:
            path = getattr(self._db, "path", None)
            if path is None:
                return self._db
            local = self._db_local.db = Database(path)
        return local

    @db.setter
    def db(self, value: Database) -> None:
        self._db = value
        self._db_owner = threading.get_ident()
        self._db_local = threading.local()

    def maintain(self, now: float = None, force: bool = False) -> None:
        if threading.get_ident() != self._db_owner:
            # Upkeep (and the inventory callable's own db handle) belongs to
            # the loop's thread; a worker only asks for it.
            self._maintain_due = True
            return
        now = now if now is not None else time.time()
        sync_id = sync.pending(self.home)
        if sync_id is None:
            self._upkeep(now, force)
            return
        # `timetrace agent sync`: drop the cached login verdicts and push
        # even an unchanged inventory, so a fresh login reaches Valley now.
        # Quota keeps its cadence: its upload is slow and unrelated to login.
        for name, adapter in self.adapters.items():
            billing = getattr(adapter, "billing", None)
            try:
                if billing is not None:
                    billing.verdict(force=True)
            except Exception as exc:
                self.log("sync: %s login check failed: %s" % (name, exc.__class__.__name__))
        self._health_due = True
        self._outbox_read_at = None
        self._last_inventory_base = self._last_inventory = None
        self._upkeep(now, force)
        pushed = self._last_inventory is not None
        runner_state.record(self.home, sync_id=sync_id, sync_pushed=pushed, sync_at=int(now))
        self.log("sync: %s" % ("pushed" if pushed else "push failed"))

    def _upkeep(self, now: float, force: bool) -> None:
        if self._unrecorded_sessions:
            self._record_run_sessions()
        self._refresh_work_session_retention(now)
        self._refresh_health(now)
        self._refresh_reset_credits(now)
        due = force or now - self._last_quota >= self.quota_interval
        if due:
            self._last_quota = now
            try:
                counts = self.report_quota_counts(now)
                self.log("quota: " + ", ".join("%s %d" % (p, n) for p, n in counts.items()))
                runner_state.record(self.home, quota_reported_at=int(now), quota_samples=sum(counts.values()))
            except Exception as exc:
                self.log("quota report failed: %s" % exc.__class__.__name__)
        if due or self._local_sessions_due:
            self._local_sessions_due = False
            self._start_local_sessions()
        if self._inventory is None:
            return
        if due or self._last_inventory_base is None:
            previous = self._last_inventory_base
            try:
                self._last_inventory_base = self._inventory()
            except Exception as exc:
                self.log("inventory build failed: %s" % exc.__class__.__name__)
                return
            # Login health is derived from the same zero-spend verdict as the
            # tools' flag; re-check it now so both reach Valley together
            # instead of the health snapshot lagging up to health_interval.
            if previous is not None and _zero_spend(previous) != _zero_spend(self._last_inventory_base):
                self._health_due = True
                self._refresh_health(now)
        elif not self.report_protocol:
            return
        # Between full rounds only the protocol-2 extras (pause, self-check,
        # sleep prevention) are compared, so a pause reaches Valley at once.
        current = self._last_inventory_base
        extras = None
        if self.report_protocol:
            self._refresh_outbox_health(now)
            extras = self.inventory_extras()
            if now < self._outbox_withheld_until:
                extras = _without_outbox(extras)
        # An unchanged protocol-2 inventory is still presence: Valley judges a computer alive by it.
        heartbeat_due = self.report_protocol and (self._last_inventory_push is None or
                                                  now - self._last_inventory_push >= self.heartbeat_interval)
        if (current, extras) != self._last_inventory or heartbeat_due:
            try:
                extras = self._push_inventory(current, extras, now)
                self._last_inventory = (current, extras)
                self._last_inventory_push = now
                runner_state.record(self.home, inventory_pushed_at=int(now), inventory_workspaces=len(current[0]),
                                    inventory_tools=len(current[1]),
                                    inventory_outbox_reported="outbox" in ((extras or {}).get("health") or {}))
                self.log("inventory pushed: %d workspaces, %d tools" % (len(current[0]), len(current[1])))
                self._note_login_works()
            except Exception as exc:
                self._note_cloud_error(exc, "inventory")
                if not isinstance(exc, LoginExpired):
                    self.log("inventory push failed: %s" % exc.__class__.__name__)

    def _refresh_work_session_retention(self, now: float) -> None:
        lookup = getattr(self.cloud, "work_session_retention", None)
        if not callable(lookup) or now - self._last_session_retention < 300:
            return
        self._last_session_retention = now
        batch = self.db.work_session_retention_ids(self._session_retention_after, 5)
        self._session_retention_after = batch[-1] if len(batch) == 5 else ""
        for session_id in batch:
            try:
                result = lookup(self.access_token(), session_id)
                release = isinstance(result, dict) and result.get("release") is True
            except CloudError as exc:
                # A missing session from Valley includes its structured
                # application error. A generic HTTP 404 can be an old server.
                release = exc.status == 404 and exc.code == 40400
            except Exception:
                continue
            if release:
                try:
                    lock = plan_lock(self.home, WORK_SESSION_PREFIX + session_id).acquire()
                except LockBusy:
                    continue
                try:
                    self.db.release_work_session(session_id)
                finally:
                    lock.release()

    def _put_inventory(self, current, extras) -> None:
        if extras is None:
            response = self.cloud.update_inventory(self.access_token(), *current)
        else:
            response = self.cloud.update_inventory(self.access_token(), *current, extras=extras)
        self._note_local_session_import(response)

    # ---- local AI session import (timetrace.local_sessions) ------------------
    def _note_local_session_import(self, response) -> None:
        """Valley's answer to the inventory carries the person's switch; anything but `true` (an older Valley says
        nothing) is off. Off stops a round that is running before its next file or batch."""
        enabled = isinstance(response, dict) and response.get(local_sessions.PREFERENCE) is True
        first = not self._local_session_known
        reported, effective = self._local_session_reported, self._local_session_import
        self._local_session_reported = self._local_session_import = enabled
        self._local_session_known = True
        if self._local_sessions is None:
            return
        if first or enabled != effective:
            runner_state.record(self.home, local_sessions="on" if enabled else "off")
        if first or enabled != reported:
            # Turned on: the first round starts at the next upkeep, not up to 5 minutes later. Valley saying on again
            # after an upload was refused as off is not a new switch: that waits for the quota timer.
            self._local_sessions_due = enabled
            self.log("local sessions: import %s" % ("on" if enabled else "off"))

    def _busy_since(self):
        """When the oldest running job started (None: nothing runs)."""
        with self._jobs_lock:
            return min(self._running_since.values()) if self._running_since else None

    def _start_local_sessions(self) -> None:
        """One import round on its own thread, so a large first scan never holds up the heartbeat, a claim or a run.
        Never two rounds at once; nothing at all while the switch is off."""
        if self._local_sessions is None or not self._local_session_import or self._login_expired:
            return
        if not callable(getattr(self.cloud, "post_local_sessions", None)):
            return
        running = self._local_sessions_thread
        if running is not None and running.is_alive():
            return
        try:
            thread = threading.Thread(target=self.import_local_sessions, name="timetrace-local-sessions", daemon=True)
            thread.start()
            self._local_sessions_thread = thread
        except Exception as exc:
            self.log("local sessions: round not started: %s" % exc.__class__.__name__)

    def import_local_sessions(self) -> Dict[str, Any]:
        """One round, on the calling thread (with a database connection of its own when that is not the loop's). Never
        raises: whatever goes wrong is one line in the log, and the files it did not finish are read again next round."""
        stats: Dict[str, Any] = {}
        db = None
        try:
            if threading.get_ident() != self._db_owner and getattr(self._db, "path", None) is not None:
                db = Database(self._db.path)
            stats = self._local_sessions.run(db or self.db, self._upload_local_sessions,
                                             enabled=lambda: self._local_session_import, busy_since=self._busy_since,
                                             pending_own=self._pending_run_sessions)
        except Exception as exc:
            stats = {"failed": exc.__class__.__name__}
        finally:
            if db is not None:
                try:
                    db.close()
                except Exception:
                    pass
        try:
            self._note_local_sessions(stats)
        except Exception:
            pass
        return stats

    def _upload_local_sessions(self, batch) -> Any:
        try:
            return self.cloud.post_local_sessions(self.access_token(), batch)
        except CloudError as exc:
            if exc.status == 403 and local_sessions.OFF_CODE in (getattr(exc, "reason", "") or "", str(exc)):
                # Off until an inventory answer says otherwise.
                self._local_session_import = False
                runner_state.record(self.home, local_sessions="off")
                raise local_sessions.ImportOff() from exc
            raise

    def _note_local_sessions(self, stats: Dict[str, Any]) -> None:
        """Counts only (never a path, id or title) to the log and to runner_state.json for `agent doctor`."""
        now = int(time.time())
        failed = stats.get("failed") or ""
        fields = {"local_sessions_round_at": now, "local_sessions_failed": failed or None,
                  "local_sessions_deferred": stats.get("deferred", 0)}
        if stats.get("uploaded"):
            fields.update(local_sessions_uploaded_at=now, local_sessions_uploaded=stats["uploaded"])
        runner_state.record(self.home, **fields)
        if failed or stats.get("uploaded") or stats.get("rejected") or stats.get("off"):
            self.log("local sessions: %d sent, %d read, %d not sent, %d deferred, %d refused%s%s" % (
                stats.get("uploaded", 0), stats.get("read", 0), stats.get("not_sent", 0), stats.get("deferred", 0),
                stats.get("rejected", 0), "; switched off" if stats.get("off") else "",
                "; upload failed: %s" % failed if failed else ""))

    def _push_inventory(self, current, extras, now: float):
        """Send the inventory; returns the extras that were sent. A Valley that refuses (400/422) an inventory carrying
        health.outbox gets the same one without it, so the computer keeps its inventory and presence either way."""
        try:
            self._put_inventory(current, extras)
            return extras
        except CloudError as exc:
            sent = _without_outbox(extras)
            if sent is extras or exc.status not in (400, 422) or exc.code == VERSION_REJECTED_CODE:
                raise
            self._outbox_withheld_until = now + OUTBOX_HEALTH_REFUSED_SECONDS
            self.log("inventory: Valley refused health.outbox (HTTP %d); sending without it" % exc.status)
        self._put_inventory(current, sent)
        return sent

    def _refresh_outbox_health(self, now: float) -> None:
        """Read the outbox summary, at most every OUTBOX_HEALTH_INTERVAL_SECONDS. A failed read must never stop the loop,
        a claim or an approval, and never becomes a zero: the summary is then left out of the inventory (not reported),
        the rest of the health stays, and the failure is logged and recorded once per change."""
        if self._outbox_read_at is not None and now - self._outbox_read_at < OUTBOX_HEALTH_INTERVAL_SECONDS:
            return
        self._outbox_read_at = now
        try:
            summary, problem = outbox_summary(self.db.remote_outbox_health()), None
        except Exception as exc:
            summary, problem = None, exc.__class__.__name__
        self._outbox_health = summary
        if problem == self._outbox_problem:
            return
        self._outbox_problem = problem
        runner_state.record(self.home, outbox_health="unavailable" if problem else "ok", outbox_health_error=problem,
                            outbox_health_changed_at=int(now))
        if problem:
            self.log("outbox health unavailable, not reported: %s" % problem)

    def inventory_extras(self) -> Dict[str, Any]:
        """The protocol-2 inventory fields (docs/remote-control-protocol.md §3/§4)."""
        extras = {"protocol_version": PROTOCOL_VERSION, "agent_version": __version__,
                  "accepting_local": not self.locally_paused(), "project_directories_version": 1}
        if self.remote_config is not None:
            extras["config_version"] = 3
            extras["config_receipt"] = (self.remote_config.cfg.get("_remote_configuration") or {}).get("operation_id", "")
            from timetrace.web_workspace import candidates
            extras["workspace_candidates"] = candidates(self.db)
        if self._health is not None:
            health = dict(self._health)
            health["sleep_prevention"] = self.sleep_state()
            if self._outbox_health is not None:
                health["outbox"] = dict(self._outbox_health)
            extras["health"] = health
        if self._reset_credits:
            extras["reset_credits"] = self._reset_credits
        return extras

    def sleep_state(self) -> str:
        active = self._sleep is not None and getattr(self._sleep, "active", lambda: False)()
        return "active" if active else "inactive"

    def locally_paused(self) -> bool:
        return pause.paused(self.home)

    def disk_blocked(self) -> bool:
        free = (self._health or {}).get("disk_free_gb")
        return isinstance(free, (int, float)) and free < DISK_ERROR_GB

    def _refresh_health(self, now: float) -> None:
        if self._health_check is None:
            return
        if not self._health_due and self._last_health is not None and now - self._last_health < self.health_interval:
            return
        self._health_due = False
        self._last_health = now
        try:
            health = self._health_check()
        except Exception as exc:
            self.log("self-check failed: %s" % exc.__class__.__name__)
            return
        if isinstance(health, dict):
            self._health = health
            runner_state.record(self.home, health=health, health_checked_at=int(now))

    def _refresh_reset_credits(self, now: float) -> None:
        if self._reset_credits_reader is None:
            return
        if self._last_reset_credits is not None and now - self._last_reset_credits < self.reset_credits_interval:
            return
        self._last_reset_credits = now
        try:
            entries = self._reset_credits_reader()
        except Exception as exc:
            self.log("reset credits read failed: %s" % exc.__class__.__name__)
            return
        if isinstance(entries, list):
            self._reset_credits = entries
            runner_state.record(self.home, reset_credits=entries)

    def _note_cloud_error(self, exc: Exception, where: str) -> None:
        if self._note_login_expired(exc):
            return
        if where == "renew":
            self.log("renew failed: %s: %s" % (type(exc).__name__, str(exc)[:200]))
        if isinstance(exc, CloudError) and exc.code == VERSION_REJECTED_CODE:
            audit.record(self.home, "version_rejected", where=where, message=str(exc)[:200])

    def _note_login_expired(self, exc: Exception) -> bool:
        """True when `exc` says Valley refused the refresh credential. The first one is logged; later ones (every call
        that needs a token fails the same way, without asking Valley again for a while) are not."""
        if not isinstance(exc, LoginExpired):
            return False
        with self._login_lock:
            first, self._login_expired = not self._login_expired, True
        if first:
            self.log(LOGIN_EXPIRED_LOG)
        return True

    def _note_login_works(self) -> None:
        """A request with a fresh token succeeded: after an expired login (a new `timetrace cloud login`), say so once."""
        with self._login_lock:
            restored, self._login_expired = self._login_expired, False
        if restored:
            self.log(LOGIN_RESTORED_LOG)

    def run_once(self) -> str:
        if self.remote_config is not None and self.remote_config(self, False):
            return "idle"
        claim = self._next_claim()
        if isinstance(claim, str):
            return claim
        return self.handle(claim)

    def _next_claim(self):
        """A claim, or "revoked" (Valley refused the access token) / "login_expired" (Valley refused the refresh
        credential: `timetrace cloud login`) / "unpaired" / "idle" / "paused" (local pause, running jobs continue) /
        "disk_full" (self-check error)."""
        try:
            try:
                self.flush_outbox()
            except CloudError as exc:
                # Already logged by the flush; a refused batch never stops claiming.
                if exc.status != 409:
                    raise
            if self.locally_paused():
                return "paused"
            if self.disk_blocked():
                return "disk_full"
            token = self.access_token()
            offers = self.db.git_resume_offers()
            claim = self.cloud.claim(token, git_resume=offers) if offers else self.cloud.claim(token)
        except CloudError as exc:
            if exc.status == 401:
                self._on_revoked()
                if self._note_login_expired(exc):
                    return "login_expired"
                if not getattr(self, "_auth_failure_reported", False):
                    self.log("刻迹连接授权失败，已暂停领取任务；保留本机凭据并尝试刷新登录。此状态不代表电脑断网或已解绑。")
                    self._auth_failure_reported = True
                return "revoked"
            raise
        except RuntimeError as exc:
            if "not paired" in str(exc):
                return "unpaired"
            raise
        self._auth_failure_reported = False
        self._note_login_works()
        return claim or "idle"

    @staticmethod
    def _first_free(locks):
        """The first lock of `locks` that can be taken. A lock with a crash
        fence is skipped (it stays fenced for manual recovery); only when none
        is free does a fence surface, as UnclearedOwner, so the daemon log
        names it."""
        busy = fenced = None
        for lock in locks:
            try:
                return lock.acquire()
            except UnclearedOwner as exc:
                fenced = fenced or exc
            except LockBusy as exc:
                busy = exc
        raise fenced or busy

    def _acquire_slot(self, tool: str = None):
        """One of the tool's own slots (when `tool` is given and per-tool
        limits are configured), then the first free coding slot of
        max_parallel. Both are held until release(); a failure never leaves
        the first one taken. Raises ToolBusy / LockBusy / UnclearedOwner."""
        held = []
        if tool is not None and self.max_parallel_per_tool is not None:
            limit = self.max_parallel_per_tool.get(tool, 1)
            try:
                held.append(self._first_free([tool_slot_lock(self.home, tool, i) for i in range(limit)]))
            except LockBusy as exc:
                raise ToolBusy(tool, exc) from exc
        try:
            # The local queue can share only overall slot zero across Runner versions and config changes.
            # Prefer the other slots for cloud work, but use zero too if it is the only free one.
            slots = [coding_slot_lock(self.home, i) for i in range(1, self.max_parallel)]
            slots.append(coding_slot_lock(self.home))
            held.append(self._first_free(slots))
        except BaseException:
            for lock in held:
                lock.release()
            raise
        return _Slots(held)

    @staticmethod
    def _busy(job_id, exc) -> str:
        """The outcome of a job deferred because no slot was free."""
        what = "tool busy: %s" % exc.tool if isinstance(exc, ToolBusy) else "runner busy"
        cause = exc.cause if isinstance(exc, ToolBusy) else exc
        return "job %s → deferred (%s)" % (job_id, what) + ("; " + str(cause) if isinstance(cause, UnclearedOwner) else "")

    def _acquire_workspace(self, path, deadline):
        """The workspace lock, waiting up to workspace_wait seconds (never past
        the lease) while another job prepares its worktree."""
        until = min(time.time() + self.workspace_wait, deadline)
        while True:
            try:
                return workspace_lock(self.home, path).acquire()
            except UnclearedOwner:
                raise
            except LockBusy:
                if time.time() + .2 >= until:
                    raise
                time.sleep(.2)

    def handle(self, claim) -> str:
        job = claim["job"]
        job_id = job["id"]
        existing = self.db.get_remote_claim(job_id)
        work_session = job.get("work_session_id") or ""
        mode = job.get("work_session_mode") or ""
        if work_session or mode or job.get("work_session_turn_id") or job.get("work_session_message_id"):
            identities = (work_session, job.get("work_session_turn_id"), job.get("work_session_message_id"))
            native = job.get("provider_session_id") or ""
            if (not all(isinstance(key, str) and SESSION_ID.fullmatch(key) for key in identities)
                    or not isinstance(native, str) or (native and not SESSION_ID.fullmatch(native))
                    or mode not in ("execute", "chat")
                    or (job.get("kind") or "task") != ("task_chat" if mode == "chat" else "task")
                    or (mode == "chat" and not native)):
                return self._fail(claim, "invalid work session job", "rejected")
        elif job.get("kind") == "task_chat":
            return self._fail(claim, "work session required for task chat", "rejected")
        checkpoint_key = WORK_SESSION_PREFIX + work_session if work_session else job.get("plan_id") or job_id
        if job.get("status") == "cancelled" or job.get("desired_action") == "cancel":
            self.db.save_remote_claim(claim)
            return self._blocked(claim, checkpoint_key, "cancelled", seq=2 if existing else 1)
        if (existing and existing["attempt_id"] == claim["attempt_id"]
                and existing["state"] in ("launching", "running", "reported")):
            return "job %s → duplicate ignored" % job_id
        self.db.save_remote_claim(claim)  # durable before any local process starts
        if job.get("kind") in ("import_parse", "planning"):
            # No workspace: the run reads nothing on this computer.
            return self._import_parse(claim)
        workspace = self.db.get_workspace(job.get("workspace_id"))
        from . import project_directories
        kind = job.get("kind") or "task"
        project_root = workspace and workspace.get("kind") == folder.PROJECT_ROOT
        try:
            if project_root:
                workspace = project_directories.resolve(
                    workspace, job.get("project_directory"),
                    allow_missing=kind == "task" and not job.get("resume_of_job_id")
                    and not self.db.plan_started(job.get("plan_id") or job_id)
                    and not self.db.get_checkpoint(checkpoint_key) and not job.get("provider_session_id"))
            elif job.get("project_directory") is not None:
                raise ValueError("project directory requires project root")
        except (ValueError, TypeError, KeyError):
            self._report(claim, [{"seq": 1, "type": "failed", "message": "project directory unavailable or unsafe"}])
            self.db.update_remote_claim(job_id, "reported")
            return "job %s → rejected (project directory unavailable or unsafe)" % job_id
        registered = Path(workspace["path"]) if workspace else None
        ws_kind = (workspace or {}).get("kind") or folder.GIT
        pending_child = project_root and kind == "task" and registered and not registered.exists()
        # A git workspace must still be a repository; a folder workspace only
        # a directory (and only when it was registered as one).
        if (not registered or (not pending_child and not registered.is_dir())
                or str(registered.resolve()) != workspace["path"]
                or ws_kind not in (folder.GIT, folder.FOLDER)
                or (ws_kind == folder.GIT and not pending_child and not worktree.is_git_repo(workspace["path"]))):
            self._report(claim, [{"seq": 1, "type": "failed", "message": "unknown workspace"}])
            self.db.update_remote_claim(job_id, "reported")
            return "job %s → rejected (unknown workspace)" % job_id
        if kind not in JOB_KINDS:
            self._report(claim, [{"seq": 1, "type": "failed", "message": "unsupported job kind"}])
            self.db.update_remote_claim(job_id, "reported")
            return "job %s → rejected (unsupported job kind)" % job_id
        self.home.joinpath("logs").mkdir(parents=True, exist_ok=True)
        # The job id comes from the server: keep it from naming a path.
        log_file = str(self.home / "logs" / ("remote-%s.log" % _safe_id(job_id)))
        if kind in ("check", "operations_check"):
            # A locally registered command; no AI tool is involved.
            return self._check_job(claim, workspace, log_file)
        if kind == "dev_status":
            # Fixed read-only git / gh reads; no AI tool is involved.
            return self._dev_status_job(claim, workspace)
        provider = job.get("provider")
        adapter = self.adapters.get(provider)
        if adapter is None:
            self._report(claim, [{"seq": 1, "type": "failed", "message": "tool unavailable"}])
            self.db.update_remote_claim(job_id, "reported")
            return "job %s → rejected (tool unavailable)" % job_id
        if work_session and (ws_kind != folder.GIT or adapter_capabilities(adapter).get("can_interact") is not True
                             or not callable(getattr(adapter, "work_session", None))):
            return self._fail(claim, "interactive session requires a supported provider and a Git workspace", "rejected")
        if kind == "chat_turn":
            return self._chat_turn(claim, workspace, adapter, log_file)
        if kind == "review_turn":
            return self._review_turn(claim, workspace, adapter, log_file)
        if ws_kind == folder.FOLDER and not (callable(getattr(adapter, "start_folder", None))
                                             and callable(getattr(adapter, "resume_folder", None))):
            self._report(claim, [{"seq": 1, "type": "failed", "message": "folder workspace unsupported"}])
            self.db.update_remote_claim(job_id, "reported")
            return "job %s → rejected (folder workspace unsupported)" % job_id

        plan_key = checkpoint_key
        deadline = self._deadline(claim)
        reason = self._gate(adapter, job, deadline)
        if reason:
            return self._blocked(claim, plan_key, reason)

        # Hold the slot and plan locks through preparation, execution and
        # durable checkpoint/terminal event persistence. The workspace lock
        # covers a git worktree's preparation (shared .git writes) and a
        # folder workspace's whole run. A crashed owner leaves a persistent fence.
        try:
            slot = self._acquire_slot(provider)
        except LockBusy as exc:
            return self._busy(job_id, exc)
        try:
            plan = plan_lock(self.home, plan_key).acquire()
        except LockBusy as exc:
            slot.release()
            return "job %s → deferred (plan busy)" % job_id + ("; " + str(exc) if isinstance(exc, UnclearedOwner) else "")
        try:
            ws_lock = self._acquire_workspace(workspace["path"], deadline)
        except LockBusy as exc:
            plan.release()
            slot.release()
            return "job %s → deferred (workspace busy)" % job_id + ("; " + str(exc) if isinstance(exc, UnclearedOwner) else "")
        deliver_after_release = []  # _execute_tracked appends when a terminal event waits for the locks to go
        try:
            # Another job for this Plan may have finished between claim and
            # lock acquisition. Recovery evidence is authoritative only here.
            try:
                checkpoint = self.db.get_checkpoint(plan_key)
            except (TypeError, ValueError, KeyError):
                return self._blocked(claim, plan_key, "checkpoint unreadable; manual recovery required", event_type="failed")
            latest = self.db.get_remote_claim(job_id)
            if "git_resume_attempt_id" in claim:
                prior = claim["git_resume_attempt_id"]
                valid = (not checkpoint and not work_session and kind == "task" and job.get("plan_id")
                         and existing and existing["state"] == "fenced" and existing["lease_epoch"] == 1
                         and prior == existing["attempt_id"] and claim["lease_epoch"] == 2
                         and claim["attempt_id"] != prior and existing["prompt"] == job["prompt"]
                         and existing["workspace_id"] == job["workspace_id"]
                         and existing["tool_id"] == job["tool_profile_id"] and not job.get("recovery_confirmed")
                         and not job.get("resume_of_job_id") and latest["attempt_id"] == claim["attempt_id"])
                try:
                    saved = self.db.take_git_resume(job_id, prior) if valid else None
                except (TypeError, ValueError, KeyError):
                    saved = None
                if (not saved or saved.job_id != job_id or saved.attempt_id != prior
                        or saved.reason != "lease_interrupted" or saved.plan_id != plan_key):
                    return self._blocked(claim, plan_key, "checkpoint lease identity mismatch", event_type="failed")
                checkpoint = saved
            if checkpoint:
                if checkpoint.plan_id != plan_key:
                    reason = "checkpoint plan identity differs from stored key"
                else:
                    reason = checkpoint_problem(checkpoint, provider, job["tool_profile_id"],
                                                workspace["path"], adapter_capabilities(adapter).get("can_resume") is True)
                if not reason and work_session and job.get("provider_session_id") != checkpoint.provider_session_id:
                    reason = "checkpoint provider session differs from requested session"
                if reason:
                    return self._blocked(claim, plan_key, reason, checkpoint)
            elif work_session and job.get("provider_session_id"):
                return self._blocked(claim, plan_key, "work session checkpoint missing; manual recovery required")
            elif ((existing and existing["state"] != "claimed") or (latest and latest["state"] != "claimed")
                  or (self.db.plan_started(plan_key) and job.get("recovery_confirmed") is not True)):
                # Reported as failed: Valley lets the person retry a failed run
                # once they confirm the earlier one stopped.
                return self._blocked(claim, plan_key, "checkpoint missing for previously started job; manual recovery required",
                                     event_type="failed")
            elif self.db.plan_started(plan_key):
                # The person confirmed in Valley that the Plan's earlier run has
                # stopped and chose to run it again from the start.
                self.log("job %s: earlier run of plan %s confirmed stopped; starting afresh" % (job_id, plan_key))
            if project_root:
                try:
                    project_directories.prepare(workspace)
                    if workspace["kind"] == folder.FOLDER and not (
                            callable(getattr(adapter, "start_folder", None))
                            and callable(getattr(adapter, "resume_folder", None))):
                        raise ValueError("folder workspace unsupported")
                except ValueError:
                    self._report(claim, [{"seq": 1, "type": "failed", "message": "project directory preparation failed"}])
                    self.db.update_remote_claim(job_id, "reported")
                    return "job %s → rejected (project directory preparation failed)" % job_id
            return self._execute(claim, workspace, adapter, checkpoint, plan_key, log_file, deadline, ws_lock,
                                 deliver_after_release)
        finally:
            ws_lock.release()
            plan.release()
            slot.release()
            if deliver_after_release:
                try:
                    self.flush_outbox()  # failures stay queued for the next flush
                except Exception:
                    pass
                self.maintain(force=True)

    @staticmethod
    def _deadline(lease):
        try:
            # Go RFC3339Nano emits 1–9 fractional digits. Python 3.9 accepts
            # only 3 or 6; truncate nanoseconds (never extend authority) and
            # pad to microseconds before parsing the unchanged timezone.
            value = re.sub(r"\.(\d{1,9})(?=Z$|[+-]\d{2}:\d{2}$)",
                           lambda match: "." + match.group(1)[:6].ljust(6, "0"),
                           lease["lease_expires_at"])
            deadline = datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
            policy_end = lease.get("job", {}).get("autonomy_deadline")
            if policy_end:
                deadline = min(deadline, Agent._deadline({"lease_expires_at": policy_end}))
            return deadline
        except (KeyError, TypeError, ValueError, AttributeError):
            return 0.0

    def _gate(self, adapter, job, deadline):
        from .routing import problem
        routing_problem = problem(adapter, job)
        if routing_problem:
            return routing_problem
        cancelled = job.get("status") == "cancelled" or job.get("desired_action") == "cancel"
        zero_spend = False
        if not cancelled and deadline > time.time():
            # A fresh status probe, bounded by this lease (billing.status_timeout):
            # longer than its default while the lease less the hold margin affords
            # it, never past the lease itself. It must still answer "verified". A
            # cancel, or a lease that lapsed (also during the routing read), blocks
            # without starting it.
            with probe_budget(deadline, RENEW_HOLD_MARGIN_SECONDS):
                zero_spend = self._zero_spend(adapter, job)
        reason = deny_reason(DispatchGate(
            cancelled=cancelled,
            # Judged after the probe: a probe that outlived the lease cannot pass.
            lease_valid=deadline > time.time(), runner_online=True, dependencies_ready=True,
            zero_spend_verified=zero_spend,
        ))
        if reason:
            return reason
        capabilities = adapter_capabilities(adapter)
        if deadline <= time.time():
            return "lease_expired"  # the capability read (it may read the Keychain) outlived the lease
        if capabilities.get("can_dispatch") is not True:
            return "dispatch_unavailable"
        if job.get("work_session_id") and capabilities.get("can_interact") is not True:
            return "interactivity_unavailable"
        return ""

    @staticmethod
    def _transient_cloud_error(exc) -> bool:
        """True only for a clearly temporary network failure: a connection or
        timeout OSError, or HTTP 502/503/504. Any other HTTP answer (401, 403,
        409, ...) is a decision by Valley and never counts."""
        if isinstance(exc, CloudError):
            return exc.status in (502, 503, 504)
        if isinstance(exc, (PermissionError, FileNotFoundError, FileExistsError,
                            IsADirectoryError, NotADirectoryError)):
            return False  # a local file problem, not a network outage
        return isinstance(exc, OSError) and not hasattr(exc, "code")  # urllib HTTPError carries a status

    def _renew(self, claim, adapter, deadline, gate=None, control=None, hold_input=None, transient=None):
        """`gate(deadline)` → block reason; default: the AI job gate. A
        protocol-2 response's controls[] / approvals[] go to `control`; appended
        instructions stay with Valley while `hold_input()` (the gate passed on a
        reused login answer, see _renew_running). A `transient` list receives
        True when the request failed with a temporary network error."""
        job = claim["job"]
        session = bool(job.get("work_session_id"))
        gate = gate or (lambda at: self._gate(adapter, job, at))
        # Once a lease expires the old owner cannot regain execution authority.
        reason = (self._stop_reason() if session else "") or gate(deadline)
        if reason:
            if session and control is not None:
                control.authorize_provider_input(0)
            return deadline, reason
        done = threading.Event()
        answer = []
        def request():
            try:
                # Fetching the token is local work: its failures are never a network outage.
                try:
                    token = self.access_token()
                except Exception as exc:
                    self._note_cloud_error(exc, "renew")
                    return
                try:
                    answer.append(self.cloud.renew(token, claim["attempt_id"], claim["lease_epoch"]))
                except Exception as exc:
                    if transient is not None and self._transient_cloud_error(exc):
                        transient.append(True)
                    self._note_cloud_error(exc, "renew")
            finally:
                done.set()
        # A blocked HTTP/credential call must not hold the writer past expiry.
        # The abandoned daemon can finish its request but cannot grant a lease
        # or mutate the claim after this wait has failed.
        threading.Thread(target=request, daemon=True).start()
        if not done.wait(max(0, deadline - time.time())):
            return deadline, "lease_expired"
        lease = answer[0] if answer else None
        if not isinstance(lease, dict):
            return deadline, "lease renewal failed"
        if session:
            return self._renew_work_session(claim, deadline, gate, control, lease)

        if lease.get("desired_action") == "cancel":
            claim["job"]["desired_action"] = "cancel"
        if control is not None:
            if hold_input is not None and hold_input():
                control.apply_lease(lease, hold_input=True)
            else:
                control.apply_lease(lease)
        renewed = self._deadline(dict(lease, job=claim["job"]))
        # Include time spent in the renewal request: a late response cannot
        # bridge an interval in which this owner no longer held a lease.
        if time.time() >= deadline and claim["job"].get("desired_action") != "cancel":
            return deadline, "lease_expired"
        return renewed, gate(renewed)

    def _renew_work_session(self, claim, deadline, gate, control, lease):
        job = claim["job"]
        if ("attempt_id" in lease and lease["attempt_id"] != claim["attempt_id"]
                or "lease_epoch" in lease and (type(lease["lease_epoch"]) is not int
                                               or lease["lease_epoch"] != claim["lease_epoch"])):
            if control is not None:
                control.authorize_provider_input(0)
            return deadline, LEASE_OWNER_CHANGED
        if lease.get("desired_action") == "cancel":
            job["desired_action"] = "cancel"
        renewed = self._deadline(dict(lease, job=job))
        local_cancel = (control is not None and control.cancel_event.is_set() and not control.interrupted)
        # Until this gate passes, authority ends with the earlier lease: the gate
        # (and the login check in it) is judged and bounded by that, so it cannot
        # run past the old lease and then bridge the gap.
        reason = self._stop_reason() or ("cancelled" if local_cancel else "") or gate(min(deadline, renewed))
        if job.get("desired_action") == "cancel" or job.get("status") == "cancelled":
            reason = "cancelled"
        if min(deadline, renewed) <= time.time() and not reason:
            reason = "lease_expired"
        if reason:
            if control is not None:
                control.authorize_provider_input(0)
            return min(deadline, renewed) if reason == "lease_expired" else deadline, reason
        if control is not None:
            control.authorize_provider_input(renewed)
            if not control.cancel_event.is_set():
                control.apply_lease(lease)
        return renewed, ""

    def _blocked(self, claim, plan_key, reason, checkpoint=None, seq=1, observed_at=None, note="", event_type="waiting_input",
                 result=None):
        """`note`: a folder run changed files outside its output directory
        before it was stopped; named in the event and never resumable.
        `event_type`: "failed" for a block only a person's retry resolves.
        `result`: the run's, when one ended; the event carries its usage."""
        cancelled = reason == "cancelled"
        if (cancelled and not claim["job"].get("work_session_id")) or note:
            self.db.delete_checkpoint(plan_key)
        elif checkpoint and checkpoint.plan_id == plan_key:
            # The database lookup key is trusted; malformed embedded identity
            # must not redirect a write or prevent the waiting_input event.
            checkpoint.reason = reason
            self.db.save_checkpoint(checkpoint)
        event_type = "cancelled" if cancelled else event_type
        message = "dispatch blocked: %s" % reason + ("; " + note if note else "")
        self._report(claim, [usage.attach({"seq": seq, "type": event_type, "message": message,
                                           "observed_at": observed_at or self._observed_now()}, result)])
        self.db.update_remote_claim(claim["job"]["id"], "reported")
        if cancelled:
            return "job %s → cancelled" % claim["job"]["id"]
        if reason.startswith("checkpoint") and not note:
            return "job %s → %s (%s)" % (claim["job"]["id"], event_type, reason)
        return "job %s → blocked (%s)" % (claim["job"]["id"], reason)

    def _inheritance_refused(self, claim, message, seq=1):
        """A task that must inherit a version could not be brought to it before
        the AI started (timetrace.inheritance): `failed` with the actionable
        message. Nothing ran, nothing was moved, and a checkpoint is kept as
        it was for the person's next step; no retry is scheduled here."""
        job_id = claim["job"]["id"]
        self.log("job %s: version inheritance check failed before the run; nothing started" % job_id)
        self._report(claim, [{"seq": seq, "type": "failed", "message": message,
                              "observed_at": self._observed_now()}])
        self.db.update_remote_claim(job_id, "reported")
        return "job %s → failed" % job_id

    def _fenced(self, job_id, plan_key, reason, note=""):
        """The lease was lost after the spawn: no event can be sent under it.
        A folder run's changes outside its output directory are logged."""
        if not plan_key.startswith(WORK_SESSION_PREFIX):
            self.db.delete_checkpoint(plan_key)
        self.db.update_remote_claim(job_id, "fenced")
        outcome = "job %s → fenced (%s)" % (job_id, reason)
        if note:
            outcome += "; " + note
            self.log(outcome)
        return outcome

    def _execute(self, claim, workspace, adapter, checkpoint, plan_key, log_file, deadline, ws_lock=None,
                 deliver_after_release=None):
        job = claim["job"]
        job_id = job["id"]
        resuming = checkpoint is not None
        session_id = checkpoint.provider_session_id if resuming else str(uuid.uuid4())
        if not resuming:
            # Before the spawn: a Claude session started under this id is a run, never imported as a local session.
            try:
                self.db.record_provider_session(session_id)
            except Exception:
                pass
        # Reuse the original execution worktree even if recovery has a new job id.
        execution_job = checkpoint.job_id if resuming else job_id
        local_id = local_task_id(execution_job)
        reason = self._stop_reason() or self._gate(adapter, job, deadline)
        if reason:
            return self._blocked(claim, plan_key, reason, checkpoint)
        cancel_event = threading.Event()
        cancel_event.git_stopped = False  # set only by a process supervisor after observing an empty group
        cancel_event.git_term_143 = False  # set only when that supervisor itself sent SIGTERM and saw exit 143
        # Protocol 2: interrupt / append / approvals for this task run.
        work_session = job.get("work_session_id")
        control = RunControl(
            job_id, self.home, cancel_event, user_home=self.user_home, log=self.log,
            turn_id=job.get("work_session_turn_id") or "", message_id=job.get("work_session_message_id") or "",
            approvals_enabled=job.get("work_session_mode") != "chat",
            reserve_input=(lambda key: self.db.reserve_work_session_input(work_session, key)) if work_session else None,
            observe=self._observed_now if work_session else None,
            input_gate=(lambda at: not (self._stop_reason() or self._gate(adapter, job, at))) if work_session else None,
        )
        if work_session:
            control.authorize_provider_input(deadline)
        control.started = False
        self._track(cancel_event)
        with self._controls_lock:
            self._controls[claim["attempt_id"]] = control
        pump = ApprovalPump(self, claim, control).start()
        try:
            return self._execute_tracked(claim, workspace, adapter, checkpoint, plan_key, log_file,
                                         deadline, ws_lock, cancel_event, resuming, session_id,
                                         execution_job, local_id, control, deliver_after_release)
        finally:
            control.close()
            pump.stop()
            with self._controls_lock:
                self._controls.pop(claim["attempt_id"], None)
            self._note_run_session(cancel_event, getattr(control, "provider_session_id", None))
            self._untrack(cancel_event)

    def _renew_running(self, claim, adapter, deadline, control):
        """Renew while the AI process runs. A failed request or gate check is
        retried while the lease still has RENEW_HOLD_MARGIN_SECONDS left; a
        cancel, a runner stop or a lease about to lapse stops the run. Every
        hold and stop is logged with its reason, the login check's fixed reason
        category and how long the attempt took; so is a slow renewal that worked."""
        since, started = time.time(), time.monotonic()
        job = claim["job"]

        reused = [False]

        def renewal_gate(at):
            # The AI process already runs under a verified login: a status command that only times out in this gate
            # may be answered by a recent verified answer (billing.reuse_recent_answer). Only the gate itself: new
            # provider input that the renewed lease releases is checked outside it (work sessions), or held while
            # the gate before it stood on a reused answer (instructions appended to a task run; _renew).
            with reuse_recent_answer() as scope:
                reason = self._gate(adapter, job, at)
            reused[0] = scope.used
            return reason
        renewed, reason = self._renew(claim, adapter, deadline, renewal_gate, control, hold_input=lambda: reused[0])
        took = time.monotonic() - started
        if not reason:
            if took >= SLOW_RENEW_LOG_SECONDS:
                self.log("job %s: renewal took %.1fs%s" % (job["id"], took, self._login_check_note(adapter, since)))
            return renewed, ""
        hard = (reason in ("cancelled", STOPPED, LEASE_OWNER_CHANGED) or job.get("desired_action") == "cancel"
                or job.get("status") == "cancelled")
        left = renewed - time.time()
        note = (self._login_check_note(adapter, since) if reason == "billing_unverified" else "") + (
            "; renewal attempt %.1fs" % took)
        if not hard and left > RENEW_HOLD_MARGIN_SECONDS:
            self.log("job %s: renewal held (%s); retrying, %.0fs of lease left%s" % (job["id"], reason, left, note))
            return renewed, ""
        self.log("job %s: stopping the run: %s%s" % (job["id"], reason, note))
        return renewed, reason

    @staticmethod
    def _login_check_note(adapter, since) -> str:
        """"; billing check <verified | fixed reason category>[ after N.Ns]" for
        the login check this attempt (started at epoch `since`) ran, "; billing
        check not_run" when it ran none (billing.log_summary). Reads the
        adapter's latest verdict; never runs a check, never logs free text."""
        last = getattr(getattr(adapter, "billing", None), "last", None)
        try:
            verdict = last() if callable(last) else None
            if not verdict.verified_at >= since:
                verdict = None
        except Exception:
            verdict = None
        return "; billing check " + log_summary(verdict)

    def _renew_wait(self, reason, deadline, control=None):
        """Seconds until the next lease renewal (Valley's renew_after_seconds
        while a protocol-2 job runs)."""
        if reason:
            return self.heartbeat_interval
        wait = min(self.heartbeat_interval, max(.001, (deadline - time.time()) / 2))
        if control is not None and control.renew_after:
            wait = min(wait, control.renew_after)
        return wait

    @staticmethod
    def _run_prompt(job, resuming):
        """A job that continues an interrupted one (`resume_of_job_id`)
        resumes the session with the user's note instead of the task again."""
        if resuming and job.get("resume_of_job_id"):
            note = job.get("resume_note")
            note = note.strip() if isinstance(note, str) else ""
            return RESUME_PROMPT + (RESUME_NOTE + note if note else "")
        return job["prompt"]

    def _mcp_access(self, claim, adapter, in_folder):
        """The TimeTrace MCP access this claim carries, for an execution run in a worktree whose tool can use it; None
        otherwise (and one line in the log saying why, with neither the token nor any part of the address). Folder runs
        never get it: they run with no MCP server at all."""
        if in_folder or not isinstance(claim, dict) or claim.get("mcp") is None:
            return None
        if getattr(adapter, "supports_mcp", False) is not True:
            self.log(skip_note("this tool's adapter does not take it"))
            return None
        access, reason = parse_claim(claim, cloud_base_url=getattr(self.cloud, "base_url", None))
        if access is None:
            self.log(skip_note(reason))
        return access

    def _execute_tracked(self, claim, workspace, adapter, checkpoint, plan_key, log_file, deadline,
                         ws_lock, cancel_event, resuming, session_id, execution_job, local_id, control=None,
                         deliver_after_release=None):
        job = claim["job"]
        job_id = job["id"]
        running_announced = False
        observed_end = None
        spawned = False
        reason = ""
        in_folder = workspace.get("kind") == folder.FOLDER
        out_name = folder.output_name(job, plan_key) if in_folder else ""
        before = None
        checked = {}
        workflow_input = {"head": job.get("input_head", "")}
        execution_path = None
        prepared_branch = ""
        branch = None
        interactive = control is not None and getattr(adapter, "interactive_runs", False) is True
        work_session = bool(job.get("work_session_id"))
        read_only = job.get("work_session_mode") == "chat"
        # Verified version inheritance (timetrace.inheritance): read once, the
        # same value for the start and for the delivery check. A read-only
        # chat turn moves nothing and delivers no version.
        required = ""
        verified_output = ""
        if not read_only:
            try:
                required = inheritance.required_base(job)
                if required and in_folder:
                    raise inheritance.InheritanceError(inheritance.FOLDER)
            except inheritance.InheritanceError as exc:
                return self._inheritance_refused(claim, str(exc))

        def retain_session(sid, baseline=None):
            if not (isinstance(sid, str) and SESSION_ID.fullmatch(sid)):
                raise ValueError("provider did not confirm a native session")
            if checkpoint and sid != checkpoint.provider_session_id:
                raise ValueError("provider resumed a different native session")
            if baseline is None:
                worktree.verify_metadata(execution_path, workspace["path"])
                worktree.verify_branch(execution_path, prepared_branch)
                head, dirty_digest = worktree.snapshot(execution_path)
            else:
                head, dirty_digest = baseline
            if read_only and (head, dirty_digest) != (checkpoint.git_head, checkpoint.dirty_paths_digest):
                raise ValueError("read-only work session changed the worktree")
            self.db.save_checkpoint(Checkpoint(
                plan_id=plan_key, job_id=execution_job, attempt_id=claim["attempt_id"],
                tool_profile_id=job["tool_profile_id"], provider=job["provider"],
                provider_session_id=sid, canonical_workspace=workspace["path"],
                execution_path=execution_path, git_head=head, dirty_paths_digest=dirty_digest,
                output_path=str(Path(log_file).resolve()), last_output_offset=Path(log_file).stat().st_size,
                completed_criteria=[], side_effect_summary="", reason="work_session", branch=prepared_branch,
            ))

        def abort_note():
            """Once the tool was spawned in a folder workspace, the change
            check runs on every exit path (stop, cancel, fence, crash)."""
            if not (in_folder and spawned and before is not None):
                return ""
            if "note" not in checked:
                try:
                    checked["note"] = self._folder_problem(workspace["path"], out_name, before)[0]
                except Exception as exc:
                    checked["note"] = "文件夹改动检查失败：%s" % exc.__class__.__name__
            return checked["note"]

        def user_interrupted():
            """The phone's interrupt took effect (not a cancel or a stop)."""
            return (control is not None and control.interrupted and not reason and not self._stop.is_set()
                    and job.get("desired_action") != "cancel" and job.get("status") != "cancelled")

        def interrupted(result):
            """Report `interrupted_by_user`: the process group is gone, the
            worktree / branch stay, and a checkpoint lets a resume job
            continue the same session."""
            terminal_seq = 2 if running_announced else 1
            note = abort_note()
            if note:
                # A folder run that wrote outside its output directory is a
                # failure whatever stopped it, and never resumable.
                self.db.delete_checkpoint(plan_key)
                self._report(claim, [usage.attach({"seq": terminal_seq, "type": "failed", "message": note,
                                                   "observed_at": observed_end or self._observed_now()}, result)])
                self.db.update_remote_claim(job_id, "reported")
                return "job %s → failed" % job_id
            sid = (control.provider_session_id if work_session else getattr(result, "session_id", None)) or ""
            if not (isinstance(sid, str) and SESSION_ID.fullmatch(sid)):
                sid = ""
            if not work_session and spawned and execution_path:
                try:
                    if in_folder:
                        head, dirty_digest = FOLDER_HEAD, folder.digest(execution_path)
                    else:
                        # Git runs here unsandboxed in a directory the model could write.
                        worktree.verify_metadata(execution_path, workspace["path"])
                        head, dirty_digest = worktree.snapshot(execution_path)
                    self.db.save_checkpoint(Checkpoint(
                        plan_id=plan_key, job_id=execution_job, attempt_id=claim["attempt_id"],
                        tool_profile_id=job["tool_profile_id"], provider=job["provider"],
                        provider_session_id=sid, canonical_workspace=workspace["path"],
                        execution_path=execution_path, git_head=head, dirty_paths_digest=dirty_digest,
                        output_path=str(Path(log_file).resolve()), last_output_offset=Path(log_file).stat().st_size,
                        completed_criteria=[], side_effect_summary="", reason="interrupted_by_user",
                        branch="" if in_folder else (branch or ""),
                    ))
                except Exception as exc:
                    # Still an interrupt; a resume then stops for manual recovery.
                    self.db.delete_checkpoint(plan_key)
                    self.log("job %s: checkpoint after interrupt failed: %s" % (job_id, exc.__class__.__name__))
            elif not work_session and checkpoint is not None and checkpoint.plan_id == plan_key:
                checkpoint.reason = "interrupted_by_user"
                self.db.save_checkpoint(checkpoint)
            event = {"seq": terminal_seq, "type": "interrupted_by_user", "message": INTERRUPTED_MESSAGE,
                     "observed_at": observed_end or self._observed_now()}
            if not in_folder and prepared_branch and not read_only:
                event["branch"] = prepared_branch
            if sid:
                event["provider_session_id"] = sid
            self._report(claim, [usage.attach(event, result)])
            self.db.update_remote_claim(job_id, "reported")
            if getattr(result, "samples", None):
                self._post_samples(job["provider"], adapter, result.samples)
            self.maintain(force=True)
            return "job %s → interrupted" % job_id

        try:
            with _job_pool(cancel_event) as pool:
                if in_folder:
                    # No worktree, branch or commit: the task's own directory.
                    preparation = pool.submit(lambda: (folder.prepare_output(workspace["path"], out_name), ""))
                else:
                    # Sub-task jobs name their branch (timetrace/<stage>/<sub>), made
                    # unique per job. A resume stays on the checkpoint's branch
                    # (older checkpoints: the job's name as it was then used).
                    if resuming and checkpoint.branch is not None:
                        branch = checkpoint.branch or None
                    elif resuming:
                        branch = job.get("branch_name") if worktree.valid_task_branch(job.get("branch_name")) else None
                    else:
                        branch = worktree.unique_branch(job.get("branch_name"), execution_job)
                    extra = {"branch": branch} if branch else {}
                    def prepare_git():
                        from .pipeline_inputs import prepare_pipeline_inputs
                        if (work_session or claim.get("git_resume_attempt_id")) and resuming:
                            worktree.verify_metadata(checkpoint.execution_path, workspace["path"])
                            worktree.verify_branch(checkpoint.execution_path, checkpoint.branch)
                            return checkpoint.execution_path, checkpoint.branch
                        # A run that must inherit a version starts from it (a new
                        # worktree), unless Valley names the input commit itself.
                        base = job.get("input_commit") or required or workspace["default_branch"]
                        if required and not resuming:
                            inheritance.require_available(workspace["path"], required)
                        prepared = self.prepare_workspace(workspace["path"], local_id, self.home, base, **extra)
                        if required and not resuming:
                            # A resumed run is brought to the base only after its
                            # checkpoint has been matched (below).
                            inheritance.ensure_base(workspace["path"], prepared[0], prepared[1], required)
                        if not resuming and (job.get("stage_iteration") or job.get("input_commit") or job.get("input_commits")):
                            commits = job.get("input_commits") or ([job["input_commit"]] if job.get("input_commit") else [])
                            workflow_input["head"] = prepare_pipeline_inputs(workspace["path"], prepared[0], commits)
                        if required and not resuming:
                            # The HEAD the run actually starts from, after the runner's own merges.
                            workflow_input["head"] = inheritance.start_head(workspace["path"], prepared[0], required)
                        return prepared
                    preparation = pool.submit(prepare_git)
                reason = ""
                while True:
                    try:
                        wait = self.heartbeat_interval if reason else min(self.heartbeat_interval, max(.001, (deadline - time.time()) / 2))
                        execution_path, prepared_branch = preparation.result(timeout=wait)
                        break
                    except TimeoutError:
                        if not reason:
                            deadline, reason = self._renew(claim, adapter, deadline, None, control)
                        # Preparation may still be using git. Keep locks until it
                        # stops; a failed renewal never authorises a later spawn.
                if reason:
                    return self._blocked(claim, plan_key, reason, checkpoint)
                execution_path = str(Path(execution_path).resolve())
                if control is not None:
                    # Permission prompts are judged against this directory.
                    control.root = execution_path
                if resuming:
                    reason = checkpoint_problem(checkpoint, job["provider"], job["tool_profile_id"],
                                                workspace["path"], adapter_capabilities(adapter).get("can_resume") is True)
                    if not reason and checkpoint.execution_path != execution_path:
                        reason = "checkpoint execution directory changed"
                    if in_folder:
                        if not reason and (checkpoint.git_head != FOLDER_HEAD
                                           or folder.digest(execution_path) != checkpoint.dirty_paths_digest):
                            reason = "checkpoint output directory changed"
                    else:
                        if not reason:
                            try:
                                worktree.verify_metadata(execution_path, workspace["path"])
                            except worktree.MetadataTampered as exc:
                                reason = "checkpoint worktree metadata changed: %s" % exc
                        if not reason and not worktree.same_repository(execution_path, workspace["path"]):
                            reason = "checkpoint repository changed"
                        if not reason and worktree.snapshot(execution_path) != (checkpoint.git_head, checkpoint.dirty_paths_digest):
                            reason = "checkpoint git state changed"
                    if reason:
                        return self._blocked(claim, plan_key, reason, checkpoint)
                    if required:
                        # The checkpoint was matched above: its uncommitted partial
                        # work is legitimate and is kept as long as nothing has to
                        # move; a needed fast-forward still requires a clean worktree.
                        _, moved = inheritance.ensure_base(workspace["path"], execution_path, prepared_branch,
                                                           required, may_be_dirty=True)
                        if moved:
                            # The runner's own move is recorded at once, so a crash or
                            # restart before the next checkpoint still matches it.
                            checkpoint.git_head, checkpoint.dirty_paths_digest = worktree.snapshot(execution_path)
                            self.db.save_checkpoint(checkpoint)
                        workflow_input["head"] = inheritance.start_head(workspace["path"], execution_path, required)
                if required:
                    # Diffs and run facts still cover the whole delivery when Valley
                    # names where a resumed one began; `input_head` is where this run began.
                    named = job.get("input_head")
                    named = named if resuming and isinstance(named, str) and inheritance.FULL_SHA.fullmatch(named) else ""
                    if job.get("stage_iteration") and workflow_input["head"] != required:
                        # A resumed attempt may have made partial commits. Valley carries its original starting
                        # HEAD on the continuation. Both that origin and the checkpoint history must match.
                        if not resuming or named != required:
                            raise inheritance.InheritanceError("本轮的实际起点不是指定的收件版本，已停止执行。请从工作项重试。")
                        workflow_input["head"] = required
                    workflow_input["delivery"] = named or workflow_input["head"]
                    # Resumed without that: only part of the delivery is between the two commits.
                    workflow_input["delivery_partial"] = bool(resuming and not named)

                if work_session and not read_only and not workflow_input["head"]:
                    workflow_input["head"] = checkpoint.git_head if resuming else worktree.head(execution_path, workspace["path"])

                # Check authority again after potentially slow git operations.
                reason = self._stop_reason() or self._gate(adapter, job, deadline)
                if not reason and resuming and adapter_capabilities(adapter).get("can_resume") is not True:
                    reason = "checkpoint resume capability changed"
                if reason:
                    return self._blocked(claim, plan_key, reason, checkpoint)
                if in_folder:
                    # Everything but this run's own timetrace-out/<name>/ must look the same afterwards.
                    before = folder.snapshot(workspace["path"], own=out_name)
                elif ws_lock is not None:
                    # The worktree is ready: other jobs in this repository may
                    # prepare theirs while this one runs.
                    ws_lock.release()
                self.db.update_remote_claim(job_id, "launching")
                # Renew before execution; transport wait is not AI activity.
                deadline, reason = self._renew(claim, adapter, deadline, None, control)
                if not reason and resuming and adapter_capabilities(adapter).get("can_resume") is not True:
                    reason = "checkpoint resume capability changed"
                if reason:
                    return self._blocked(claim, plan_key, reason, checkpoint)
                self.db.mark_plan_started(job.get("plan_id") or job_id, job_id, claim["attempt_id"])
                Path(log_file).touch(exist_ok=True)
                # A fresh run never inherits an earlier run's result.json.
                if not read_only:
                    results.prepare_out_dir(execution_path, fresh=work_session or not resuming)
                reports_reconnects = control is not None and getattr(adapter, "reports_reconnects", False) is True
                extra_kw = {"control": control} if interactive or reports_reconnects else {}
                mcp = self._mcp_access(claim, adapter, in_folder or read_only)
                def turn_kw():
                    """What a turn is started with: the MCP access only while it has time left (a follow-up may come long after the claim)."""
                    kw = dict(extra_kw)
                    if mcp is not None:
                        if still_usable(mcp):
                            kw["mcp"] = mcp
                        else:
                            self.log(skip_note("the access had run out by this turn"))
                    return kw
                if work_session:
                    worktree.verify_metadata(execution_path, workspace["path"])
                    worktree.verify_branch(execution_path, prepared_branch)
                    baseline = worktree.snapshot(execution_path)
                    if checkpoint and baseline != (checkpoint.git_head, checkpoint.dirty_paths_digest):
                        return self._blocked(claim, plan_key, "checkpoint git state changed", checkpoint)
                    if required and baseline[0] != workflow_input["head"]:
                        return self._inheritance_refused(claim, inheritance.MOVED % (
                            inheritance.short(workflow_input["head"]), inheritance.short(baseline[0])))
                    control.persist_provider_session = lambda sid: retain_session(sid, baseline)

                    def run(prompt, cwd, session, log, cancel):
                        kw = {"mcp": mcp} if mcp is not None and still_usable(mcp) else {}
                        return adapter.work_session(prompt, cwd, session, log, cancel, control=control,
                                                    resuming=resuming, read_only=read_only, **kw)
                elif in_folder:
                    folder_run = adapter.resume_folder if resuming else adapter.start_folder
                    def run(prompt, cwd, session, log, cancel):
                        return folder_run(prompt, cwd, workspace["path"], session, log, cancel, **turn_kw())
                    def followup_run(prompt, cwd, session, log, cancel):
                        return adapter.resume_folder(prompt, cwd, workspace["path"], session, log, cancel, **turn_kw())
                else:
                    first = adapter.resume if resuming else adapter.start
                    def run(prompt, cwd, session, log, cancel):
                        return first(prompt, cwd, session, log, cancel, **turn_kw())
                    def followup_run(prompt, cwd, session, log, cancel):
                        return adapter.resume(prompt, cwd, session, log, cancel, **turn_kw())
                prompt = job["prompt"] if work_session else self._run_prompt(job, resuming)
                if claim.get("git_resume_attempt_id"):
                    prompt = ("The previous process stopped after losing its lease. Continue this same task in this "
                              "session. Inspect the existing edits first. Do not repeat completed actions. "
                              "If an earlier action has an uncertain outcome, stop and ask for review.")
                observed_start = None
                adapter_entered = threading.Event()
                def authority():
                    if reason:
                        return reason
                    boundary_reason = self._stop_reason() or self._gate(adapter, job, deadline)
                    if not boundary_reason and resuming and adapter_capabilities(adapter).get("can_resume") is not True:
                        boundary_reason = "checkpoint resume capability changed"
                    return boundary_reason
                def with_followups(result):
                    """Instructions appended while the tool could not take
                    them run as resumed turns in this job, with the same
                    sandbox / read-only parameters and the same gates."""
                    while control is not None:
                        followup = control.next_followup(ok=bool(getattr(result, "ok", False)))
                        if followup is None:
                            return result
                        control_id, text = followup
                        refusal = self._stop_reason() or self._gate(adapter, job, deadline)
                        if not refusal and adapter_capabilities(adapter).get("can_resume") is not True:
                            refusal = "resume unsupported"
                        session = getattr(result, "session_id", None) or session_id
                        if not refusal and not (isinstance(session, str) and SESSION_ID.fullmatch(session)):
                            refusal = "no session to resume"
                        if refusal:
                            control.followup_refused(control_id, "未执行：%s" % refusal)
                            return result
                        control.followup_started(control_id)
                        following = followup_run(text, execution_path, session, log_file, cancel_event)
                        self._note_run_session(cancel_event, following)
                        following.samples = list(getattr(result, "samples", None) or []) + list(following.samples or [])
                        following.usage = usage.merge(getattr(result, "usage", None), getattr(following, "usage", None))
                        result = following
                    return result
                def invoke():
                    nonlocal reason, spawned, observed_start, observed_end
                    # Executor scheduling is also a delay: fence inside the
                    # worker, at the call that can actually create a process.
                    if reason or cancel_event.is_set():
                        return None
                    reason = self._stop_reason() or self._gate(adapter, job, deadline)
                    if not reason and resuming and adapter_capabilities(adapter).get("can_resume") is not True:
                        reason = "checkpoint resume capability changed"
                    if reason:
                        return None
                    with spawn_authority(authority):
                        enforce_spawn_authority(cancel_event)
                        spawned = True
                        observed_start = self._observed_now()
                        if reports_reconnects and not work_session:
                            control.observe_from_start(observed_start, self._observed_now)
                        adapter_entered.set()
                        try:
                            if work_session:
                                if not control.reserve_initial():
                                    return RunResult(error="Earlier delivery could not be confirmed")
                                first_run = run(prompt, execution_path, session_id, log_file, cancel_event)
                                self._note_run_session(cancel_event, first_run)
                                return first_run
                            first_run = run(prompt, execution_path, session_id, log_file, cancel_event)
                            self._note_run_session(cancel_event, first_run)
                            return with_followups(first_run)
                        finally:
                            if control is not None:
                                control.next_followup(ok=False)  # the run is over either way
                            observed_end = self._observed_now()
                future = pool.submit(invoke)
                future.add_done_callback(lambda _: adapter_entered.set())
                adapter_entered.wait()
                if observed_start is not None:
                    # SQLite and outbox writes stay on their owning thread.
                    # Execution timestamps are captured only by the worker at
                    # the call boundaries, independently of this durable IO.
                    self.db.update_remote_claim(job_id, "running")
                    running_event={"seq": 1, "type": "running", "message": "started", "observed_at": observed_start}
                    if workflow_input["head"]:
                        running_event["input_head"] = workflow_input["head"]
                    self._report(claim, [running_event], flush=False)
                    running_announced = True
                    if control is not None:
                        control.started = True
                        # Flush `running` from the wait loop below: without
                        # another loop claiming (run_once, max_parallel 1)
                        # it would otherwise wait for the terminal event.
                        control.wakeup.set()
                if control is not None:
                    future.add_done_callback(lambda _: control.wakeup.set())
                next_renew = time.time() + self._renew_wait(reason, deadline, control)
                while True:
                    try:
                        if control is None:
                            result = future.result(timeout=max(.001, next_renew - time.time()))
                        else:
                            # Wake for approval requests / acknowledgements too.
                            control.wakeup.wait(max(.001, min(next_renew - time.time(), 1.0)))
                            if control.started and control.wakeup.is_set() and not future.done():
                                self._report(claim, [])
                            result = future.result(timeout=0)
                        break
                    except TimeoutError:
                        if time.time() >= next_renew:
                            if not reason:
                                deadline, reason = self._renew_running(claim, adapter, deadline, control)
                                if reason:
                                    cancel_event.set()
                            next_renew = time.time() + self._renew_wait(reason, deadline, control)
                checkpoint_error = ""
                if work_session and result is not None and (control.provider_session_id or result.ok):
                    try:
                        if not control.provider_session_id or (result.session_id and result.session_id != control.provider_session_id):
                            raise ValueError("provider did not confirm the expected native session")
                        result.session_id = control.provider_session_id
                        retain_session(result.session_id)
                    except Exception as exc:
                        checkpoint_error = "work session checkpoint capture failed: %s" % exc
                if user_interrupted() and not getattr(result, "ok", False):
                    if checkpoint_error:
                        self.log("job %s: %s" % (job_id, checkpoint_error))
                    return interrupted(result)
                if work_session and result is not None and not control.provider_session_id:
                    result.session_id = None
                # An interrupt that lost the race to completion is not a cancel.
                cancelled_by = "" if user_interrupted() else self._cancel_reason(cancel_event)
                reason = reason or cancelled_by
                if not reason:
                    # The run this gate closes started under a verified login (see _renew_running).
                    with reuse_recent_answer():
                        reason = self._gate(adapter, job, deadline)
                if reason:
                    if not spawned or reason in ("cancelled", STOPPED):
                        return self._blocked(claim, plan_key, reason, checkpoint,
                                             seq=2 if running_announced else 1, observed_at=observed_end,
                                             note=abort_note(), result=result)
                    # Only a first, command-free native editor session whose
                    # process group was observed gone can offer a continuation.
                    # A timeout, missing stream evidence or normal exit does not qualify.
                    if (reason in ("lease_expired", "lease renewal failed") and not self._stop_reason()
                            and not work_session and not in_folder and not resuming
                            and job.get("plan_id") and (job.get("kind") or "task") == "task"
                            and not job.get("desired_action") and not job.get("resume_of_job_id")
                            and claim["lease_epoch"] == 1 and result and not result.ok and not result.blocked
                            # A signal death needs git_stopped; Claude's own-SIGTERM exit 143 is confirmed by
                            # the supervisor separately (git_term_143) and is the only other accepted form.
                            and ((result.exit_code < 0 and cancel_event.git_stopped is True)
                                 or (result.exit_code == 143 and job["provider"] == "claude"
                                     and cancel_event.git_term_143 is True))
                            and result.editor_only and isinstance(result.session_id, str)
                            and SESSION_ID.fullmatch(result.session_id)
                            and (result.commands or {}).get("commands", {}).get("ran") == 0
                            and adapter_capabilities(adapter).get("can_resume") is True):
                        try:
                            worktree.verify_metadata(execution_path, workspace["path"])
                            worktree.verify_branch(execution_path, prepared_branch)
                            head, digest = worktree.snapshot(execution_path)
                            self.db.save_git_resume(Checkpoint(
                                plan_id=plan_key, job_id=job_id, attempt_id=claim["attempt_id"],
                                tool_profile_id=job["tool_profile_id"], provider=job["provider"],
                                provider_session_id=result.session_id, canonical_workspace=workspace["path"],
                                execution_path=execution_path, git_head=head, dirty_paths_digest=digest,
                                output_path=str(Path(log_file).resolve()), last_output_offset=Path(log_file).stat().st_size,
                                completed_criteria=[], side_effect_summary="", reason="lease_interrupted",
                                branch=prepared_branch))
                        except Exception as exc:
                            self.log("job %s: could not save git resume: %s" % (job_id, exc.__class__.__name__))
                    return self._fenced(job_id, plan_key, reason, abort_note())
                if checkpoint_error:
                    return self._blocked(claim, plan_key, checkpoint_error, checkpoint, seq=2,
                                         observed_at=observed_end, event_type="failed", result=result)
        except Exception as exc:
            terminal_seq = 2 if running_announced else 1
            if user_interrupted():
                return interrupted(None)
            note = abort_note()
            # Cancellation dominates an adapter's shutdown exception. Lease
            # fencing also must not turn into a resumable recovery failure.
            if (job.get("desired_action") == "cancel" or job.get("status") == "cancelled"
                    or reason == "cancelled"
                    or (cancel_event.is_set() and not reason and not self._stop.is_set())
                    or (not reason and isinstance(exc, DispatchDenied) and str(exc) == "cancelled"
                        and not self._stop.is_set())):
                return self._blocked(claim, plan_key, "cancelled", checkpoint, seq=terminal_seq,
                                     observed_at=observed_end, note=note)
            if reason == STOPPED or (not reason and self._stop.is_set()
                                     and (cancel_event.is_set() or isinstance(exc, DispatchDenied))):
                return self._blocked(claim, plan_key, STOPPED, checkpoint, seq=terminal_seq,
                                     observed_at=observed_end, note=note)
            if reason and cancel_event.is_set():
                return self._fenced(job_id, plan_key, reason, note)
            if isinstance(exc, DispatchDenied):
                return self._blocked(claim, plan_key, str(exc), checkpoint, seq=terminal_seq,
                                     observed_at=observed_end, note=note)
            if isinstance(exc, inheritance.InheritanceError) and not spawned:
                # The run could not be brought to the required version: nothing
                # was started and nothing moved; a checkpoint stays as it was.
                return self._inheritance_refused(claim, str(exc), seq=terminal_seq)
            # Invalid recovery evidence must survive for manual diagnosis.
            if resuming and not note:
                return self._blocked(claim, plan_key, "checkpoint recovery failed: %s" % exc, checkpoint, seq=terminal_seq, observed_at=observed_end)
            if note:
                self.db.delete_checkpoint(plan_key)
            if isinstance(exc, worktree.BranchConflict):
                message = str(exc)
            elif work_session:
                message = "work session adapter or preparation failed: %s" % exc.__class__.__name__
            else:
                message = "adapter/preparation crashed: %s" % exc + ("; " + note if note else "")
            self._report(claim, [{"seq": terminal_seq, "type": "failed", "message": message,
                                  "observed_at": observed_end or self._observed_now()}])
            self.db.update_remote_claim(job_id, "reported")
            return "job %s → failed" % job_id

        # Every run may carry rate-limit readings; a successful run is the
        # freshest evidence of remaining quota, so upload them all.
        if result.samples:
            self._post_samples(job["provider"], adapter, result.samples)
        folder_note = ""
        if in_folder:
            problem, folder_note = self._folder_problem(workspace["path"], out_name, before)
            if problem:
                # Whatever the tool reported, a run that wrote outside its
                # output directory is a failure and never resumable.
                self.db.delete_checkpoint(plan_key)
                self._report(claim, [usage.attach({"seq": 2, "type": "failed", "message": problem,
                                                   "output_tail": tail_text(log_file), "observed_at": observed_end},
                                                  result)])
                self.db.update_remote_claim(job_id, "reported")
                self.maintain(force=True)
                return "job %s → failed" % job_id
        if result.ok and read_only:
            self._report(claim, [usage.attach({"seq": 2, "type": "completed", "message": "completed",
                                               "provider_session_id": result.session_id,
                                               "reply": control.terminal_reply(result.output),
                                               "observed_at": observed_end}, result)])
            self.db.update_remote_claim(job_id, "reported")
            self.maintain(force=True)
            return "job %s → replied" % job_id
        left_out = []
        checked_output = None
        if result.ok and not in_folder and (job.get("stage_iteration") or work_session or required):
            try:
                from .pipeline_inputs import committed_pipeline_output
                workflow_output, left_out = committed_pipeline_output(workspace["path"], execution_path)
                checked_output = workflow_output
                if work_session and left_out:
                    raise ValueError("任务副本还有未提交的文件，请在副本中提交后重试；文件已保留")
                if required:
                    # Before anything is uploaded or reported: the delivered commit,
                    # read from the objects themselves, must build on the base.
                    inheritance.verify_output(workspace["path"], required, workflow_output, prepared_branch)
                    verified_output = workflow_output
            except Exception as exc:
                failure = {"seq": 2, "type": "failed", "message": redact(str(exc))[:1000],
                           "output_tail": tail_text(log_file), "observed_at": observed_end}
                if required:
                    self.log("job %s: delivery did not pass the version inheritance check" % job_id)
                    if work_session and result.session_id:
                        # The session can take a rework turn.
                        failure["provider_session_id"] = result.session_id
                self._report(claim, [usage.attach(failure, result)])
                self.db.update_remote_claim(job_id, "reported")
                return "job %s → failed" % job_id
        if result.ok:
            if not work_session:
                self.db.delete_checkpoint(plan_key)
            event = {"seq": 2, "type": "completed", "message": "completed",
                     "result_summary": "completed" if work_session else redact(result.output or "completed")[:1000]}
            if not work_session:
                event["output_tail"] = tail_text(log_file)
            if not in_folder and (job.get("stage_iteration") or (required and not work_session)):
                event["input_head"] = workflow_input["head"]
                event["output_commit"] = workflow_output
                if left_out:
                    shown = "、".join(left_out[:5]) + ("等 %d 个" % len(left_out) if len(left_out) > 5 else "")
                    event["message"] += "; 副本里未提交的新文件未纳入产出：" + redact(shown)[:300]
            known_output = checked_output if not in_folder else None
            head_cache = []

            def delivered_head():
                # A workflow or work session already determined its output commit: use exactly that sha, never
                # re-read a HEAD that may have moved. A folder workspace keeps head None. Otherwise read HEAD
                # once, and only when a doc needs it.
                if in_folder:
                    return None
                if known_output:
                    return known_output
                if not head_cache:
                    try:
                        head_cache.append(worktree.head(execution_path, workspace["path"]))
                    except Exception:
                        head_cache.append(None)
                return head_cache[0]
            try:
                structured = results.collect(execution_path, head=delivered_head)
            except Exception:
                # Never lose the completion over a malformed result file.
                structured = {"valid": False, "artifacts": [], "result": None}
            if structured is not None and structured.get("valid") and not in_folder and not read_only:
                # Every declared local doc file (even a missing one) must be exactly what the delivered commit
                # holds. The runner's own review files are added only after this point.
                docs = structured.get("doc_files") or []
                try:
                    delivered = delivered_head() if docs else None
                    if docs and not delivered:
                        raise ValueError("no delivery commit")
                    pending = worktree.uncommitted_docs(execution_path, workspace["path"], docs, delivered) if docs else []
                    problem = None
                except Exception:
                    pending, problem = [], "无法核验交付文件是否已提交，未作为成果交付；文件已保留在任务副本。"
                if pending or problem:
                    if pending:
                        problem = ("有 %d 个声明的文档未提交到任务分支，未作为成果交付。文件已保留在任务副本，"
                                   "请重试，并要求在副本中 git add / git commit（不要 push）后再结束。" % len(pending))
                    failure = {"seq": 2, "type": "failed", "message": problem,
                               "output_tail": tail_text(log_file), "observed_at": observed_end}
                    if work_session and result.session_id:
                        failure["provider_session_id"] = result.session_id
                    self._report(claim, [usage.attach(failure, result)])
                    self.db.update_remote_claim(job_id, "reported")
                    return "job %s → failed" % job_id
            if structured is not None:
                event["artifacts"] = structured["artifacts"]
                if structured["result"] is not None:
                    event["result"] = structured["result"]
                if not structured["valid"]:
                    event["message"] += "; " + results.INVALID_NOTE
                    event["result_invalid"] = True
                else:
                    if structured.get("dropped_artifacts"):
                        event["message"] += "; " + results.DROPPED_NOTE % structured["dropped_artifacts"]
                    if structured.get("dropped_draft"):
                        event["message"] += "; " + results.DROPPED_DRAFT_NOTE
                    if structured.get("dropped_report"):
                        event["message"] += "; " + results.DROPPED_REPORT_NOTE
                    event["artifacts"], failed = self._upload_files(job["id"], execution_path, event["artifacts"])
                    if failed:
                        event["message"] += "; " + results.FILE_DROPPED_NOTE % failed
            if not in_folder and job.get("stage_iteration"):
                from .review_artifacts import collect as collect_review
                event["artifacts"] = collect_review(execution_path, workflow_input.get("delivery") or workflow_input.get("head"),
                                                    workflow_output, event.get("artifacts") or [])
                from .app_preview import collect as collect_app, MARKER as PREVIEW_MARKER
                bundle, diagnostic = collect_app(execution_path, workflow_output)
                if bundle:
                    try:
                        stored = self.cloud.upload_job_file(self.access_token(), job["id"], "keji-app-preview.json", bundle)
                        if not stored or not stored.get("id"):
                            raise ValueError("missing upload receipt")
                        event["artifacts"].insert(0, {"kind": "file", "ref": stored["id"], "commit_sha": workflow_output,
                                                    "content": PREVIEW_MARKER + "\n可运行前端应用，版本 " + workflow_output})
                    except Exception:
                        diagnostic = "应用预览上传失败，原成果已保留。可发送修改要求让 AI 重新交付预览。"
                if diagnostic:
                    event["artifacts"].append({"kind": "note", "ref": "review/preview-diagnostic", "commit_sha": workflow_output, "content": diagnostic})

            if not in_folder and prepared_branch:
                # The branch review and check jobs name (`branch_name`).
                event["branch"] = prepared_branch
            if in_folder:
                own = {"kind": "folder", "ref": "%s/%s" % (folder.OUTPUT_ROOT, out_name),
                       "content": folder.listing(execution_path)}
                event["artifacts"] = results.with_folder(own, event.get("artifacts") or [])
                if folder_note:
                    event["message"] += "; " + folder_note
            outcome = "awaiting_review"
        elif result.blocked and work_session:
            outcome = "waiting_quota"
            event = {"seq": 2, "type": outcome, "message": (result.error or "quota blocked")[:1000]}
        elif result.blocked:
            try:
                if in_folder:
                    head, dirty_digest = FOLDER_HEAD, folder.digest(execution_path)
                else:
                    # Git runs here unsandboxed in a directory the model could write.
                    worktree.verify_metadata(execution_path, workspace["path"])
                    head, dirty_digest = worktree.snapshot(execution_path)
                cp = Checkpoint(
                    plan_id=plan_key, job_id=execution_job, attempt_id=claim["attempt_id"],
                    tool_profile_id=job["tool_profile_id"], provider=job["provider"],
                    # Only an adapter-confirmed native session is resumable.
                    provider_session_id=result.session_id or "",
                    canonical_workspace=workspace["path"], execution_path=execution_path,
                    git_head=head, dirty_paths_digest=dirty_digest, output_path=str(Path(log_file).resolve()),
                    last_output_offset=Path(log_file).stat().st_size, completed_criteria=[],
                    side_effect_summary=(result.output or "")[:200], reason="waiting_quota",
                    branch="" if in_folder else (branch or ""),
                )
                self.db.save_checkpoint(cp)
            except Exception as exc:
                return self._blocked(claim, plan_key, "checkpoint capture failed: %s" % exc, checkpoint, seq=2,
                                     observed_at=observed_end, result=result)
            outcome = "waiting_quota"
            event = {"seq": 2, "type": outcome, "message": redact(result.error or "quota blocked")[:1000]}
        else:
            if not work_session:
                self.db.delete_checkpoint(plan_key)
            outcome = "failed"
            fallback = "exit %s" % result.exit_code if work_session else self._exit_message(result, log_file)
            event = {"seq": 2, "type": outcome, "message": redact(result.error or fallback)[:1000]}
            if not work_session:
                event["output_tail"] = tail_text(log_file)
        if work_session:
            if result.session_id:
                event["provider_session_id"] = result.session_id
            if result.ok:
                event["reply"] = control.terminal_reply(result.output)
                base = workflow_input["head"]
                commit = workflow_output
                event.update(input_head=base, output_commit=commit)
                changed = worktree.diff_stat(workspace["path"], workflow_input.get("delivery") or base, commit)
                if changed:
                    artifact = {"kind": "doc", "ref": "review/git-changes.txt", "commit_sha": commit,
                                "content": changed}
                    others = [a for a in event.get("artifacts", []) if a.get("ref") != artifact["ref"]]
                    event["artifacts"] = [artifact] + others[:17]
        event.pop(inheritance.PROOF_FIELD, None)
        if required and outcome == "awaiting_review":
            if not in_folder and verified_output and event.get("output_commit") == verified_output:
                # Only now, after the check above passed for exactly this commit.
                event[inheritance.PROOF_FIELD] = required
            else:
                self.log("job %s: completion without a verified version inheritance refused" % job_id)
                outcome = "failed"
                event = {"seq": 2, "type": "failed", "message": inheritance.NO_PROOF}
        if outcome == "awaiting_review":
            # A work session resumed without an input commit from Valley starts from the checkpoint's: its changes
            # would be only part of the delivery, so it reports none.
            if required:
                self._attach_run_facts(event, result, workspace["path"], left_out, resuming,
                                       changes_partial=workflow_input.get("delivery_partial", False),
                                       diff_base=workflow_input.get("delivery"))
            else:
                self._attach_run_facts(event, result, workspace["path"], left_out, resuming,
                                       changes_partial=bool(work_session and resuming and not job.get("input_head")))
        event["observed_at"] = observed_end
        # Persist the result under the execution locks. A completed Git task can
        # release them before the worker makes a potentially blocking upload.
        defer_upload = outcome == "awaiting_review" and not in_folder and deliver_after_release is not None
        self._report(claim, [usage.attach(event, result)], flush=not defer_upload)
        self.db.update_remote_claim(job_id, "reported")
        if defer_upload:
            deliver_after_release.append(job_id)
        else:
            self.maintain(force=True)
        return "job %s → %s" % (job_id, outcome)

    @staticmethod
    def _attach_run_facts(event, result, repo, left_out, resuming, changes_partial=False, diff_base=None) -> None:
        """`event["run_facts"]`: what the computer itself saw this run do (timetrace.run_facts), beside the AI's own
        report. Commands come from the tool's stream; a run resumed from a checkpoint saw only the commands after it
        resumed, so its facts say `resumed`. Changes come from git between the input and output commits the event
        names, the whole delivery under review, resumed or not (`diff_base`: where that delivery began, when it is not
        the event's `input_head`). Never a reason for the completion to fail."""
        try:
            changes = None
            base = diff_base or event.get("input_head")
            if base and event.get("output_commit") and not changes_partial:
                changes = worktree.diff_numbers(repo, base, event["output_commit"])
                if changes is not None:
                    changes["left_out"] = min(len(left_out or []), run_facts.MAX_COUNT)
            facts = run_facts.build(getattr(result, "commands", None), changes)
            if facts:
                if resuming and "commands" in facts:
                    facts["resumed"] = True
                event["run_facts"] = facts
        except Exception:
            event.pop("run_facts", None)

    @staticmethod
    def _folder_problem(workspace_path, out_name, before):
        """(failure message or "", note) for a finished folder run."""
        if not folder.output_intact(workspace_path, out_name):
            return "输出目录 %s/%s 已被替换或删除" % (folder.OUTPUT_ROOT, out_name), ""
        if before is None:
            return "", ""
        after = folder.snapshot(workspace_path, own=out_name)
        note = folder.CAPPED_NOTE if (before.capped or after.capped) else ""
        changed = folder.changes(before, after)
        if changed:
            message = folder.change_message(changed)
            return (message + "（" + note + "）" if note else message), note
        return "", note

    def _chat_turn(self, claim, workspace, adapter, log_file):
        """A phone conversation turn: the local AI answers read-only in the
        workspace's main directory. No worktree, no commit, no checkpoint;
        the same lease, zero-spend gate and spawn fencing as a task run."""
        job = claim["job"]
        job_id = job["id"]
        chat = getattr(adapter, "chat", None)
        if not callable(chat):
            self._report(claim, [{"seq": 1, "type": "failed", "message": "chat unsupported"}])
            self.db.update_remote_claim(job_id, "reported")
            return "job %s → rejected (chat unsupported)" % job_id
        session = job.get("provider_session_id") or ""
        if not isinstance(session, str) or (session and not SESSION_ID.fullmatch(session)):
            self._report(claim, [{"seq": 1, "type": "failed", "message": "invalid session"}])
            self.db.update_remote_claim(job_id, "reported")
            return "job %s → rejected (invalid session)" % job_id
        deadline = self._deadline(claim)
        reason = self._stop_reason() or self._gate(adapter, job, deadline)
        if reason:
            return self._blocked(claim, job_id, reason)
        try:
            slot = self._acquire_slot(job.get("provider"))
        except LockBusy as exc:
            return self._busy(job_id, exc)
        ws_lock = None
        if workspace.get("kind") == folder.FOLDER:
            # A read-only turn never conflicts with worktrees of a git
            # workspace; a folder workspace stays serialized (its task's
            # change check wants a quiet folder).
            try:
                ws_lock = workspace_lock(self.home, workspace["path"]).acquire()
            except LockBusy as exc:
                slot.release()
                return "job %s → deferred (workspace busy)" % job_id + ("; " + str(exc) if isinstance(exc, UnclearedOwner) else "")
        try:
            return self._run_chat(claim, workspace, adapter, chat, session, log_file, deadline)
        finally:
            if ws_lock is not None:
                ws_lock.release()
            slot.release()

    def _run_chat(self, claim, workspace, adapter, chat, session, log_file, deadline):
        job = claim["job"]
        cwd = workspace["path"]  # registered, resolved main checkout

        def finish(result):
            if result.ok:
                reply = safe_reply(result.output)
                return "replied", {"seq": 2, "type": "completed", "message": "completed",
                                   "reply": reply, "provider_session_id": result.session_id or session,
                                   "result_summary": reply[:1000], "output_tail": tail_text(log_file)}
            return self._ai_unfinished(result, log_file)

        return self._run_leased(claim, adapter, None, lambda cancel: chat(job["prompt"], cwd, session, log_file, cancel),
                                deadline, finish)

    def _exit_message(self, result, log_file):
        """`exit N`, plus the log's last line when run logs may leave this
        computer (the same switch as output_tail); Valley translates both."""
        line = last_log_line(log_file) if self.upload_output_tail else ""
        return "exit %s: %s" % (result.exit_code, line) if line else "exit %s" % result.exit_code

    def _ai_unfinished(self, result, log_file):
        if result.blocked:
            return "waiting_quota", {"seq": 2, "type": "waiting_quota",
                                     "message": redact(result.error or "quota blocked")[:1000]}
        return "failed", {"seq": 2, "type": "failed", "message": redact(result.error or self._exit_message(result, log_file))[:1000],
                          "output_tail": tail_text(log_file)}

    def _run_leased(self, claim, adapter, gate, work, deadline, finish, crash="adapter crashed"):
        """Run `work(cancel_event)` once under the claim's lease: the same
        stop / cancel / lease fencing as a task run, without a worktree or
        checkpoint. `gate(deadline)` → block reason (default: the AI job
        gate of `adapter`); `finish(result)` → (outcome, terminal event)."""
        cancel_event = threading.Event()
        self._track(cancel_event)
        try:
            return self._run_leased_tracked(claim, adapter, gate, work, deadline, finish, crash, cancel_event)
        finally:
            self._untrack(cancel_event)

    def _run_leased_tracked(self, claim, adapter, gate, work, deadline, finish, crash, cancel_event):
        job = claim["job"]
        job_id = job["id"]
        gate = gate or (lambda at: self._gate(adapter, job, at))
        running_announced = False
        observed_end = None
        reason = ""
        spawned = False
        try:
            self.db.update_remote_claim(job_id, "launching")
            deadline, reason = self._renew(claim, adapter, deadline, gate)
            if reason:
                return self._blocked(claim, job_id, reason)
            observed_start = None
            adapter_entered = threading.Event()

            def authority():
                return reason or self._stop_reason() or gate(deadline)

            def invoke():
                nonlocal reason, spawned, observed_start, observed_end
                if reason or cancel_event.is_set():
                    return None
                reason = self._stop_reason() or gate(deadline)
                if reason:
                    return None
                with spawn_authority(authority):
                    enforce_spawn_authority(cancel_event)
                    spawned = True
                    observed_start = self._observed_now()
                    adapter_entered.set()
                    try:
                        produced = work(cancel_event)
                        self._note_run_session(cancel_event, produced)
                        return produced
                    finally:
                        observed_end = self._observed_now()

            with _job_pool(cancel_event) as pool:
                future = pool.submit(invoke)
                future.add_done_callback(lambda _: adapter_entered.set())
                adapter_entered.wait()
                if observed_start is not None:
                    self.db.update_remote_claim(job_id, "running")
                    self._report(claim, [{"seq": 1, "type": "running", "message": "started",
                                          "observed_at": observed_start}], flush=False)
                    running_announced = True
                while True:
                    try:
                        wait = self.heartbeat_interval if reason else min(self.heartbeat_interval, max(.001, (deadline - time.time()) / 2))
                        result = future.result(timeout=wait)
                        break
                    except TimeoutError:
                        if not reason:
                            temporary = []
                            previous = deadline
                            deadline, reason = self._renew(claim, adapter, deadline, gate, transient=temporary)
                            left = previous - time.time()
                            if (reason == "lease renewal failed" and temporary and deadline == previous
                                    and left > RENEW_HOLD_MARGIN_SECONDS and not self._stop.is_set()
                                    and not self._stop_reason() and not cancel_event.is_set()
                                    and job.get("desired_action") != "cancel" and job.get("status") != "cancelled"):
                                # Same deadline, no extension: the next heartbeat asks again.
                                self.log("job %s: renewal held (%s); retrying, %.0fs of lease left"
                                         % (job_id, reason, left))
                                reason = ""
                            if reason:
                                cancel_event.set()
            reason = reason or self._cancel_reason(cancel_event) or gate(deadline)
            if reason:
                if not spawned or reason in ("cancelled", STOPPED):
                    return self._blocked(claim, job_id, reason, seq=2 if running_announced else 1,
                                         observed_at=observed_end, result=result)
                self.db.update_remote_claim(job_id, "fenced")
                return "job %s → fenced (%s)" % (job_id, reason)
        except Exception as exc:
            terminal_seq = 2 if running_announced else 1
            if (job.get("desired_action") == "cancel" or reason == "cancelled"
                    or (cancel_event.is_set() and not reason and not self._stop.is_set())
                    or (not reason and isinstance(exc, DispatchDenied) and str(exc) == "cancelled"
                        and not self._stop.is_set())):
                return self._blocked(claim, job_id, "cancelled", seq=terminal_seq, observed_at=observed_end)
            if reason == STOPPED or (not reason and self._stop.is_set()
                                     and (cancel_event.is_set() or isinstance(exc, DispatchDenied))):
                return self._blocked(claim, job_id, STOPPED, seq=terminal_seq, observed_at=observed_end)
            if reason and cancel_event.is_set():
                self.db.update_remote_claim(job_id, "fenced")
                return "job %s → fenced (%s)" % (job_id, reason)
            if isinstance(exc, DispatchDenied):
                return self._blocked(claim, job_id, str(exc), seq=terminal_seq, observed_at=observed_end)
            self._report(claim, [{"seq": terminal_seq, "type": "failed", "message": "%s: %s" % (crash, exc),
                                  "observed_at": observed_end or self._observed_now()}])
            self.db.update_remote_claim(job_id, "reported")
            return "job %s → failed" % job_id

        if getattr(result, "samples", None):
            self._post_samples(job["provider"], adapter, result.samples)
        outcome, event = finish(result)
        event["observed_at"] = observed_end
        self._report(claim, [usage.attach(event, result)])
        self.db.update_remote_claim(job_id, "reported")
        self.maintain(force=True)
        return "job %s → %s" % (job_id, outcome)

    # ---- acceptance: review_turn and check jobs ---------------------------
    def _upload_files(self, job_id, root, artifacts):
        """Uploads each declared `file` artifact (at most results.FILES_MAX) and
        replaces its path with Valley's file id. A file that cannot be read
        safely or uploaded is dropped and counted; other artifacts pass through."""
        kept, failed, sent = [], 0, 0
        for art in artifacts or []:
            if art.get("kind") != "file":
                kept.append(art)
                continue
            data = results.read_file_artifact(root, art["ref"]) if sent < results.FILES_MAX else None
            if data is None:
                failed += 1
                continue
            try:
                stored = self.cloud.upload_job_file(self.access_token(), job_id,
                                                    Path(art["ref"]).name, data)
                file_id = (stored or {}).get("id")
            except Exception:
                file_id = None
            if not isinstance(file_id, str) or not file_id:
                failed += 1
                continue
            sent += 1
            uploaded = {"kind": "file", "ref": file_id}
            if art.get("content"):
                uploaded["content"] = art["content"]
            kept.append(uploaded)
        return kept, failed

    def _fail(self, claim, message, outcome):
        self._report(claim, [{"seq": 1, "type": "failed", "message": message}])
        self.db.update_remote_claim(claim["job"]["id"], "reported")
        return "job %s → %s" % (claim["job"]["id"], outcome)

    @staticmethod
    def _step_branch(repo, job):
        """(branch, commit) of the step a review / check job is about: the
        job's `branch_name` (a timetrace/* branch, as the step's completion
        reported it), else the branch the step job `source_job_id` made from
        that name (`<name>-<8 hex>`, or `timetrace/<n>` without a name). None when
        no such local branch exists."""
        name, source = job.get("branch_name"), job.get("source_job_id")
        candidates = [name] if worktree.valid_task_branch(name) else []
        if isinstance(source, str) and source:
            unique = worktree.unique_branch(name, source) if name else None
            candidates += [unique] if unique else []
            candidates.append(worktree.branch_name(local_task_id(source)))
        for branch in candidates:
            commit = worktree.branch_commit(repo, branch)
            if commit:
                return branch, commit
        return None

    @staticmethod
    def _step_output(workspace, job):
        """The resolved `timetrace-out/<output_name>/` of a folder step, or None."""
        name = job.get("output_name")
        if not folder._valid_name(name) or not folder.output_intact(workspace["path"], name):
            return None
        return name, str((Path(workspace["path"]) / folder.OUTPUT_ROOT / name).resolve())

    def _acceptance_target(self, claim, workspace, what):
        """(cwd-to-be, detail) for a review / check job, or an outcome string
        when the job was failed. Git: (None, (branch, commit)); folder:
        (output dir, name)."""
        job = claim["job"]
        if workspace.get("kind") == folder.FOLDER:
            found = self._step_output(workspace, job)
            if not found:
                return self._fail(claim, "找不到要%s的产出目录" % what, "failed (output missing)")
            return found[1], found[0]
        found = self._step_branch(workspace["path"], job)
        if not found:
            return self._fail(claim, "本机找不到要%s的分支" % what, "failed (branch missing)")
        return None, found

    @contextmanager
    def _acceptance_checkout(self, workspace, kind, job_id, commit, deadline):
        """A fresh detached checkout of `commit` under ~/.timetrace/<kind>/, made
        while holding the workspace lock (shared .git writes) and removed
        (with its registration) on every exit path."""
        path = self.home / kind / _safe_id(job_id)
        ws_lock = self._acquire_workspace(workspace["path"], deadline)
        try:
            cwd = worktree.add_detached(workspace["path"], path, commit)
        except BaseException:
            ws_lock.release()
            worktree.remove_detached(workspace["path"], path)
            raise
        ws_lock.release()
        try:
            yield cwd
        finally:
            worktree.remove_detached(workspace["path"], path)

    def _check_gate(self, job, deadline) -> str:
        """A check runs no AI tool: only cancellation and the lease gate it."""
        return deny_reason(DispatchGate(
            cancelled=job.get("status") == "cancelled" or job.get("desired_action") == "cancel",
            lease_valid=deadline > time.time(), runner_online=True, dependencies_ready=True,
            zero_spend_verified=True,
        )) or ""

    def _review_turn(self, claim, workspace, adapter, log_file):
        """An acceptance review: the local AI reads the step's result
        read-only (chat_turn argv) in a fresh detached checkout of the step
        branch (folder: its output directory) and answers with a verdict."""
        job = claim["job"]
        job_id = job["id"]
        review = getattr(adapter, "review", None)
        if not callable(review):
            return self._fail(claim, "review unsupported", "rejected (review unsupported)")
        deadline = self._deadline(claim)
        reason = self._stop_reason() or self._gate(adapter, job, deadline)
        if reason:
            return self._blocked(claim, job_id, reason)
        target = self._acceptance_target(claim, workspace, "复核")
        if isinstance(target, str):
            return target
        out_dir, detail = target
        in_folder = out_dir is not None
        if in_folder:
            summary = "## 产出文件（路径\t字节）\n" + (folder.listing(out_dir, worktree.DIFF_STAT_BYTES) or "（空）")
        else:
            branch, commit = detail
            base_name = job.get("base_ref")
            base = worktree.resolve_commit(workspace["path"], base_name)
            if not base:
                base_name = workspace.get("default_branch") or "HEAD"
                base = worktree.resolve_commit(workspace["path"], base_name)
            stat = worktree.diff_stat(workspace["path"], base, commit) if base else ""
            # Only names that resolved (so passed the ref checks) are shown.
            summary = ("## 差异摘要（git diff --stat %s...%s）\n%s"
                       % (base_name if base else "base", branch, stat or "（无法计算差异摘要）"))
        prompt = "%s\n\n%s\n%s" % (job.get("prompt") or "", summary,
                                      source_run_evidence(self.home, self.db, job) if in_folder else "")
        try:
            slot = self._acquire_slot(job.get("provider"))
        except LockBusy as exc:
            return self._busy(job_id, exc)
        try:
            def finish(result):
                if not result.ok:
                    return self._ai_unfinished(result, log_file)
                found = results.parse_verdict(result.output)
                reply = safe_reply(result.output)
                event = {"seq": 2, "type": "completed", "message": "completed",
                         "verdict": found["verdict"], "reasons": found["reasons"],
                         "reply": reply, "result_summary": reply[:1000], "output_tail": tail_text(log_file)}
                if found["verdict"] == results.INVALID_VERDICT:
                    event["message"] += "; " + results.INVALID_VERDICT_NOTE
                if in_folder:
                    event["reviewed_output"] = "%s/%s" % (folder.OUTPUT_ROOT, detail)
                else:
                    event["reviewed_branch"], event["reviewed_commit"] = detail
                return "reviewed (%s)" % found["verdict"], event

            Path(log_file).touch(exist_ok=True)
            if in_folder:
                # Like a chat turn: a folder workspace stays quiet meanwhile.
                try:
                    ws_lock = workspace_lock(self.home, workspace["path"]).acquire()
                except LockBusy as exc:
                    return "job %s → deferred (workspace busy)" % job_id + ("; " + str(exc) if isinstance(exc, UnclearedOwner) else "")
                try:
                    return self._run_leased(claim, adapter, None,
                                            lambda cancel: review(prompt, out_dir, log_file, cancel), deadline, finish)
                finally:
                    ws_lock.release()
            try:
                with self._acceptance_checkout(workspace, "reviews", job_id, detail[1], deadline) as cwd:
                    import tempfile
                    with tempfile.TemporaryDirectory(prefix=".timetrace-review-evidence-", dir=cwd) as evidence_dir:
                        full_prompt = "%s\n\n%s\n%s" % (job.get("prompt") or "", summary,
                            source_run_evidence(self.home, self.db, job, evidence_dir))
                        return self._run_leased(claim, adapter, None,
                            lambda cancel: review(full_prompt, cwd, log_file, cancel), deadline, finish)
            except LockBusy as exc:
                return "job %s → deferred (workspace busy)" % job_id + ("; " + str(exc) if isinstance(exc, UnclearedOwner) else "")
            except Exception as exc:
                return self._fail(claim, "复核副本创建失败：%s" % exc.__class__.__name__, "failed")
        finally:
            slot.release()

    # ---- isolated text jobs: import proposal or project planning ----------
    def _import_parse(self, claim):
        """Turn scoped input into an import proposal or project plan: the local AI runs read-only (chat_turn argv, always a
        new session) in a fresh empty directory ~/.timetrace/imports/<job>,
        removed afterwards. No workspace, worktree or checkpoint; the same
        zero-spend gate, lease and fencing as a chat turn, one slot of its
        tool plus an overall slot."""
        job = claim["job"]
        job_id = job["id"]
        is_planning = job.get("kind") == "planning"
        import_id = job.get("planning_job_id" if is_planning else "import_id")
        if not isinstance(import_id, str) or not IMPORT_ID.fullmatch(import_id):
            reason = "invalid planning job" if is_planning else "invalid import"
            return self._fail(claim, reason, "rejected (%s)" % reason)
        provider = job.get("provider")
        adapter = self.adapters.get(provider)
        if adapter is None:
            return self._fail(claim, "tool unavailable", "rejected (tool unavailable)")
        parse = getattr(adapter, "plan" if is_planning else "parse_import", None)
        if not callable(parse):
            reason = "planning unsupported" if is_planning else "import unsupported"
            return self._fail(claim, reason, "rejected (%s)" % reason)
        prompt = job.get("prompt")
        if not isinstance(prompt, str) or not prompt.strip():
            return self._fail(claim, "invalid prompt", "rejected (invalid prompt)")
        self.home.joinpath("logs").mkdir(parents=True, exist_ok=True)
        log_file = str(self.home / "logs" / ("remote-%s.log" % _safe_id(job_id)))
        deadline = self._deadline(claim)
        reason = self._stop_reason() or self._gate(adapter, job, deadline)
        if reason:
            return self._blocked(claim, job_id, reason)
        try:
            slot = self._acquire_slot(provider)
        except LockBusy as exc:
            return self._busy(job_id, exc)
        try:
            def finish(result):
                if not result.ok:
                    return self._ai_unfinished(result, log_file)
                found = results.extract_import(result.output)
                reply = safe_reply(result.output)
                event = {"seq": 2, "type": "completed", "message": "completed",
                         "reply": reply, "result_summary": reply[:1000], "output_tail": tail_text(log_file)}
                if found is None:
                    event["message"] += "; " + results.INVALID_IMPORT_NOTE
                    return "parsed (invalid)", event
                event["planning_result" if is_planning else "import_result"] = found
                return "parsed", event

            Path(log_file).touch(exist_ok=True)
            path = self.home / "imports" / _safe_id(job_id)
            try:
                cwd = self._fresh_import_dir(path)
            except OSError as exc:
                return self._fail(claim, "解析目录创建失败：%s" % exc.__class__.__name__, "failed")
            try:
                return self._run_leased(claim, adapter, None,
                                        lambda cancel: parse(prompt, cwd, log_file, cancel), deadline, finish)
            finally:
                self._remove_import_dir(path)
        finally:
            slot.release()

    def _fresh_import_dir(self, path: Path) -> str:
        """An empty 0700 directory at `path` (a leftover is replaced) under a
        real, private ~/.timetrace/imports; its resolved path."""
        root = path.parent
        self.home.mkdir(parents=True, exist_ok=True)
        if root.is_symlink() or (root.exists() and not root.is_dir()):
            raise NotADirectoryError("imports root is not a plain directory")
        root.mkdir(mode=0o700, exist_ok=True)
        os.chmod(str(root), 0o700)
        self._remove_import_dir(path)
        path.mkdir(mode=0o700)
        os.chmod(str(path), 0o700)
        return str(path.resolve())

    @staticmethod
    def _remove_import_dir(path: Path) -> None:
        """Delete the scratch directory without following symlinks."""
        try:
            if path.is_symlink() or path.is_file():
                path.unlink()
            elif path.exists():
                shutil.rmtree(str(path), ignore_errors=True)
        except OSError:
            pass

    def _operations_target(self, claim, workspace):
        """Inspect a committed snapshot only. A previous receipt is a candidate,
        not a merge: use it only while the registered default branch is unchanged.
        Missing receipt commits fail closed, never silently check a different tree.
        """
        job = claim["job"]
        if (workspace.get("kind") or folder.GIT) != folder.GIT or not job.get("check_contract_version"):
            return self._fail(claim, "巡检需要已登记的 Git 客观检查", "rejected (operations contract)")
        branch = workspace.get("default_branch") or "main"
        head = worktree.resolve_commit(workspace["path"], branch)
        if not head:
            return self._fail(claim, "巡检基线分支不存在", "failed (operations baseline)")
        commit = head
        if job.get("input_head") == head and job.get("input_commit"):
            candidate = job["input_commit"]
            if not re.fullmatch(r"[a-f0-9]{40}", candidate) or not worktree.resolve_commit(workspace["path"], candidate):
                return self._fail(claim, "上次收件提交在本机不可用", "failed (operations receipt missing)")
            commit = candidate
        job["operations_observed_head"] = head
        return None, (branch, commit)

    def _check_job(self, claim, workspace, log_file):
        """An automatic check: the command registered on this computer under
        (workspace, check_name) runs in a fresh detached checkout of the step
        branch (folder: its output directory). Nothing from the job becomes
        part of the command."""
        job = claim["job"]
        job_id = job["id"]
        name = job.get("check_name")
        argv = self.db.get_check(workspace["id"], name) if checks.valid_name(name) else None
        if argv is None:
            return self._fail(claim, checks.UNKNOWN, "rejected (unknown check)")
        from . import objective_checks
        contract = None
        if job.get("check_contract_version"):
            contract = self.db.get_objective_check(workspace["id"], name)
            if (not contract or contract["version"] != job["check_contract_version"]
                    or not objective_checks.valid(contract, argv)
                    or not objective_checks.workflow_valid(self.db, workspace["id"], contract)):
                return self._fail(claim, "客观检查器版本已变化，需要人工核对", "rejected (contract changed)")
        deadline = self._deadline(claim)
        gate = lambda at: self._check_gate(job, at)
        reason = self._stop_reason() or gate(deadline)
        if reason:
            return self._blocked(claim, job_id, reason)
        target = (self._operations_target(claim, workspace) if job.get("kind") == "operations_check"
                  else self._acceptance_target(claim, workspace, "检查"))
        if isinstance(target, str):
            return target
        out_dir, detail = target
        try:
            slot = self._acquire_slot(None)
        except LockBusy as exc:
            return self._busy(job_id, exc)

        def work(cwd):
            if contract:
                return lambda cancel: objective_checks.run(contract, argv, cwd, log_file, cancel,
                                                           extra_drop=self.check_env_drop, keep=self.check_env_keep)
            return lambda cancel: checks.run(name, argv, cwd, log_file, cancel,
                                             extra_drop=self.check_env_drop, keep=self.check_env_keep)

        def finish(result):
            verdict = "pass" if result.passed else "fail"
            if result.timed_out:
                message = "检查超时"
            elif result.passed:
                message = "检查通过"
            else:
                message = "检查未通过（退出码 %d）" % result.exit_code
            event = {"seq": 2, "type": "completed", "message": message, "result_summary": message,
                     "verdict": verdict, "check_result": result.as_event()}
            if contract:
                event["check_result"].update(result.objective_evidence)
            if out_dir is None:
                event["checked_branch"], event["checked_commit"] = detail
                if job.get("kind") == "operations_check":
                    event["input_head"] = job["operations_observed_head"]
            else:
                event["checked_output"] = "%s/%s" % (folder.OUTPUT_ROOT, detail)
            return "check %s" % ("passed" if result.passed else "failed"), event

        try:
            if out_dir is not None:
                try:
                    ws_lock = workspace_lock(self.home, workspace["path"]).acquire()
                except LockBusy as exc:
                    return "job %s → deferred (workspace busy)" % job_id + ("; " + str(exc) if isinstance(exc, UnclearedOwner) else "")
                try:
                    return self._run_leased(claim, None, gate, work(out_dir), deadline, finish, crash="check crashed")
                finally:
                    ws_lock.release()
            try:
                with self._acceptance_checkout(workspace, "checks", job_id, detail[1], deadline) as cwd:
                    # `git push` from the copy goes nowhere (as in task worktrees).
                    worktree.block_push(cwd)
                    return self._run_leased(claim, None, gate, work(cwd), deadline, finish, crash="check crashed")
            except LockBusy as exc:
                return "job %s → deferred (workspace busy)" % job_id + ("; " + str(exc) if isinstance(exc, UnclearedOwner) else "")
            except Exception as exc:
                return self._fail(claim, "检查副本创建失败：%s" % exc.__class__.__name__, "failed")
        finally:
            slot.release()

    def _dev_status_job(self, claim, workspace):
        """Development facts of this repository (branch, HEAD, changed file
        names, the named documents) and of the named GitHub PRs through the
        local gh. Reads only; the job's spec is data, never a command."""
        job = claim["job"]
        job_id = job["id"]
        try:
            spec = json.loads(job.get("prompt") or "")
            if not isinstance(spec, dict):
                raise ValueError
        except (TypeError, ValueError):
            return self._fail(claim, "invalid dev status request", "rejected (invalid dev status request)")
        if (workspace.get("kind") or folder.GIT) != folder.GIT:
            return self._fail(claim, "not a repository", "rejected (not a repository)")
        self._report(claim, [{"seq": 1, "type": "running", "message": "正在读取开发状态"}], flush=False)
        try:
            facts = dev_status.collect(workspace["path"], spec, deadline=self._deadline(claim) - 15)
        except Exception as exc:
            self._report(claim, [{"seq": 2, "type": "failed", "message": "采集出错：%s" % exc.__class__.__name__}])
            self.db.update_remote_claim(job_id, "reported")
            return "job %s → dev status failed" % job_id
        self._report(claim, [{"seq": 2, "type": "completed", "message": "开发状态已采集", "result_summary": "开发状态已采集",
                              "dev_status": facts}])
        self.db.update_remote_claim(job_id, "reported")
        return "job %s → dev status collected" % job_id

    def run_forever(self, interval: int = 5, log: Callable[[str], None] = None) -> None:
        """Claim and run until stop() (the SIGTERM/SIGINT handlers call it).
        A KeyboardInterrupt also cancels the running jobs before it returns."""
        # The caller's timestamping log wins; a bare print is only the default for an Agent built without one.
        log = log or (self.log if self._log_given else (lambda message: print(message, flush=True)))
        self.log = log
        if self.max_parallel > 1 or self.remote_config is not None:
            return self._run_parallel(interval, log)
        backoff = interval
        manual_diagnostics = set()
        try:
            while not self._stop.is_set():
                try:
                    # Presence must not depend on successfully replaying old
                    # results or acquiring another job.
                    self.maintain()
                    outcome = self.run_once()
                    backoff = interval
                    self._loop_errors.clear()
                    if outcome in LOGIN_OUTCOMES:
                        # Wait for `timetrace cloud login`; the access_token callable
                        # picks up new credentials without restarting the service.
                        self._stop.wait(60)
                        continue
                    self._note_outcome(outcome, log, manual_diagnostics)
                    if outcome in HOLD_OUTCOMES:
                        # No work: periodic quota refresh keeps parked plans
                        # recovering and the phone's cards fresh.
                        self.maintain()
                        self._stop.wait(interval)
                except Exception as exc:
                    self._note_loop_error(exc)
                    self._stop.wait(backoff)
                    backoff = min(60, max(interval, backoff * 2))
        finally:
            # run_once ran on this thread: nothing is left running unless an
            # interrupt arrived mid-run, which stop() now cancels.
            self.stop()
        log("stopped")

    @staticmethod
    def _note_outcome(outcome, log, manual_diagnostics) -> None:
        if "; manual recovery required " in outcome:
            # Job IDs may change on every claim; deduplicate the actual
            # lock diagnostic so a persistent fence is visible once.
            diagnostic = outcome.partition("; ")[2]
            if diagnostic not in manual_diagnostics:
                log(diagnostic)
                manual_diagnostics.add(diagnostic)
        elif outcome not in HOLD_OUTCOMES and "deferred (" not in outcome:
            manual_diagnostics.clear()

    def _run_parallel(self, interval, log) -> None:
        """Claim on this thread while fewer than max_parallel jobs run; each
        job runs on a worker with its own database connection. Upkeep stays
        on this thread. On stop() or an interrupt: no new claims, every
        running job cancelled, and at most SHUTDOWN_GRACE_SECONDS of waiting."""
        backoff = interval
        manual_diagnostics = set()
        from timetrace.runtime_preview import RuntimePreviews
        previews = RuntimePreviews(self)
        previews.start()
        active = {}  # future → job id
        pool = ThreadPoolExecutor(max_workers=8 if self.remote_config is not None else self.max_parallel, thread_name_prefix="timetrace-job")

        def reap(futures):
            for future in futures:
                job_id = active.pop(future, "?")
                try:
                    self._note_outcome(future.result(), log, manual_diagnostics)
                except Exception as exc:
                    log("job %s worker crashed: %s: %s" % (job_id, exc.__class__.__name__, exc))

        try:
            while True:
                # Clear before sampling futures so a completion during this round wakes the next claim.
                self._claim_wake.clear()
                if self._stop.is_set():
                    break
                reap({f for f in active if f.done()})
                # Upkeep first, every round: before the remote-config hold (so `agent sync` answers even while a configuration
                # change waits for idle) and before waiting for a free slot (a full agent is still present).
                upkeep_due = self._maintain_due
                self._maintain_due = False
                self.maintain(force=upkeep_due)
                if self.remote_config is not None and self.remote_config(self, bool(active)):
                    self._claim_wake.wait(interval)
                    continue
                if len(active) >= self.max_parallel:
                    self._claim_wake.wait(max(interval, .05))
                    continue
                try:
                    claim = self._next_claim()
                    backoff = interval
                except Exception as exc:
                    self._note_loop_error(exc)
                    self._stop.wait(backoff)
                    backoff = min(60, max(interval, backoff * 2))
                    continue
                self._loop_errors.clear()
                if claim in LOGIN_OUTCOMES:
                    self._stop.wait(60)
                    continue
                if claim in HOLD_OUTCOMES:
                    self.maintain()
                    if claim == "idle":
                        self._claim_wake.wait(interval)
                    else:
                        self._stop.wait(interval)
                    continue
                future = pool.submit(self.handle, claim)
                active[future] = (claim.get("job") or {}).get("id", "?")
                future.add_done_callback(lambda _: self._claim_wake.set())
        finally:
            self.stop()
            pending = list(active)
            if pending:
                log("stopping: cancelling %d running job(s)" % len(pending))
            _, stuck = wait(pending, timeout=SHUTDOWN_GRACE_SECONDS)
            reap([f for f in pending if f.done()])
            if stuck:
                log("stopping: %d job(s) did not finish within %d s; their locks stay fenced"
                    % (len(stuck), SHUTDOWN_GRACE_SECONDS))
            pool.shutdown(wait=False)
        log("stopped")

    def _observed_now(self):
        clock = getattr(self.cloud, "observed_now", None)
        if callable(clock):
            return clock()
        return datetime.now(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")

    def _report(self, claim: Dict[str, Any], events: list, flush=True) -> None:
        job_id, attempt_id = claim["job"]["id"], claim["attempt_id"]
        with self._controls_lock:
            control = self._controls.get(attempt_id)
        with self._report_lock:
            if control is not None and getattr(control, "started", False):
                # Control acknowledgements and approval requests come first:
                # they happened before whatever this call reports.
                taken = control.take_events()
                for event in taken:
                    if event.get("type") == "approval_requested":
                        lag = time.monotonic() - control.emitted_at.pop(event.get("request_id"), time.monotonic())
                        if lag >= SLOW_UPLOAD_LOG_SECONDS:
                            self.log("approval request waited %.1fs before it was queued (job %s)" % (lag, job_id))
                events = taken + list(events)
            # A job with a control has side events (protocol 2) between
            # `running` and its terminal event: each event takes the next
            # sequence number. Other jobs keep their fixed numbers (a replayed
            # event with the same seq is ignored by the outbox).
            last = self.db.last_remote_seq(job_id, attempt_id) if events and control is not None else None
            for event in events:
                event = dict(event)
                if last is not None:
                    last = max(int(event.get("seq") or 0), last + 1)
                    event["seq"] = last
                if event.get("type") == "failed":
                    self._health_due = True  # re-check the computer after a failure
                # Stamp the phase when observed, before durable enqueue. flush_outbox
                # replays this payload unchanged even after restart/network delay.
                if claim["job"].get("work_session_id"):
                    event.pop("output_tail", None)
                event = self._outbound(event)
                event.setdefault("observed_at", self._observed_now())
                self.db.queue_remote_event(job_id, attempt_id, claim["lease_epoch"], event)
        if not flush:
            return
        try:
            self.flush_outbox()
        except Exception:
            pass

    def _outbound(self, event: Dict[str, Any]) -> Dict[str, Any]:
        """The only shape of an event that may leave this computer: secrets
        masked in every free-text field, and no output tail when the user
        switched uploads off. Applied before the durable enqueue, so the
        outbox never stores what could not be sent."""
        event = dict(event)
        if not self.upload_output_tail:
            event.pop("output_tail", None)
        for key in ("message", "result_summary", "output_tail", "summary"):
            if isinstance(event.get(key), str):
                event[key] = redact(event[key])
        if isinstance(event.get("summary"), str):
            event["summary"] = event["summary"][:approvals.SUMMARY_CHARS]
        if "input" in event:
            event["input"] = approvals.safe_input(event["input"])
        if isinstance(event.get("reply"), str):
            event["reply"] = safe_reply(event["reply"])
        for key in ("artifacts", "result", "reasons"):
            if key in event:
                event[key] = results.redact_all(event[key])
        if "import_result" in event:
            event["import_result"] = results.redact_deep(event["import_result"])
        if "dev_status" in event:
            event["dev_status"] = results.redact_deep(event["dev_status"])
        if "usage" in event:
            # Numbers and a model name: nothing to mask, but always in the contract's shape and bounds (Valley
            # refuses the whole event otherwise).
            bounded = usage.clean(event["usage"])
            if bounded is None:
                event.pop("usage")
            else:
                event["usage"] = bounded
        if isinstance(event.get("check_result"), dict):
            check = results.redact_all(event["check_result"])
            check["output_tail"] = (checks.bounded_tail(check.get("output_tail") or "")
                                    if self.upload_output_tail else "")
            event["check_result"] = check
        tail = event.get("output_tail")
        if isinstance(tail, str):
            # Masks can be longer than what they hide; keep Valley's bound.
            while len(tail.encode("utf-8")) > OUTPUT_TAIL_BYTES:
                cut = tail.find("\n")
                tail = tail[cut + 1:] if 0 <= cut < len(tail) - 1 else tail[len(tail) // 4 + 1:]
            event["output_tail"] = tail
        return event

    def _post_samples(self, provider: str, adapter: Any, samples: list, now: float = None) -> int:
        """Map local vendor readings to de-identified Valley samples and post
        them so the server's quota gate reflects real availability."""
        if not samples:
            return 0
        now = now if now is not None else time.time()
        binding = self._pool_binding(provider)
        pool_id, profile_id = binding[:2]
        # One pool per tool account: the same account on two computers is one
        # card, two accounts are two. The key is an opaque digest.
        key = None
        if hasattr(adapter, "account_key"):
            try:
                key = adapter.account_key()
            except Exception:
                key = None
        if key and pool_id == "pool-" + provider:
            pool_id = "%s-%s" % (pool_id, key)
        # Two-field legacy/display bindings remain non-authoritative. Only an
        # explicitly verified third flag can identify the authenticated pool.
        authoritative = len(binding) == 3 and binding[2] is True
        payloads = []
        for s in samples:
            try:
                payloads.append(quota.payload_from_reading(
                    s.bucket_key, s.tool, s.used_pct, s.reset_at, s.window_mins,
                    pool_id, profile_id, now, source=getattr(s, "source", "runner"),
                    pool_authoritative=authoritative,
                    codex_ordinary_usage_allowed=getattr(s, "codex_ordinary_usage_allowed", None),
                ))
            except ValueError:
                continue
        if not payloads:
            return 0
        try:
            self.cloud.post_quota_samples(self.access_token(), payloads)
        except Exception:
            return 0
        return len(payloads)

    def _note_quota_skipped(self, provider: str, adapter: Any) -> None:
        """Log that `provider` is not being read, and why, once per distinct reason."""
        try:
            reason = str(adapter.quota_unavailable_reason())
        except Exception:
            reason = "本机读不到该工具的额度"
        if self._quota_skipped.get(provider) == reason:
            return
        self._quota_skipped[provider] = reason
        self.log("quota: %s skipped（%s）" % (provider, reason))

    def report_quota(self, now: float = None) -> int:
        """Read on-demand quota from adapters that support it and report it to
        Valley. This is what lets a parked (waiting_quota) Plan be re-queued when
        its pool recovers, without needing a run to discover it."""
        return sum(self.report_quota_counts(now).values())

    def report_quota_counts(self, now: float = None) -> Dict[str, int]:
        """Samples posted per provider (0 when the adapter cannot read or failed)."""
        now = now if now is not None else time.time()
        counts: Dict[str, int] = {}
        for provider, adapter in self.adapters.items():
            caps = getattr(adapter, "capabilities", lambda: {})()
            if not caps.get("can_read_quota"):
                self._note_quota_skipped(provider, adapter)
                continue
            self._quota_skipped.pop(provider, None)
            try:
                samples = adapter.read_limits()
            except Exception:
                counts[provider] = 0
                continue
            counts[provider] = self._post_samples(provider, adapter, samples or [], now)
        return counts

    def flush_outbox(self) -> None:
        # Parallel jobs flush too: one batch is never sent twice at once.
        asked = time.monotonic()
        with self._flush_lock:
            got = time.monotonic()
            self._flush_post = 0.0
            self._flush_batches = 0
            try:
                self._flush_outbox()
            finally:
                lock_wait, post = got - asked, self._flush_post
                if lock_wait + (time.monotonic() - got) >= SLOW_UPLOAD_LOG_SECONDS:
                    self.log("slow upload: lock_wait=%.1fs post=%.1fs batches=%d (waited for this computer's own flush "
                             "lock, then sent to Valley)" % (lock_wait, post, self._flush_batches))

    def _flush_outbox(self) -> None:
        self._note_paused_batches()
        batches = {}
        # A batch Valley kept refusing has been stopped (see _refuse_batch): it is not even looked at here, so it
        # costs this round nothing and never delays another attempt, the claim or a heartbeat.
        for row in self.db.sendable_remote_events():
            key = (row["job_id"], row["attempt_id"], row["lease_epoch"])
            batches.setdefault(key, []).append(row)
        # Insertion-ordered groups preserve durable attempt order (UUID lexical
        # order is not chronology). Never split an attempt's terminal batch:
        # Valley may close a cancelled attempt at the end of the first request.
        # Valley may refuse one attempt's events for good (409: the lease was
        # lost, e.g. across a Valley restart). That batch stays queued, but it
        # must not hold back the other attempts or the next claim.
        refused = None
        for key, rows in batches.items():
            job, attempt, epoch = key
            retry = self.db.remote_event_retry(job, attempt, epoch)
            if retry is not None and time.time() < retry["retry_at"]:
                continue
            if self._fast_live(key):
                self._wait_fast(key)
                rows = self.db.pending_remote_events_for(job, attempt, epoch)
                if not rows or self.db.remote_event_paused(job, attempt, epoch):
                    continue  # acknowledged meanwhile, or the approval path was refused for the last time
            rows.sort(key=lambda row: row["seq"])
            # Pairing/refresh problems are not this batch's fault: they still
            # propagate to the claim loop's own handling.
            token = self.access_token()
            posted = time.monotonic()
            try:
                self._flush_batches += 1
                try:
                    self.cloud.append_events(token, job, attempt, epoch, [row["payload"] for row in rows])
                finally:
                    self._flush_post += time.monotonic() - posted
            except CloudError as exc:
                if exc.status == 401:
                    raise
                if exc.status != 409:
                    # Valley answered, but not with success: this attempt's
                    # problem, not the other batches' or the claim's.
                    if self._still_pending(rows):
                        self._defer_failed_batch(key, rows, exc, retry)
                    continue
                # A stale/conflicting attempt must not block presence, claims
                # or unrelated result batches. Never treat conflict as an ACK.
                self._refuse_batch(key)
                refused = refused or exc
                continue
            except Exception as exc:
                # No response at all (timeout, network): the next batch would
                # wait out the same timeout, so this round ends here. The
                # batch stays queued and is tried again after its delay. A slow
                # request that fails after a newer one already got these events
                # acknowledged has nothing left to retry.
                if self._still_pending(rows):
                    self._defer_failed_batch(key, rows, exc, retry)
                break
            self.db.mark_remote_events_sent([row["id"] for row in rows])
            self.db.clear_remote_event_retry(job, attempt, epoch)
            self._outbox_failures_logged.pop(key, None)
        if batches:
            self.db.prune_sent_remote_events(time.time() - OUTBOX_RETENTION_SECONDS)
        if refused is not None:
            raise refused

    def _refuse_batch(self, key) -> None:
        """Valley answered 409 for this attempt: keep its events, retry rarely, and stop after a bounded run.

        A 409 is Valley's generic conflict (a lost lease, an attempt that already ended, a gap in the sequence), so
        one answer proves neither that the events arrived nor that they never will. The batch is retried once a
        minute; OUTBOX_REFUSED_PAUSE_AFTER refusals in a row stop its automatic sending, durably (a restart or
        an hour later does not resume it). Stopping changes no event and marks nothing sent or discarded; a person
        decides with `agent retry-results` or `agent discard-results`."""
        job, attempt, epoch = key
        now = time.time()
        state = self.db.refuse_remote_events(job, attempt, epoch, now, now + OUTBOX_REFUSED_RETRY_SECONDS,
                                             OUTBOX_REFUSED_PAUSE_AFTER)
        if state is None:
            return  # acknowledged or set aside while the request was in flight
        if state["newly_paused"]:
            self._paused_noted.add(key)
            kept = ("%d 条事件原样保留在本机队列，未标记为已送达，也未丢弃，不影响其他回报和领取新任务；"
                    "处理方式见 `timetrace agent doctor`。" % state["pending_events"])
            if state["basis"] == HOLD_LEGACY_REFUSED:
                self.log("任务 %s 第 %s 次执行（attempt %s）的回报：升级前旧版本累计失败 %d 次（不区分失败类型），最后一次是 HTTP 409；"
                         "升级后重新发送了一次来核对，Valley 仍回复 HTTP 409，已停止自动重试。%s"
                         % (job, epoch, attempt, state["legacy_failures"] or 0, kept))
            else:
                self.log("Valley 连续 %d 次拒绝了任务 %s 第 %s 次执行（attempt %s）的回报（HTTP 409）；已停止自动重试。%s"
                         % (state["refused"], job, epoch, attempt, kept))
        elif not state["paused"] and self._outbox_failures_logged.get(key) != "HTTP 409":
            self._outbox_failures_logged[key] = "HTTP 409"
            self.log("Valley 拒绝了任务 %s 第 %s 次执行（attempt %s）的回报（HTTP 409）；"
                     "事件保留在本机队列，不影响其他回报和领取新任务；不会自动丢弃，见 `timetrace agent doctor`。"
                     % (job, epoch, attempt))

    def _note_paused_batches(self) -> None:
        """Say once per process which batches are stopped, and which are about to be sent once more to be checked.

        Only what the record shows is said: a stop is "N refusals in a row" (confirmed) or "an older Runner's many
        failures, the last answer 409, and a fresh request that was refused too" (legacy_refused); the older
        numbers alone are never worded as "Valley kept answering 409"."""
        for batch in self.db.paused_remote_batches():
            key = (batch["job_id"], batch["attempt_id"], batch["lease_epoch"])
            if key in self._paused_noted:
                continue
            self._paused_noted.add(key)
            if batch["basis"] == HOLD_LEGACY_REFUSED:
                why = ("升级前旧版本累计失败 %d 次且最后一次是 HTTP 409，升级后重新发送一次核对，Valley 仍回复 HTTP 409"
                       % (batch["legacy_failures"] or 0))
            elif batch["basis"] == HOLD_CONFIRMED:
                why = "Valley 连续 %d 次回复 HTTP 409" % batch["refused"]
            else:
                why = "按本机记录"
            self.log("任务 %s 第 %s 次执行（attempt %s）的回报已停止自动重试（%s）；"
                     "事件原样保留在本机队列，未标记为已送达，也未丢弃；处理方式见 `timetrace agent doctor`。"
                     % (batch["job_id"], batch["lease_epoch"], batch["attempt_id"], why))
        for batch in self.db.unchecked_remote_batches():
            key = (batch["job_id"], batch["attempt_id"], batch["lease_epoch"])
            if key in self._unchecked_noted:
                continue
            self._unchecked_noted.add(key)
            self.log("任务 %s 第 %s 次执行（attempt %s）的回报在升级前的旧版本里累计失败 %d 次（不区分失败类型），最后一次是 HTTP 409；"
                     "这不能证明 Valley 现在仍会拒收，将重新发送一次原始事件来核对：收到确认就原样送达，"
                     "再次收到 HTTP 409 才会停止自动发送并保留；网络错误、401、429、5xx 不算拒收，按原退避重试。"
                     % (batch["job_id"], batch["lease_epoch"], batch["attempt_id"], batch["legacy_failures"] or 0))

    def _still_pending(self, rows) -> bool:
        ids = [row["id"] for row in rows]
        marks = ",".join("?" for _ in ids)
        left = self.db.conn.execute(
            "SELECT COUNT(*) FROM remote_outbox WHERE id IN (" + marks + ") AND sent_at IS NULL", ids).fetchone()[0]
        return bool(left)

    def _append(self, token, job, attempt, epoch, payloads, timeout=None):
        if timeout and self._append_timeout_kw:
            return self.cloud.append_events(token, job, attempt, epoch, payloads, timeout=timeout)
        return self.cloud.append_events(token, job, attempt, epoch, payloads)

    # Result events (the end of a run) never take the approval path: they keep
    # the normal flush, in one piece, exactly as before.
    _RESULT_EVENT_TYPES = ("completed", "failed", "cancelled", "waiting_quota", "waiting_local_auth", "waiting_input")

    def _fast_rows(self, key):
        """The attempt's unacknowledged events up to, not including, its first result event."""
        rows = []
        for row in self.db.pending_remote_events_for(*key):
            if row["payload"].get("type") in self._RESULT_EVENT_TYPES:
                break
            rows.append(row)
        return rows

    def _upload_due(self, claim) -> bool:
        """Events of this attempt wait and their backoff (if any) has run out."""
        key = (claim["job"]["id"], claim["attempt_id"], claim["lease_epoch"])
        if self.db.remote_event_paused(*key):
            return False  # stopped for good: the pump has nothing to wake up for
        retry = self.db.remote_event_retry(*key)
        if retry is not None and time.time() < retry["retry_at"]:
            return False
        return bool(self._fast_rows(key))

    def fast_begin(self, claim) -> None:
        key = (claim["job"]["id"], claim["attempt_id"], claim["lease_epoch"])
        with self._fast_cond:
            self._fast_inflight.setdefault(key, []).append(
                time.monotonic() + approval_delivery.APPROVAL_UPLOAD_STUCK_AFTER_SECONDS)

    def fast_end(self, claim) -> None:
        key = (claim["job"]["id"], claim["attempt_id"], claim["lease_epoch"])
        with self._fast_cond:
            marks = self._fast_inflight.get(key)
            if marks:
                marks.pop(0)
                if not marks:
                    del self._fast_inflight[key]
            self._fast_cond.notify_all()

    def _fast_live(self, key):
        """Deadlines of this attempt's approval-path uploads that still count (a stuck one expires)."""
        now = time.monotonic()
        with self._fast_cond:
            return [d for d in self._fast_inflight.get(key, ()) if d > now]

    def _wait_fast(self, key) -> None:
        """The normal flush lets an approval-path upload of the same attempt finish first, so the two
        do not send the same events side by side. The wait ends at the latest deadline: a stuck
        upload never makes a flush wait more than APPROVAL_UPLOAD_STUCK_AFTER_SECONDS."""
        with self._fast_cond:
            while True:
                now = time.monotonic()
                live = [d for d in self._fast_inflight.get(key, ()) if d > now]
                if not live:
                    return
                self._fast_cond.wait(max(.01, max(live) - now))

    def _upload_attempt(self, claim, force: bool = True) -> None:
        """Approval path (see approval_delivery): send this attempt's whole
        unacknowledged tail now, without the global flush lock, with a short
        timeout and one immediate retry. Replays are harmless: Valley skips
        what it already holds. Leaves anything it cannot send to the normal
        flush and its backoff."""
        job, attempt, epoch = claim["job"]["id"], claim["attempt_id"], claim["lease_epoch"]
        key = (job, attempt, epoch)
        if self.db.remote_event_paused(*key):
            return  # Valley kept refusing this attempt; its events wait for a person (`agent retry-results`)
        retry = self.db.remote_event_retry(*key)
        if retry is not None and time.time() < retry["retry_at"] and (retry["status"] == 409 or not force):
            return  # refused (409), or a background retry that must wait out its backoff
        # A new event (force) is tried at once even inside a backoff that an
        # earlier, slower failure set: events are rare and small, and this is
        # how "the old upload is slow" is told from "Valley is down" (the two
        # bounded tries below fail fast when Valley is down).
        self._upload_rows(key, retry)

    def _upload_rows(self, key, retry) -> None:
        job, attempt, epoch = key
        rows = self._fast_rows(key)
        if not rows:
            return
        payloads, failure = [row["payload"] for row in rows], None
        for tries in range(approval_delivery.APPROVAL_UPLOAD_ATTEMPTS):
            began = time.monotonic()
            try:
                self._append(self.access_token(), job, attempt, epoch, payloads,
                             approval_delivery.APPROVAL_UPLOAD_TIMEOUT_SECONDS)
            except CloudError as exc:
                if exc.status == 401:
                    return
                if exc.status == 409:
                    # Only a real refusal backs off: another upload may already have got these events
                    # acknowledged (Valley then skips them, so 409 cannot come from a replay).
                    if self._still_pending(rows):
                        self._refuse_batch(key)
                    return
                failure = exc
            except Exception as exc:
                failure = exc
            else:
                self.db.mark_remote_events_sent([row["id"] for row in rows])
                self.db.clear_remote_event_retry(*key)
                self._outbox_failures_logged.pop(key, None)
                return
            self.log("approval upload %d/%d for job %s failed after %.1fs (%s)" % (
                tries + 1, approval_delivery.APPROVAL_UPLOAD_ATTEMPTS, job, time.monotonic() - began,
                failure.__class__.__name__))
        if self._still_pending(rows):
            self._defer_failed_batch(key, rows, failure, retry)

    def _defer_failed_batch(self, key, rows, exc, retry) -> None:
        """Keep a batch whose upload failed (anything but 409/401) and retry it
        after 5 s, doubling with each failure up to OUTBOX_ERROR_RETRY_SECONDS:
        a blip recovers at once, a long outage settles at one try per cap. The
        failure is written once per batch until it changes; only its type and
        status, never the exception text."""
        job, attempt, epoch = key
        status = exc.status if isinstance(exc, CloudError) else 0
        failures = (retry["failures"] if retry else 0) + 1
        delay = min(OUTBOX_ERROR_RETRY_SECONDS, OUTBOX_ERROR_RETRY_FIRST_SECONDS * 2 ** min(failures - 1, 8))
        now = time.time()
        if not self.db.defer_remote_events(job, attempt, epoch, status, now, now + delay):
            return  # stopped while this upload was in flight: its late answer records nothing
        failure = "HTTP %d" % status if status else exc.__class__.__name__
        if self._outbox_failures_logged.get(key) != failure:
            self._outbox_failures_logged[key] = failure
            self.log("result upload failed: job %s attempt %s: %s; %d event(s) retained locally; retrying with backoff up to %ds"
                     % (job, attempt, failure, len(rows), OUTBOX_ERROR_RETRY_SECONDS))

    def _note_loop_error(self, exc) -> None:
        """The claim loops retry after any error; say so once per distinct error
        instead of staying silent for hours."""
        key = (type(exc).__name__, str(exc)[:200])
        if key in self._loop_errors:
            return
        if len(self._loop_errors) >= 50:
            self._loop_errors.clear()
        self._loop_errors.add(key)
        self.log("领取循环出错，将退避重试：%s: %s" % key)
