"""argparse front-end. Every subcommand is a thin wrapper over the modules."""
import argparse
from datetime import datetime
import fcntl
import hashlib
import json
import os
import platform
import re
import plistlib
import shlex
import shutil
import signal
import subprocess
import sys
import uuid
import time
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import quote, urlparse, parse_qsl, urlencode

from timetrace import (__version__, audit, checks, config, folder, health, limits, pairscreen, pause, prerequisites,
                       process, qr, quota, render, runner_state, scheduler, statusline_hook, sync, toolpath, worktree)
from timetrace.agent import PROTOCOL_VERSION, Agent, install_stop_handlers, restore_handlers
from timetrace.sleepguard import SleepGuard
from timetrace.checkpoints import WORK_SESSION_PREFIX
from timetrace.cloud import CloudClient, CloudError, LoginExpired
from timetrace.credentials import CredentialStore, SessionManager, device_identity
from timetrace.db import Database
from timetrace.local_sessions import Importer as LocalSessionImporter
from timetrace.dispatch import SlotLimits, adapter_capabilities, lock_diagnostics
from timetrace.models import (BLOCKED, CODEX, EV_SAMPLE_FAILURE, EV_TASK_INTERRUPTED, EV_TASK_WAITING, FAILED,
                         PENDING, RUNNABLE, RUNNING, TOOLS, ACP_TOOLS, Sample)


def _open(args: argparse.Namespace):
    home = config.home()
    config.ensure_dirs(home)
    cfg = config.load(home)
    db = Database(home / "timetrace.db")
    return home, cfg, db


def _adapters(cfg: Dict[str, Any]):
    from timetrace.adapters import build_adapters  # imported lazily: only run/status need tools
    return build_adapters(cfg)


def _log(msg: str) -> None:
    print(time.strftime("%Y-%m-%d %H:%M:%S%z"), msg, flush=True)


def _cloud(cfg: Dict[str, Any]) -> CloudClient:
    return CloudClient(str(cfg["cloud_base_url"]), device_id=device_identity(config.home()))


def _flock_file(path: Path, shared: bool = False):
    """Open `path` and take its flock without waiting; None when someone holds a conflicting lock."""
    lock_file = open(path, "a+")
    try:
        fcntl.flock(lock_file, (fcntl.LOCK_SH if shared else fcntl.LOCK_EX) | fcntl.LOCK_NB)
    except BlockingIOError:
        lock_file.close()
        return None
    return lock_file


def _acquire_execution_lock(home: Path):
    """agent.lock held EXCLUSIVELY: the way every `timetrace run` and `timetrace agent run` up to 0.6.4 takes
    it, and the way a queue running alone still takes it. Nothing else can hold agent.lock then."""
    return _flock_file(home / "agent.lock")


class _AgentLocks:
    """What a running agent daemon holds: agent.lock SHARED and agent-role.lock exclusive."""

    def __init__(self, role, shared):
        self._files = (shared, role)

    def close(self) -> None:
        for f in self._files:
            f.close()


def _acquire_agent_lock(home: Path):
    """The agent daemon's hold on agent.lock. It is SHARED, so a queue may take it shared too and run beside
    the agent, while an older `timetrace run` / `timetrace agent run` (exclusive, no waiting) is kept out for as
    long as any current participant is online: no gap when the agent leaves, no `_recover_running` of an older
    queue on a task that is being run. agent-role.lock keeps it to one agent."""
    role = _flock_file(home / "agent-role.lock")
    if role is None:
        return None
    shared = _flock_file(home / "agent.lock", shared=True)
    if shared is None:
        role.close()
        return None
    return _AgentLocks(role, shared)


class _SchedulerGuard:
    """What lets the local queue (`timetrace run`) run.

    Its own lock keeps two queues apart. Then it takes agent.lock either exclusively, as it always did (nothing
    else is running: mode "exclusive", which also keeps an agent from starting beside it), or shared when a
    current agent daemon holds it shared (mode "beside-agent"), where it must obey the shared coding-slot limits
    (see scheduler._dispatch). It keeps that hold until it exits, so the agent leaving never opens a window for an
    older queue. A lock held exclusively by anything else, an agent or a queue of an older version, which cannot
    know it has company, keeps the queue out (fail closed: upgrade that agent first)."""

    def __init__(self, home: Path):
        self.home = Path(home)
        self.mode: Optional[str] = None
        self._role = None
        self._agent = None

    def acquire(self) -> Optional[str]:
        self._role = _flock_file(self.home / "scheduler.lock")
        if self._role is None:
            return "error: another timetrace scheduler is already running"
        self._agent = _acquire_execution_lock(self.home)
        if self._agent is not None:
            self.mode = "exclusive"
            return None
        self._agent = _flock_file(self.home / "agent.lock", shared=True)
        if self._agent is not None:
            self.mode = "beside-agent"
            return None
        self.release()
        return ("error: another timetrace agent is already running (an agent or queue of an older version cannot "
                "share the lock: stop it, or upgrade the agent first)")

    def release(self) -> None:
        for f in (self._agent, self._role):
            if f is not None:
                f.close()
        self._agent = self._role = self.mode = None


def _pair_link(user_code: str, name: str, expires_at: Optional[int] = None) -> str:
    """The timetrace://pair link shown as a QR code. Only the short user code, a
    display name and its expiry — never the device code or any token. The name
    is dropped when it would not fit a version-6 QR code."""
    base = "timetrace://pair?code=%s" % quote(user_code, safe="")
    tail = ("&exp=%d" % expires_at if expires_at else "") + "&platform=darwin&v=1"
    with_name = "%s&name=%s%s" % (base, quote(name, safe=""), tail)
    try:
        qr.encode(with_name, levels=("M",))
        return with_name
    except ValueError:
        return base + tail


def _live_countdown(screen: "pairscreen.PairScreen") -> bool:
    """Rewrite the countdown in place only on a real terminal tall enough to
    still show the countdown line (cursor-up stops at the top of the screen)."""
    if not sys.stdout.isatty() or os.environ.get("TERM", "") == "dumb":
        return False
    return shutil.get_terminal_size((80, 24)).lines > screen.rows_below_countdown() + 2


def _phone_pair_link(link):
    """Keep the authoritative v2 link; omit display hints if too dense for terminal QR."""
    try:
        qr.encode(link, levels=("M",))
        return link
    except ValueError:
        uri = urlparse(link)
        values = [(key, value) for key, value in parse_qsl(uri.query) if key != "name"]
        return uri._replace(query=urlencode(values, quote_via=quote)).geturl()


def pair_computer(cfg: Dict[str, Any], db: Database, home: Path, out=print, max_rounds: int = 5, input_fn=None) -> int:
    """Device-code pairing with the phone (QR code or typed code). Stores the
    runner credentials in the Keychain and reports inventory and quota. An
    expired code is replaced by a fresh one, up to `max_rounds` times."""
    cloud = _cloud(cfg)
    existing = CredentialStore().load()
    if existing is not None:
        runner = existing.get("runner") if isinstance(existing, dict) else None
        runner_id = runner.get("id") if isinstance(runner, dict) else None
        if not isinstance(runner_id, str) or not runner_id or len(runner_id) > 32:
            out("本机绑定记录无法核对，请先恢复或解绑原绑定；未创建新的配对码。")
            return 1
        cloud.previous_runner_id = runner_id
    name = platform.node() or "Mac"
    colour = out is print and pairscreen.color_supported()
    previous = ""
    for round_no in range(max_rounds):
        auth = cloud.create_phone_authorization(name, "darwin", __version__, previous)
        previous = auth["device_code"]
        if round_no:
            out()
            out("上一个二维码已过期，已生成新的二维码：")
        out()
        expires_in = int(auth["expires_in"])
        # Black on white whatever the terminal theme, so the phone sees dark
        # modules on a light background.
        screen = pairscreen.PairScreen(_phone_pair_link(auth["verification_uri"]),
                                       name, auth["user_code"], expires_in, ansi=colour,
                                       colours=pairscreen.black_on_white())
        for line in screen.lines():
            out(line)
        out("手机核对电脑后会显示 4 位数字，请回到这里输入。")
        tick = None
        if out is print and _live_countdown(screen):
            def tick(remaining, screen=screen):
                sys.stdout.write(screen.update_sequence(remaining, extra_below=1))
                sys.stdout.flush()
        result = _await_pairing(cloud, auth, cfg, db, home, out, tick=tick, input_fn=input_fn)
        if result is not None:
            return result
    if out is print:
        print("多次过期仍未完成绑定，请重新运行命令", file=sys.stderr)
    else:
        out("多次过期仍未完成绑定，请重新运行命令")
    return 1


def _pair_server_time(value):
    # Python 3.9 only accepts 3/6 fractional digits; Go emits RFC3339Nano 1..9.
    normalized = re.sub(r"\.(\d{1,9})(?=Z$|[+-])",
                        lambda match: "." + match.group(1)[:6].ljust(6, "0"), value)
    return datetime.fromisoformat(normalized.replace("Z", "+00:00"))


def _pair_pause(seconds, deadline, tick) -> None:
    """Wait `seconds`, a second at a time, but never past the code's own expiry."""
    end = min(deadline, time.time() + seconds)
    while True:
        # Read the clock once per turn: a second look could land past `end`
        # and hand sleep() a negative time.
        remaining = end - time.time()
        if remaining <= 0:
            return
        if tick is not None:
            tick(max(0.0, deadline - end + remaining))
        time.sleep(min(1.0, remaining))


def _await_pairing(cloud, auth, cfg, db, home, out, tick=None, input_fn=None) -> Optional[int]:
    """Poll one authorization. Returns 0 once bound, None when it expired.
    `tick(remaining_seconds)` is called every second between polls.

    A 429 from Valley is not a refusal of the pairing: the same device code (and
    the digits already typed) are kept, the next request waits what Retry-After
    asked (never less than the polling interval), and the code's expiry is not
    extended. If the server is still limiting when the code expires, pairing
    stops with 1 rather than asking a limited server for a new code."""
    deadline = time.time() + int(auth["expires_in"])
    interval = max(1, int(auth.get("interval") or 5))
    digits = None
    phone_window = False
    limited = False
    attempts_due = False  # wrong digits whose remaining count could not be read yet

    def rate_limited(exc) -> None:
        nonlocal limited
        wait = max(interval, exc.retry_after or 0)
        if not limited:
            out("服务端限流，约 %d 秒后继续；配对码不变，无需重新扫码。" % wait)
        limited = True
        _pair_pause(wait, deadline, tick)

    while time.time() < deadline:
        try:
            approval = cloud.poll_device_authorization(auth["device_code"])
        except CloudError as exc:
            if exc.status != 429:
                raise
            rate_limited(exc)
            continue
        limited = False
        status = approval.get("status")
        if attempts_due:
            attempts_due = False
            if status == "waiting_phone" and "attempts_remaining" in approval:
                out("剩余 %s 次。" % approval["attempts_remaining"])
        if status in ("waiting_phone", "activated") and auth.get("pairing_version") == 2:
            if not phone_window and approval.get("server_now") and approval.get("expires_at"):
                start = _pair_server_time(approval["server_now"])
                end = _pair_server_time(approval["expires_at"])
                deadline = time.time() + max(0, (end - start).total_seconds())
                phone_window = True
            if digits is None:
                try:
                    answer = (input_fn or input)("输入手机上显示的 4 位数字（5 分钟内有效，最多错 3 次）：")
                    if answer is None:
                        out("尚未完成绑定；请在手机取消，或等待验证码过期。")
                        return 1
                    digits = answer.strip()
                except (EOFError, KeyboardInterrupt):
                    out("尚未完成绑定；请在手机取消，或等待验证码过期。")
                    return 1
            try:
                credentials = cloud.activate_phone(auth["device_code"], digits)
                return _finish_pairing(cloud, credentials, cfg, db, home, out)
            except CloudError as exc:
                if exc.status == 401:
                    digits = None
                    try:
                        current = cloud.poll_device_authorization(auth["device_code"])
                    except CloudError as poll_exc:
                        if poll_exc.status != 429:
                            raise
                        # Same backoff as any other limited request; the poll
                        # after the wait says how many attempts are left.
                        out("数字不正确；剩余次数待限流结束后核对。")
                        attempts_due = True
                        rate_limited(poll_exc)
                        continue
                    out("数字不正确，剩余 %s 次。" % current.get("attempts_remaining", "未知"))
                    if current.get("status") == "locked":
                        out("已错 3 次，本次绑定已锁定；请重新运行绑定。")
                        return 1
                    if current.get("status") in ("expired", "cancelled"):
                        out("本次绑定已过期或取消。")
                        return 1
                elif exc.status == 410:
                    return None
                elif exc.status == 409:
                    out(str(exc) if exc.code == 40901 else "本次绑定已锁定或取消；请重新开始。")
                    return 1
                elif exc.status == 429:
                    # The gateway turned it away before the pairing handler: no
                    # attempt was used. Same confirmation, same digits, later.
                    rate_limited(exc)
                    continue
                elif exc.status and exc.status < 500:
                    raise
                else:
                    out("结果尚未确认，正在重试同一笔电脑确认…")
            except OSError:
                out("网络中断，正在重试同一笔电脑确认…")
        elif status == "approved":
            if auth.get("pairing_version") == 2:
                out("服务端配对协议不匹配，未完成绑定。")
                return 1
            credentials = cloud.activate(auth["device_code"], approval["activation_code"])
            return _finish_pairing(cloud, credentials, cfg, db, home, out)
        if status in ("locked", "cancelled"):
            out("本次绑定已锁定或取消；请重新开始。")
            return 1
        if status == "expired":
            return None
        if tick is None:
            time.sleep(interval)
            continue
        for _ in range(interval):
            tick(max(0.0, deadline - time.time()))
            time.sleep(1)
    if limited:
        out("配对码已过期，服务端仍在限流，未能完成绑定；请稍后重新运行绑定。")
        return 1
    return None


def _finish_pairing(cloud, credentials, cfg, db, home, out):
    credentials["expires_at"] = int(time.time()) + int(credentials.get("expires_in") or 900)
    CredentialStore().save(credentials)
    out("已绑定：%s" % credentials["runner"]["name"])
    # Report right away so the phone shows tools and quota within
    # seconds of approving, instead of after the next agent start.
    try:
        adapters = _adapters(cfg)
        token = credentials["access_token"]
        workspaces, tools = _runner_workspaces(db), _runner_tools(cfg, adapters)
        cloud.update_inventory(token, workspaces, tools, _max_parallel(cfg), _max_parallel_per_tool(cfg))
        runner_state.record(home, inventory_pushed_at=int(time.time()), inventory_workspaces=len(workspaces),
                            inventory_tools=len(tools))
        Agent(db, cloud, adapters, home, lambda: token).report_quota()
        out("已上报工具清单与额度，手机上几秒内可见")
    except Exception as exc:
        out("绑定成功，但首次上报失败：%s（Runner 启动后会重试）" % exc.__class__.__name__)
    return 0


def cmd_cloud_login(args: argparse.Namespace) -> int:
    home, cfg, db = _open(args)
    return pair_computer(cfg, db, home)


def cmd_cloud_status(args: argparse.Namespace) -> int:
    credentials = CredentialStore().load()
    if not credentials:
        print("未绑定；运行 `timetrace cloud login`")
        return 1
    runner = credentials.get("runner") or {}
    print("已绑定 %s (%s)" % (runner.get("name", "Mac"), runner.get("id", "unknown")))
    return 0


def cmd_cloud_logout(args: argparse.Namespace) -> int:
    _, cfg, _ = _open(args)
    store = CredentialStore()
    credentials = store.load()
    if credentials:
        cloud = _cloud(cfg)
        try:
            result = cloud.revoke_phone(credentials.get("refresh_token", ""))
            if not result or result.get("revoked") is not True:
                raise CloudError("revocation not acknowledged")
        except Exception as exc:
            print("尚未确认服务端解绑（%s）；保留本机凭据，请重试或在手机解绑。" % exc.__class__.__name__)
            return 1
        print("已在刻迹账号中解绑这台电脑")
    store.delete()
    print("本机 Runner 凭据已从 Keychain 删除")
    return 0


def _workspace_id(path: str) -> str:
    return hashlib.sha256(path.encode("utf-8")).hexdigest()[:24]


def add_workspace(db: Database, path: str, workspace_id: Optional[str] = None,
                  name: Optional[str] = None, kind: Optional[str] = None) -> Dict[str, str]:
    """Register a Git repo, a source folder, or an explicit project container.
    Auto detection selects git/folder; project_root must be requested."""
    path = str(Path(path).expanduser().resolve())
    if not Path(path).is_dir():
        raise ValueError("workspace must be a directory: %s" % path)
    kind = kind or folder.detect_kind(path)
    if kind not in folder.KINDS:
        raise ValueError("unknown workspace kind: %s" % kind)
    if kind == folder.GIT:
        if not worktree.is_git_repo(path):
            raise ValueError("workspace must be a git repository: %s" % path)
        branch = subprocess.run(["git", "branch", "--show-current"], cwd=path, check=True,
                                capture_output=True, text=True).stdout.strip() or "HEAD"
    else:
        # A task may write into <path>/timetrace-out/ and a mistake elsewhere is
        # only detected: never the file system root, the home directory, timetrace's
        # own data directory or any directory that contains one of them.
        home_dir = Path.home().resolve()
        timetrace_home = config.home().resolve()
        if path == "/" or folder.overlaps(path, str(timetrace_home)) or home_dir.is_relative_to(path):
            raise ValueError("folder workspace too broad: %s" % path)
        nested = folder.nested_repository(path) if kind == folder.FOLDER else None
        if nested:
            raise ValueError("folder workspace contains a git repository (%s); register the repository "
                             "itself, or a folder without one" % nested)
        branch = ""
    # A folder workspace may neither contain nor lie inside another workspace
    # (its change check and output directory would cover the other one).
    for row in db.list_workspaces():
        other_kind = row.get("kind") or folder.GIT
        if row["path"] != path and (kind == folder.FOLDER or other_kind == folder.FOLDER) \
                and folder.overlaps(path, row["path"]):
            raise ValueError("workspace overlaps registered workspace %s (%s): %s"
                             % (row["id"], row["path"], path))
    workspace_id = workspace_id or _workspace_id(path)
    db.upsert_workspace(workspace_id, name or Path(path).name, path, branch, kind=kind)
    return {"id": workspace_id, "path": path, "default_branch": branch, "kind": kind}


def cmd_workspace_add(args: argparse.Namespace) -> int:
    _, _, db = _open(args)
    try:
        added = add_workspace(db, args.path, args.id, args.name, getattr(args, "kind", None))
    except ValueError as exc:
        print("error: %s" % exc, file=sys.stderr)
        return 2
    print("workspace %s added (%s): %s" % (added["id"], added["kind"], added["path"]))
    return 0


def cmd_workspace_list(args: argparse.Namespace) -> int:
    _, _, db = _open(args)
    rows = db.list_workspaces()
    if args.json:
        print(json.dumps(rows, ensure_ascii=False, indent=2))
    elif not rows:
        print("no workspaces")
    else:
        for row in rows:
            print("%s  %s  %s  %s" % (row["id"], row.get("kind", "git"), row["name"], row["path"]))
    return 0


def cmd_workspace_remove(args: argparse.Namespace) -> int:
    _, _, db = _open(args)
    db.remove_workspace(args.id)
    print("workspace %s removed" % args.id)
    return 0


def _find_workspace(db: Database, ref: str) -> Optional[Dict[str, Any]]:
    """A registered workspace by id, name (when unique) or path."""
    rows = db.list_workspaces()
    for row in rows:
        if row["id"] == ref:
            return row
    named = [row for row in rows if row["name"] == ref]
    if len(named) == 1:
        return named[0]
    path = str(Path(ref).expanduser().resolve())
    for row in rows:
        if row["path"] == path:
            return row
    return None


def cmd_release(args):
    from timetrace import release
    home, cfg, db = _open(args)
    try:
        if args.release_cmd == "prepare":
            workspace = _find_workspace(db, args.workspace)
            if workspace is None:
                raise ValueError("unknown workspace")
            result = release.prepare(home, db, workspace, args.previous, cfg, args.timeout)
        elif args.release_cmd == "execute":
            result = release.execute(home, args.id, args.approve, cfg)
        else:
            result = release.status(home, args.id)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0 if result["state"] in ("prepared", "healthy") else 1
    except (ValueError, OSError) as exc:
        print("error: %s" % exc, file=sys.stderr)
        return 2
    finally:
        db.conn.close()


def cmd_workspace_check(args: argparse.Namespace) -> int:
    _, _, db = _open(args)
    if args.check_cmd == "list":
        if args.workspace:
            workspace = _find_workspace(db, args.workspace)
            if workspace is None:
                print("error: unknown workspace: %s" % args.workspace, file=sys.stderr)
                return 2
            rows = db.list_checks(workspace["id"])
        else:
            rows = db.list_checks()
        if not rows:
            print("no checks")
        for row in rows:
            print("%s  %s  %s" % (row["workspace_id"], row["name"], " ".join(shlex.quote(a) for a in row["argv"])))
        return 0
    workspace = _find_workspace(db, args.workspace)
    if workspace is None:
        print("error: unknown workspace: %s" % args.workspace, file=sys.stderr)
        return 2
    if not checks.valid_name(args.name):
        print("error: check name must match [a-z0-9_-]{1,40}: %r" % args.name, file=sys.stderr)
        return 2
    if args.check_cmd == "trust":
        from . import objective_checks
        argv = db.get_check(workspace["id"], args.name)
        try:
            contract = objective_checks.register(workspace["path"], args.name, argv or [],
                                                 args.objective, args.checker, args.protect)
            if args.workflow:
                with open(args.workflow, encoding="utf-8") as stream:
                    contract = objective_checks.with_workflow(db, workspace["id"], contract, json.load(stream))
        except (ValueError, OSError) as exc:
            print("error: %s" % exc, file=sys.stderr)
            return 2
        db.save_objective_check(workspace["id"], args.name, contract)
        print("objective contract registered: %s (%s)" % (args.name, contract["version"]))
        return 0
    if args.check_cmd == "remove":
        if not db.remove_check(workspace["id"], args.name):
            print("no check %s in workspace %s" % (args.name, workspace["id"]), file=sys.stderr)
            return 1
        print("check %s removed from %s" % (args.name, workspace["id"]))
        return 0
    problem = checks.argv_problem(args.command)
    if problem:
        print("error: %s" % problem, file=sys.stderr)
        return 2
    existed = db.get_check(workspace["id"], args.name) is not None
    db.save_check(workspace["id"], args.name, args.command)
    print("check %s %s for %s: %s" % (args.name, "updated" if existed else "added", workspace["id"],
                                     " ".join(shlex.quote(a) for a in args.command)))
    if not os.path.isabs(args.command[0]) and shutil.which(args.command[0]) is None:
        print("note: %s is not on this shell's PATH; the Runner may not find it either "
              "(register an absolute path)" % args.command[0])
    return 0


def _runner_workspaces(db: Database) -> list:
    """Inventory entries. `checks` names the registered check commands of
    each workspace; the commands themselves never leave this computer."""
    from .workspace_context import collect_workspace_context

    names = {}
    for row in db.list_checks():
        names.setdefault(row["workspace_id"], []).append(row["name"])
    from .project_directories import scan
    entries = []
    for row in db.list_workspaces():
        kind = row.get("kind") or folder.GIT
        entry = {"id": row["id"], "name": row["name"], "default_branch": row["default_branch"],
                 "kind": kind, "checks": sorted(names.get(row["id"], []))}
        if kind == folder.PROJECT_ROOT:
            entry["directory_inventory"] = scan(row["path"], include_checkouts=True)
            entry["enabled"] = entry["directory_inventory"]["status"] == "ok"
        else:
            entry["context"] = collect_workspace_context(row["path"])
        from .objective_checks import inventory
        contracts = inventory(db, row["id"])
        if contracts:
            entry["objective_checks"] = contracts
        entries.append(entry)
    return entries


MAX_PARALLEL_CAP = 8
# How long a job waits for another job's worktree preparation in the same
# repository (seconds, bounded by its lease) before it is deferred.
WORKSPACE_WAIT_SECONDS = 30


def _max_parallel_per_tool(cfg: Dict[str, Any]) -> Dict[str, int]:
    """AI jobs per tool on this computer (config `max_parallel_per_tool`,
    1..8 each). Only tools Valley can dispatch; an unreadable value is 1."""
    raw = cfg.get(config.PER_TOOL_KEY)
    defaults = config.DEFAULTS[config.PER_TOOL_KEY]
    raw = raw if isinstance(raw, dict) else defaults
    limits = {}
    for tool in config.PER_TOOL_TOOLS:
        value = raw.get(tool, defaults.get(tool, 1))
        try:
            value = int(value)
        except (TypeError, ValueError):
            value = 1
        limits[tool] = max(1, min(config.PER_TOOL_MAX, value))
    return limits


def _max_parallel(cfg: Dict[str, Any]) -> int:
    """Jobs of any kind this computer runs at once (1..8). Config
    `max_parallel` when the user set it (0 / absent = not set: the sum of
    the per-tool limits); an unreadable value is 1."""
    value = cfg.get("max_parallel", 0)
    if value is None or value == 0:
        value = sum(_max_parallel_per_tool(cfg).values())
    try:
        value = int(value)
    except (TypeError, ValueError):
        return 1
    return max(1, min(MAX_PARALLEL_CAP, value))


def _str_list(value) -> List[str]:
    return [v for v in value if isinstance(v, str)] if isinstance(value, list) else []


def _runner_tools(cfg: Dict[str, Any], adapters: Dict[str, Any], catalogs=None) -> list:
    """Inventory entry per adapter. `plan_tier` is display only; the zero-spend
    flag is the adapter's verified capability, never inferred from a binary."""
    tools = []
    for name, adapter in adapters.items():
        # An ACP adapter knows its own default (Cursor's binary is `cursor-agent`, not `cursor`).
        binary_of = getattr(adapter, "binary", None)
        binary = str(binary_of()) if callable(binary_of) else str(cfg.get(name, {}).get("bin", name))
        tier = adapter.plan_tier() if hasattr(adapter, "plan_tier") else None
        from timetrace.routing import identity
        routing_account, routing_model = identity(adapter)
        capabilities = adapter_capabilities(adapter)
        tools.append({
            "id": name + "-default", "provider": name, "version": "local",
            "routing_version": 1, "routing_account": routing_account, "routing_model": routing_model,
            "can_enforce_zero_spend": capabilities.get("can_enforce_zero_spend") is True,
            "can_interact": capabilities.get("can_interact") is True,
            "status": "available" if shutil.which(binary) else "unavailable",
            "plan_tier": tier or "",
        })
        if catalogs is not None:
            tools[-1]['model_catalog'] = catalogs.get(adapter)
    return tools


def cmd_agent_run(args: argparse.Namespace) -> int:
    home, cfg, db = _open(args)
    lock_file = _acquire_agent_lock(home)
    if lock_file is None:
        print("error: another timetrace agent or queue is already running", file=sys.stderr)
        return 1
    cloud = _cloud(cfg)
    state = {"sessions": SessionManager(CredentialStore(), cloud)}
    # Absolute `<tool>.bin` paths (and the node next to them) reach PATH even
    # when the LaunchAgent was installed before the tool was.
    toolpath.extend_runtime_path(str((cfg.get(name) or {}).get("bin") or "") for name in TOOLS + ACP_TOOLS)
    adapters = _adapters(cfg)

    def token() -> str:
        # Reload after an unbind so a later `timetrace cloud login` is picked up
        # without restarting the LaunchAgent.
        if getattr(state["sessions"], "credentials", "loaded") is None:
            state["sessions"] = SessionManager(CredentialStore(), cloud)
        return state["sessions"].token()

    def revoked() -> None:
        state["sessions"].invalidate_access()

    from timetrace.remote_config import RemoteConfig
    from timetrace.model_catalog import ModelCatalogCache
    catalogs = ModelCatalogCache()
    agent = Agent(db, cloud, adapters, home, token,
                  remote_config=RemoteConfig(home, cfg, adapters),
                  inventory=lambda: (_runner_workspaces(db), _runner_tools(cfg, adapters, catalogs), _max_parallel(cfg),
                                     _max_parallel_per_tool(cfg)),
                  log=_log, on_revoked=revoked,
                  upload_output_tail=bool(cfg.get("upload_output_tail", True)),
                  max_parallel=_max_parallel(cfg), max_parallel_per_tool=_max_parallel_per_tool(cfg),
                  workspace_wait=WORKSPACE_WAIT_SECONDS,
                  check_env_drop=_str_list(cfg.get("check_env_drop")),
                  check_env_keep=_str_list(cfg.get("check_env_keep")),
                  report_protocol=True,
                  health_check=lambda: health.check(adapters, db.list_workspaces(), home),
                  reset_credits=lambda: _reset_credits(adapters),
                  sleep_guard=SleepGuard() if cfg.get("prevent_sleep", True) else None,
                  user_home=str(Path.home()),
                  # Scans nothing until Valley says the person turned it on (the web 设备 page).
                  local_sessions=LocalSessionImporter(home, log=_log))
    # Startup upkeep pushes the inventory once and reports quota right away.
    agent.maintain(force=True)
    if args.once:
        print(agent.run_once())
        return 0
    # SIGTERM from launchd / Ctrl-C: stop claiming, cancel running jobs,
    # report them and release the locks before launchd's ExitTimeOut.
    previous = install_stop_handlers(agent)
    try:
        agent.run_forever(args.interval)
    finally:
        restore_handlers(previous)
    return 0


def _reset_credits(adapters: Dict[str, Any]) -> list:
    """Inventory `reset_credits`: one entry per Codex login (read only)."""
    reader = getattr(adapters.get(CODEX), "reset_credits_entry", None)
    entry = reader() if callable(reader) else None
    return [entry] if entry else []


def cmd_agent_pause(args: argparse.Namespace) -> int:
    home, _, _ = _open(args)
    value = args.agent_cmd == "pause"
    pause.set_paused(home, value)
    audit.record(home, "pause" if value else "resume", source="local")
    if value:
        print("已暂停接活：这台电脑不再领取新任务，正在运行的任务继续。手机无法解除本地暂停；运行 timetrace agent resume 恢复。")
    else:
        print("已恢复接活。")
    return 0


def cmd_agent_discard_results(args: argparse.Namespace) -> int:
    """Set aside the results of one attempt the server refused (409). By hand only, never counted as delivered."""
    home, _, db = _open(args)
    refused = [p for p in db.remote_outbox_diagnostics()
               if p["job_id"] == args.job and p["attempt_id"] == args.attempt and p["status"] == 409]
    if not refused:
        print("没有任务 %s / 尝试 %s 这个被服务器拒收（HTTP 409）的待上传批次。只有被拒收的批次可以丢弃；"
              "其它失败会自己恢复，见 timetrace agent doctor。" % (args.job, args.attempt))
        return 2
    count = sum(p["pending_events"] for p in refused)
    if not args.yes:
        print("将丢弃任务 %s / 尝试 %s 的 %d 条结果（服务器已拒收）。它们仍保留在本机数据库，但不会再上传，也不算已送达。"
              "确认请加 --yes。" % (args.job, args.attempt, count))
        return 1
    # The person's decision is written - and forced to disk - before anything is changed. If the audit log cannot take
    # it, nothing is discarded; if the process ends after the commit, the request entry is what tells the truth.
    discard_id = uuid.uuid4().hex[:12]
    ids = {"discard_id": discard_id, "job_id": args.job, "attempt_id": args.attempt, "source": "local"}
    try:
        audit.record_durable(home, "discard_requested", events=count, **ids)
    except OSError as exc:
        print("审计日志写不进去（%s），为了不留下没有记录的处置，没有丢弃任何结果；它们仍等着上传结果的处理。"
              "先让 %s 可写，再重新运行。" % (exc, audit.path(home)))
        return 3
    try:
        count = db.discard_conflicted_remote_events(args.job, args.attempt)
    except Exception as exc:
        # Whether the statement or its follow-up reached the file is not known, so the entry says exactly that.
        audit.record(home, "discard_failed", error=type(exc).__name__, database_change="unknown", **ids)
        raise
    if not count:
        audit.record(home, "discard_unchanged", reason="nothing was left to set aside", **ids)
        print("没有可丢弃的结果：这个批次刚被处理过，或已不是被拒收的状态。")
        return 2
    try:
        audit.record_durable(home, "outbox_discard", events=count, **ids)
    except OSError as exc:
        print("已丢弃 %d 条结果（仍保留在本机数据库，不再上传，也不算已送达），但完成记录没能写进审计日志（%s）。"
              "丢弃前的请求记录（discard_requested，编号 %s）已在审计日志里。" % (count, exc, discard_id))
        return 4
    print("已丢弃 %d 条结果：仍保留在本机数据库，不再上传，也不算已送达。" % count)
    return 0


def cmd_agent_retry_results(args: argparse.Namespace) -> int:
    """Put the stopped result batches of one attempt back into service: the original events are sent again.

    By hand only. Nothing is rebuilt or re-run and no lease is renewed; Valley still decides. A batch that is
    refused again stops again after the same bounded run. Never counted as delivered before an ACK."""
    home, _, db = _open(args)
    stopped = [p for p in db.remote_outbox_diagnostics()
               if p["job_id"] == args.job and p["attempt_id"] == args.attempt and p.get("paused_at") is not None]
    if not stopped:
        print("没有任务 %s / 尝试 %s 这个已停止自动重试（连续 HTTP 409）的待上传批次。只有已停止的批次可以重新上传；"
              "其它失败会自己恢复，见 timetrace agent doctor。" % (args.job, args.attempt))
        return 2
    count = sum(p["pending_events"] for p in stopped)
    if not args.yes:
        print("将让任务 %s / 尝试 %s 的 %d 条结果重新上传：原始事件原样再发一次，不改租约、不重新执行；"
              "服务器仍拒收时会再次停止。确认请加 --yes。" % (args.job, args.attempt, count))
        return 1
    # As with discarding: the decision is on disk before anything changes.
    ids = {"retry_id": uuid.uuid4().hex[:12], "job_id": args.job, "attempt_id": args.attempt, "source": "local"}
    try:
        audit.record_durable(home, "retry_requested", events=count, **ids)
    except OSError as exc:
        print("审计日志写不进去（%s），为了不留下没有记录的处置，没有恢复任何结果；它们仍保持停止自动重试的状态。"
              "先让 %s 可写，再重新运行。" % (exc, audit.path(home)))
        return 3
    resumed = db.resume_paused_remote_events(args.job, args.attempt)
    if not resumed:
        audit.record(home, "retry_unchanged", reason="nothing was stopped any more", **ids)
        print("没有可恢复的结果：这个批次刚被处理过，或已不是停止自动重试的状态。")
        return 2
    audit.record(home, "outbox_retry", events=resumed, **ids)
    print("已让 %d 条结果重新上传：运行中的 Runner 会在下一轮把原始事件原样再发一次；收到服务器确认后才算已送达。"
          "如果 Valley 仍然拒收，会再次停止并保留。" % resumed)
    return 0


def cmd_agent_sync(args: argparse.Namespace) -> int:
    """Have the running Runner re-check logins and report now, without a restart."""
    home, _, _ = _open(args)
    if not toolpath.launch_agent_state()["running"]:
        print("后台 Runner 没在运行，无法同步 → 运行 timetrace agent doctor 查看原因")
        return 1
    request_id = sync.request(home)
    print("已请求后台 Runner 重新检查登录并上报……")
    state = sync.wait(home, request_id, args.timeout)
    if state is None:
        print("Runner 在 %d 秒内还没处理（可能正在执行任务）。请求已保留，Runner 空出后会自动上报；"
              "稍后运行 timetrace agent doctor 查看。" % args.timeout)
        return 1
    if state.get("sync_pushed"):
        print("已同步到服务器：%s（%s 个工作区，%s 个工具）" % (
            _iso_local(state.get("inventory_pushed_at")), state.get("inventory_workspaces", "?"),
            state.get("inventory_tools", "?")))
    else:
        print("Runner 已重新检查登录，但上报失败 → 查看 ~/.timetrace/daemon.log")
    for line in _health_lines({k: v for k, v in (state.get("health") or {}).items() if k.endswith("_login")}):
        print(line)
    return 0 if state.get("sync_pushed") else 1


_LOGIN_LABEL = {"ok": "正常", "expired": "已过期 → 在这台 Mac 上重新登录", "missing": "未登录"}


def _health_lines(report: Dict[str, Any]) -> List[str]:
    lines = []
    for tool in ("claude", "codex"):
        state = report.get(tool + "_login")
        if state:
            lines.append("  %s 登录: %s" % (tool, _LOGIN_LABEL.get(state, state)))
    free = report.get("disk_free_gb")
    if free is not None:
        level = "（不足 1 GB：不接新任务）" if free < 1 else ("（偏少，建议留出 5 GB）" if free < 5 else "")
        lines.append("  磁盘剩余: %.1f GB%s" % (free, level))
    for ws in report.get("workspaces") or []:
        if not ws.get("exists"):
            state = "目录不存在"
        elif not ws.get("git"):
            state = "文件夹（非 Git）"
        else:
            state = {True: "Git，干净", False: "Git，有未提交的改动"}.get(ws.get("clean"), "Git")
        lines.append("  工作区 %s: %s" % (ws.get("id"), state))
    return lines


def _reset_credit_lines(adapters: Dict[str, Any]) -> List[str]:
    reader = getattr(adapters.get(CODEX), "reset_credits_entry", None)
    if not callable(reader):
        return []
    try:
        entry = reader()
    except Exception as exc:
        return ["  Codex 重置机会: 暂时读不到（%s）" % exc.__class__.__name__]
    if not entry:
        return ["  Codex 重置机会: 没有 Codex 登录"]
    if entry.get("status") != "ok":
        return ["  Codex 重置机会: 暂时读不到"]
    lines = ["  Codex 重置机会: 可用 %d 次（只读；在官方客户端里使用）" % entry["available_count"]]
    for credit in entry.get("credits") or []:
        lines.append("    %s %s%s" % (credit.get("status"), credit.get("description") or credit.get("id"),
                                     "，%s 过期" % credit["expires_at"] if credit.get("expires_at") else ""))
    return lines


def _paused_batch_lines(db, batch) -> List[str]:
    """Doctor's account of a batch the Runner stopped sending by itself: why, what is kept, what a person can do.

    It claims no more than is known: a 409 does not say whether Valley already holds the events."""
    job, attempt = batch["job_id"], batch["attempt_id"]
    if batch.get("pause_basis") == "legacy_refused":
        # Two facts, kept apart: what the older Runner recorded (a total, and a last answer) and the one fresh request.
        why = ("升级前旧版本累计失败 %d 次（不区分失败类型），最后一次是 HTTP 409；升级后重新发送一次核对，"
               "服务器在 %s 仍回复 HTTP 409" % (batch["legacy_failures"] or 0, _iso_local(batch["last_failed_at"])))
    elif batch.get("pause_basis") == "confirmed":
        why = "服务器连续 %d 次回复 HTTP 409，最近一次在 %s" % (batch["refused"], _iso_local(batch["last_failed_at"]))
    else:
        why = "按本机记录，最近一次 HTTP 409 在 %s" % _iso_local(batch["last_failed_at"])
    first, last = db.remote_event_observed_span(job, attempt, batch["lease_epoch"])
    spans = "，事件发生时间 %s 至 %s" % (first, last) if first else ""
    return [
        "结果上报已停止自动重试: 任务 %s / 尝试 %s，%s；%s 起不再自动上传。" % (
            job, attempt, why, _iso_local(batch["paused_at"])),
        "  原始结果完整保留在本机: %d 条（序列 %d–%d），最早入队 %s%s；没有标记为已送达，也没有被丢弃。" % (
            batch["pending_events"], batch["first_seq"], batch["last_seq"], _iso_local(batch["oldest_event_at"]), spans),
        "  HTTP 409 可能是这次执行的租约已失效、该尝试已结束或序列不连续；Runner 无法据此确定服务器是否已有这些结果。",
        "  确认原因已排除后重新上传这批原始结果: timetrace agent retry-results %s %s --yes" % (job, attempt),
        "  确认不再需要这些结果: timetrace agent discard-results %s %s --yes" % (job, attempt),
    ]


def _unchecked_batch_lines(batch) -> List[str]:
    """Doctor's account of a batch an older Runner left with many failures and a last answer of 409.

    Not stopped: the Runner sends the original events once more to find out. It says what the old record shows (a
    total of failures of every kind and a last status) and no more: that is not a run of refusals."""
    lines = [
        "结果上报待核对: 任务 %s / 尝试 %s，升级前旧版本累计失败 %d 次（旧版不区分失败类型），最后一次是 HTTP 409；"
        "%d 条结果完整保留在本机，最早一条产生于 %s。" % (
            batch["job_id"], batch["attempt_id"], batch["legacy_failures"] or 0, batch["pending_events"],
            _iso_local(batch["oldest_event_at"])),
        "  这两个数字不能证明服务器现在仍会拒收。Runner 会把原始结果再发送一次来核对：收到确认就原样送达；"
        "再次回复 HTTP 409 才停止自动重试并保留，由你决定；网络错误、401、429、5xx 不算拒收，按原退避继续。",
    ]
    if batch["status"] != 409:
        lines.append("  升级后的核对请求还没有得到服务器的答复（最近一次: %s），下次重试 %s。" % (
            _outbox_failure_text(batch["status"]), _iso_local(batch["retry_at"])))
    return lines


def _outbox_failure_text(status) -> str:
    """Status 0 in the outbox's retry state means no usable response came back."""
    return "HTTP %d" % status if status else "无有效响应（网络错误、超时或响应无法解析）"


def _iso_local(epoch) -> str:
    try:
        return datetime.fromtimestamp(float(epoch)).strftime("%Y-%m-%d %H:%M:%S")
    except (TypeError, ValueError):
        return "未知时间"


_SOURCE_LABEL = {"login_shell": "登录 shell 找到", "scan": "在常见安装位置找到", "config": "来自配置"}
_VISIBILITY_REASON = {
    "binary_missing": "配置的路径不存在或不可执行",
    "not_on_path": "LaunchAgent 的 PATH 里没有它所在的目录",
    "node_not_on_path": "它是 node 脚本，但 LaunchAgent 的 PATH 里没有 node",
}


def _discover_tools(home: Path, user_home: Optional[Path] = None):
    """Resolve claude / codex (and node) the way the login shell does and record
    each absolute path found as `<tool>.bin`, unless the user set one. Returns
    (the reloaded config, {tool: toolpath.Resolution})."""
    user_home = Path(user_home or Path.home())
    resolutions: Dict[str, toolpath.Resolution] = {}
    npm_bin = None
    for name in TOOLS:
        explicit = config.explicit_tool_bin(home, name)
        res = toolpath.resolve_tool(name, user_home, configured=explicit or None)
        if not res.path and not explicit:
            # Last resort, it costs one more shell: the npm global prefix.
            npm_bin = npm_bin or toolpath.npm_global_bin(user_home) or ""
            if npm_bin:
                res = toolpath.resolve_tool(name, user_home, npm_bin=npm_bin)
        if res.path and not explicit:
            config.store_tool_bin(home, name, res.path)
        resolutions[name] = res
    return config.load(home), resolutions


def _tool_version(binary: str, node: Optional[str] = None, run=subprocess.run) -> str:
    """`<tool> --version`, first line; never starts a model run."""
    env = dict(os.environ)
    if node:
        env["PATH"] = toolpath.join_path([os.path.dirname(node)] + env.get("PATH", "").split(":"))
    try:
        proc = run([binary, "--version"], capture_output=True, text=True, timeout=15,
                   stdin=subprocess.DEVNULL, env=env)
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        return "未知（%s）" % exc.__class__.__name__
    text = ((proc.stdout or "").strip() or (proc.stderr or "").strip()).splitlines()
    if proc.returncode != 0 or not text:
        return "未知（exit %d）" % proc.returncode
    return text[0].strip()[:80]


def _tool_billing_details(name: str, adapters: Dict[str, Any]) -> Dict[str, Any]:
    try:
        return adapters[name].capability_details() if name in adapters else {}
    except Exception as exc:
        return {"unsupported_reason": "check_failed:" + exc.__class__.__name__}


def _billing_login_label(details: Dict[str, Any]) -> str:
    """Doctor's explanation, without changing the protocol's coarse health states."""
    if details.get("can_enforce_zero_spend") is True:
        return "正常"
    reason = details.get("unsupported_reason") or "unknown"
    if reason == "not_logged_in":
        return "未登录或登录已失效"
    if reason in ("auth_method_not_subscription:unknown", "api_provider_not_first_party:unknown"):
        return "无法核验"
    if reason.startswith(("auth_method_not_subscription:", "api_provider_not_first_party:",
                          "api_key_fallback_in_env:", "api_key_fallback_in_settings:")) or reason in (
                              "api_key_helper_configured", "api_key_fallback_in_auth_file"):
        return "计费方式不符"
    return "无法核验"


def _tool_recovery(name: str, binary: str, details: Dict[str, Any]) -> List[str]:
    """Advice only: never run login or change billing settings to open the gate."""
    reason = details.get("unsupported_reason") or "unknown"
    label = _billing_login_label(details)
    explanation = {
        "not_logged_in": "工具未报告有效的订阅登录",
        "api_key_helper_configured": "请手动检查 Claude settings.json 的 apiKeyHelper，避免按量计费",
        "api_key_fallback_in_auth_file": "请手动检查 Codex auth.json 中的 OPENAI_API_KEY，避免 API key 计费",
        "settings_unreadable": "无法读取 Claude settings.json；请手动检查文件权限和 JSON 格式",
        "auth_file_unreadable": "无法读取 Codex auth.json；请手动检查文件权限和 JSON 格式",
        "subscription_unknown": "工具未报告订阅套餐；请核对账号的订阅状态",
        "auth_method_not_subscription:unknown": "工具未报告认证方式；请核对登录状态输出",
        "api_provider_not_first_party:unknown": "工具未报告服务提供方；请核对登录状态输出",
        "auth_status_unparseable": "无法识别工具的登录状态输出；请核对 CLI 版本和状态命令输出",
    }.get(reason, "无法确认订阅登录；请先查看状态命令的具体结果")
    if label == "计费方式不符" and reason.startswith("auth_method_not_subscription:"):
        explanation = "当前认证方式不是订阅登录"
    elif label == "计费方式不符" and reason.startswith("api_provider_not_first_party:"):
        explanation = "当前使用第三方计费通道；请手动检查 Claude 的 provider 设置，使用 Claude.ai 订阅直连"
    elif reason.startswith("api_key_fallback_in_env:"):
        explanation = "存在 API key 或按量端点路径；请手动检查启动 Runner 的环境变量 %s" % reason.split(":", 1)[1]
    elif reason.startswith("api_key_fallback_in_settings:"):
        explanation = "存在 API key 或按量端点路径；请手动检查 Claude settings.json 的 env.%s" % reason.split(":", 1)[1]
    elif reason.startswith("auth_status_unavailable:"):
        explanation = "登录状态命令执行失败，不能据此断定未登录或过期；请先查看具体错误"
    lines = ["  登录诊断: %s（%s）" % (label, explanation)]
    executable = shlex.quote(binary)
    login = executable + (" auth login" if name == "claude" else " login")
    status = executable + (" auth status" if name == "claude" else " login status")
    if reason == "not_logged_in" or (label == "计费方式不符" and reason.startswith("auth_method_not_subscription:")):
        account = "Claude.ai" if name == "claude" else "ChatGPT"
        lines.append("  修复: 在这台 Mac 上运行 %s，使用 %s 订阅账号登录" % (login, account))
    elif reason == "auth_status_unavailable:exit_1":
        lines.append("  若状态命令明确提示未登录或登录过期，再在这台 Mac 上运行 %s，使用订阅账号登录" % login)
    lines.append("  复核: 运行 %s，然后 timetrace agent doctor；以零付费核验通过为准" % status)
    lines.append("  同步: 核验通过后运行 timetrace agent sync，刷新后台 Runner 并上报工具清单；其他派活条件仍需满足")
    return lines


def _tool_check(name: str, cfg: Dict[str, Any], adapters: Dict[str, Any], resolution=None,
                runner_path: Optional[str] = None, show_version: bool = False,
                details: Optional[Dict[str, Any]] = None):
    """Location, Runner visibility, version and zero-spend verdict of one tool:
    (lines, verified). `runner_path` is the LaunchAgent PATH (None: not
    installed, visibility not checked)."""
    binary = str(cfg.get(name, {}).get("bin", name))
    found = resolution.path if resolution is not None else shutil.which(binary)
    if found:
        label = _SOURCE_LABEL.get(resolution.source) if resolution is not None else ""
        lines = ["%s: %s%s" % (name, found, "（%s）" % label if label else "")]
    else:
        lines = ["%s: 未找到" % name]
        if resolution is not None and resolution.searched:
            lines.append("  已查找: " + "、".join(resolution.searched))
        lines.append("  修复: 运行 timetrace config set %s.bin /path/to/%s 然后 timetrace agent install" % (name, name))
    if found and resolution is not None:
        if resolution.needs_node and not resolution.node:
            lines.append("  注意: %s 是 node 脚本，但没有找到 node" % name)
        if runner_path is not None:
            ok, reason = toolpath.runner_visibility(found, resolution.needs_node, runner_path)
            if ok:
                lines.append("  后台 Runner: 能找到")
            else:
                lines.append("  后台 Runner: 找不到 —— %s" % _VISIBILITY_REASON.get(reason, reason))
                lines.append("  修复: 运行 timetrace agent install（LaunchAgent 的 PATH 会加入 %s）"
                             % "、".join(dict.fromkeys(resolution.dirs)))
    if found and show_version:
        lines.append("  版本: %s" % _tool_version(found, resolution.node if resolution is not None else None))
    if details is None:
        details = _tool_billing_details(name, adapters)
    verified = details.get("can_enforce_zero_spend") is True
    if verified:
        lines.append("  零付费核验: 通过（%s，%s）" % (details.get("auth_method"), _iso_local(details.get("verified_at"))))
    else:
        lines.append("  零付费核验: 未通过（%s）→ 该工具不会被派发任务" % (details.get("unsupported_reason") or "unknown"))
        if found:
            lines.extend(_tool_recovery(name, found, details))
    return lines, verified


# Why doctor says an ACP agent is never dispatched. Advice only: nothing here logs in or edits settings.
_ACP_FIX = {
    "gemini": "TimeTrace 从不给 Gemini 派发任务：无法核验零付费和凭据隔离（会自动执行的工作区/用户配置、凭据类型、"
              "MCP OAuth 令牌缓存、PATH/node 解析、版本）。ACP 运行本身可用，派发要等在真实安装上完成审计",
    "cursor": "TimeTrace 从不给 Cursor 派发任务：Cursor 套餐可能按用量计费，CLI 没有可核验的信号。ACP 运行本身可用",
}


def _acp_tool_lines(name: str, adapter: Any, details: Dict[str, Any]) -> List[str]:
    """An ACP agent (configured in config.json): where its binary is, the launch command and the zero-spend verdict."""
    try:
        found, command = adapter.resolved_binary(), " ".join(shlex.quote(part) for part in adapter.command())
    except Exception as exc:
        return ["%s: 检查失败（%s）" % (name, exc.__class__.__name__)]
    lines = ["%s: %s（ACP：%s）" % (name, found or "未找到", command)]
    if not found:
        lines.append("  修复: 在 ~/.timetrace/config.json 的 %s.bin 写入它的绝对路径，然后 timetrace agent install" % name)
    if details.get("can_enforce_zero_spend") is True:
        lines.append("  零付费核验: 通过（%s，%s）" % (details.get("auth_method"), _iso_local(details.get("verified_at"))))
    else:
        lines.append("  零付费核验: 未通过（%s，%s）→ 该工具不会被派发任务" % (
            _billing_login_label(details), details.get("unsupported_reason") or "unknown"))
        if name in _ACP_FIX:
            lines.append("  说明: " + _ACP_FIX[name])
    return lines


def _local_sessions_line(home: Path) -> str:
    """The local AI session import as the running Runner last saw it (runner_state.json)."""
    st = runner_state.load(home)
    if st.get("local_sessions") != "on":
        return "本机 AI 会话记入: 未开启（默认关闭；在 TimeTrace 网页「设备」页开启，只上传会话元数据）"
    if st.get("local_sessions_failed"):
        last = "上次上传失败（%s），下轮重试" % st["local_sessions_failed"]
    elif st.get("local_sessions_uploaded_at"):
        last = "上次上传 %s，%s 段" % (_iso_local(st["local_sessions_uploaded_at"]), st.get("local_sessions_uploaded", "?"))
    else:
        last = ""
    deferred = st.get("local_sessions_deferred")
    if deferred:
        last = (last + "；" if last else "") + "本轮有 %s 个会话文件等待任务结束后再检查" % deferred
    last = last or "还没有需要上传的会话"
    return "本机 AI 会话记入: 已开启（只含登记工作区内的会话）；%s" % last


def _runner_lines(home: Path, user_home: Path, launchctl=None) -> List[str]:
    """LaunchAgent installed / running, and when the Runner last reached Valley."""
    lines = []
    if toolpath.installed_launch_path(user_home) is None:
        lines.append("后台 Runner: 未安装 → 运行 timetrace agent install")
    else:
        state = toolpath.launch_agent_state(run=launchctl) if launchctl else toolpath.launch_agent_state()
        if state["running"]:
            lines.append("后台 Runner: 已安装，运行中（pid %s）" % state["pid"])
        elif state["loaded"]:
            lines.append("后台 Runner: 已安装，已加载但未在运行 → 查看 ~/.timetrace/daemon.err")
        else:
            lines.append("后台 Runner: 已安装，未加载 → 运行 timetrace agent install")
    st = runner_state.load(home)
    if st.get("inventory_pushed_at"):
        lines.append("上次上报工具清单: %s（%s 个工作区，%s 个工具）" % (
            _iso_local(st["inventory_pushed_at"]), st.get("inventory_workspaces", "?"), st.get("inventory_tools", "?")))
    else:
        lines.append("上次上报工具清单: 从未上报")
    if st.get("quota_reported_at"):
        lines.append("上次上报额度: %s" % _iso_local(st["quota_reported_at"]))
    return lines


def _show_task_sessions(db: Database, task_id: int, as_json: bool) -> int:
    with db.transaction():
        task = db.get_task(task_id)
        if task is None:
            print("本地队列中没有任务 #%d" % task_id, file=sys.stderr)
            return 1
        runs = db.runs_for_task(task_id)
    history = []
    for run in runs:
        session_id = run["session_id"]
        history.append({
            "run_id": run["id"], "tool": run["tool"], "started_at": run["started_at"],
            "ended_at": run["ended_at"], "exit_code": run["exit_code"],
            "session_fingerprint": hashlib.sha256(session_id.encode()).hexdigest()[:16] if session_id else None,
        })
    if as_json:
        print(json.dumps({"task_id": task_id, "state": task["state"], "runs": history}, indent=2))
    else:
        print("本地任务 #%d（%s）" % (task_id, task["state"]))
        if not history:
            print("还没有运行记录。")
        for run in history:
            print("运行 #%d  ·  %s  ·  %s  ·  会话指纹 %s" % (
                run["run_id"], _iso_local(run["started_at"]), run["tool"], run["session_fingerprint"] or "未记录"))
    return 0


def cmd_agent_sessions(args: argparse.Namespace) -> int:
    _, _, db = _open(args)
    try:
        if args.task is not None:
            return _show_task_sessions(db, args.task, args.json)
        checkpoints = db.list_checkpoints()
    finally:
        db.close()
    sessions = []
    for cp in checkpoints:
        is_work = cp.plan_id.startswith(WORK_SESSION_PREFIX)
        sessions.append({
            "kind": "work_session" if is_work else "plan",
            "id": cp.plan_id[len(WORK_SESSION_PREFIX):] if is_work else cp.plan_id,
            "job_id": cp.job_id, "provider": cp.provider, "tool_profile_id": cp.tool_profile_id,
            "reason": cp.reason,
        })
    if args.json:
        print(json.dumps(sessions, ensure_ascii=False, indent=2))
    elif not sessions:
        print("这台电脑还没有保存工作会话或计划检查点。")
    else:
        reasons = {"work_session": "已保存会话", "waiting_quota": "等待额度恢复",
                   "interrupted_by_user": "用户已中断"}
        print("本机已保存的会话和计划检查点（最近更新在前）")
        for item in sessions:
            print("%s %s  ·  任务 %s  ·  %s / %s  ·  %s" % (
                "会话" if item["kind"] == "work_session" else "计划", item["id"], item["job_id"],
                item["provider"] or "工具未记录", item["tool_profile_id"] or "配置未记录",
                reasons.get(item["reason"], item["reason"])))
    return 0


# Doctor waits this long for Valley's answer to its one refresh.
DOCTOR_CLOUD_TIMEOUT_SECONDS = 10


def _pairing_status(cfg: Dict[str, Any]):
    """The doctor's 配对 line and whether the computer counts as paired. Credentials in the Keychain are not enough:
    Valley is asked once (one refresh, under the session lock a running Runner shares, so it picks up the rotated
    credential). Only a refresh Valley itself refused (401) is an expired login; no answer, a 5xx or any other error
    leaves the binding standing and says the check did not happen."""
    store = CredentialStore()
    credentials = store.load()
    if credentials is None:
        return "未完成 → 运行 timetrace cloud login", False
    if not isinstance(credentials, dict) or not credentials.get("refresh_token"):
        return "本机绑定记录不完整 → 运行 timetrace cloud login 重新绑定", False
    try:
        cloud = _cloud(cfg)
        cloud.timeout = DOCTOR_CLOUD_TIMEOUT_SECONDS
        SessionManager(store, cloud).token()
    except LoginExpired:
        return "登录已过期或已在手机上解绑 → 运行 timetrace cloud login 重新绑定（本机凭据已保留，沿用原电脑记录）", False
    except CloudError as exc:
        return "已完成；这次没能向服务器确认登录（HTTP %d），不代表登录已过期" % exc.status, True
    except Exception as exc:
        return "已完成；这次没能连上服务器确认登录（%s），不代表登录已过期" % exc.__class__.__name__, True
    return "已完成，服务器已确认登录有效", True


def cmd_agent_doctor(args: argparse.Namespace) -> int:
    home, cfg, db = _open(args)
    user_home = Path.home()
    cfg, resolutions = _discover_tools(home, user_home)
    print("Valley: %s" % cfg["cloud_base_url"])
    pairing, paired = _pairing_status(cfg)
    print("配对: %s" % pairing)
    for line in _runner_lines(home, user_home):
        print(line)
    print(_local_sessions_line(home))
    workspaces = db.list_workspaces()
    if workspaces:
        print("工作区: %d" % len(workspaces))
    else:
        print("工作区: 0 —— 没有登记仓库，手机无法派发远程任务；运行 timetrace workspace add <path> 登记"
              "（工具清单和额度仍会照常上报）")
    adapters = _adapters(cfg)
    runner_path = toolpath.installed_launch_path(user_home)
    tool_details = {name: _tool_billing_details(name, adapters) for name in TOOLS}
    for name in TOOLS:
        lines, _ = _tool_check(name, cfg, adapters, resolutions.get(name), runner_path,
                              show_version=True, details=tool_details[name])
        for line in lines:
            print(line)
        if name in adapters:
            _print_tool_quota(adapters[name])
    for name in ACP_TOOLS:
        if name in adapters:
            for line in _acp_tool_lines(name, adapters[name], _tool_billing_details(name, adapters)):
                print(line)
    for line in _statusline_lines(home, db, cfg):
        print(line)
    print("电脑端版本: %s（协议 %d）" % (__version__, PROTOCOL_VERSION))
    local = pause.state(home)
    print("接活: %s" % ("已在电脑上暂停 → 运行 timetrace agent resume 恢复" if local["paused"] else "本机未暂停"))
    print("防休眠: %s" % ("开启（有任务运行时 caffeinate -i）" if cfg.get("prevent_sleep", True) else "关闭"))
    print("自检:")
    try:
        report = health.check(adapters, workspaces, home)
    except Exception as exc:
        report = {}
        print("  自检失败（%s）" % exc.__class__.__name__)
    # The wire health schema cannot express an unknown check or a billing
    # mismatch. Use the same verdict as above so doctor does not call them
    # "not logged in" or "normal", or mistake an unknown plan for expiry.
    report = dict(report)
    for name, details in tool_details.items():
        report[name + "_login"] = _billing_login_label(details)
    for line in _health_lines(report):
        print(line)
    for line in _reset_credit_lines(adapters):
        print(line)
    diagnostics = lock_diagnostics(home)
    for pending in db.remote_outbox_diagnostics():
        if pending.get("paused_at") is not None:
            for line in _paused_batch_lines(db, pending):
                print(line)
            continue
        if pending.get("pause_basis") == "legacy_check":
            for line in _unchecked_batch_lines(pending):
                print(line)
            continue
        if pending["status"] == 409:
            print("结果上报被服务器拒收: 任务 %s / 尝试 %s，HTTP 409，%d 条结果保留在本机，最早一条产生于 %s，已重试 %d 次；不会自动丢弃。" % (
                pending["job_id"], pending["attempt_id"], pending["pending_events"],
                _iso_local(pending["oldest_event_at"]), pending["failures"]))
            print("  确认不再需要这些结果后运行: timetrace agent discard-results %s %s --yes" % (
                pending["job_id"], pending["attempt_id"]))
            continue
        print("结果上报待恢复: 任务 %s / 尝试 %s，%s，%d 条结果完整保留；下次重试 %s" % (
            pending["job_id"], pending["attempt_id"], _outbox_failure_text(pending["status"]),
            pending["pending_events"], _iso_local(pending["retry_at"])))
    if db.abandoned_remote_event_count():
        print("已手动丢弃的结果: %d 条（保留在本机数据库，不再上传，也不算已送达）" % db.abandoned_remote_event_count())
    for message in diagnostics:
        print("Execution lock: %s" % message)
    return 0 if paired and workspaces and not diagnostics else 1


def _print_tool_quota(adapter) -> None:
    """Plan tier and a live quota read, exactly what the phone will show."""
    tier = adapter.plan_tier() if hasattr(adapter, "plan_tier") else None
    print("  套餐: %s" % (tier or "未知"))
    caps = adapter.capabilities() if hasattr(adapter, "capabilities") else {}
    if not caps.get("can_read_quota"):
        print("  额度: 该工具没有主动读取通道")
        return
    try:
        samples = adapter.read_limits() or []
    except Exception as exc:
        print("  额度: 读取失败（%s）" % exc.__class__.__name__)
        return
    if not samples:
        print("  额度: 没有读到窗口")
    for s in samples:
        slot = s.bucket_key.rsplit(":", 1)[-1]
        label = {"short": "短时", "five_hour": "短时", "weekly": "本周", "seven_day": "本周", "monthly": "本月"}.get(
            quota.semantic_scope(slot, s.window_mins), slot)
        reset = ("，%s 重置" % _iso_local(s.reset_at)) if s.reset_at else ""
        print("  额度: %s 剩余 %d%%%s" % (label, round(100 - s.used_pct), reset))


_LAUNCHER = Path(__file__).resolve().parents[1] / "bin" / "timetrace"


def timetrace_command() -> List[str]:
    """How to start timetrace again from launchd or a hook: a stable launcher a
    package manager announces in TIMETRACE_LAUNCHER (Homebrew's opt/ path, which
    survives upgrades), else the checkout's launcher when running from a clone,
    else this interpreter's module (pip/pipx installs)."""
    announced = os.environ.get("TIMETRACE_LAUNCHER", "")
    if announced and os.path.isfile(announced) and os.access(announced, os.X_OK):
        return [announced]
    if _LAUNCHER.is_file() and os.access(str(_LAUNCHER), os.X_OK):
        return [str(_LAUNCHER)]
    return [sys.executable, "-m", "timetrace"]


def install_launch_agent(user_home: Optional[Path] = None, run=subprocess.run, path: Optional[str] = None) -> Path:
    """Write ~/Library/LaunchAgents/com.atlaspaces.timetrace.agent.plist and (re)load it.
    Generated with plistlib, so any path is escaped correctly. `path` is the
    Runner's PATH (toolpath.launch_path); defaults to the fixed system dirs."""
    user_home = Path(user_home or Path.home())
    destination = user_home / "Library" / "LaunchAgents" / "com.atlaspaces.timetrace.agent.plist"
    data_dir = user_home / ".timetrace"
    doc = {
        "Label": "com.atlaspaces.timetrace.agent",
        "ProgramArguments": timetrace_command() + ["agent", "run"],
        "EnvironmentVariables": {
            # claude's native installer uses ~/.local/bin; Homebrew one of the others;
            # plus the directories of the tools (and node) found in the login shell.
            "PATH": path or toolpath.join_path(toolpath.default_path_dirs(user_home)),
            "TIMETRACE_HOME": str(data_dir),
        },
        "RunAtLoad": True,
        "KeepAlive": True,
        "StandardOutPath": str(data_dir / "daemon.log"),
        "StandardErrorPath": str(data_dir / "daemon.err"),
    }
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_bytes(plistlib.dumps(doc))
    run(["launchctl", "unload", str(destination)], check=False, capture_output=True)
    run(["launchctl", "load", str(destination)], check=True)
    return destination


def _install_runner(home: Path, out=print, resolutions=None) -> Path:
    """`agent install` / setup step 4: find the tools, then write the
    LaunchAgent with their directories (and node's) on its PATH."""
    user_home = Path.home()
    if resolutions is None:
        _, resolutions = _discover_tools(home, user_home)
    for name, res in resolutions.items():
        if res.path:
            out("  %s: %s" % (name, res.path))
        else:
            out("  %s: 未找到（运行 timetrace config set %s.bin /path/to/%s 然后 timetrace agent install）"
                % (name, name, name))
    return install_launch_agent(path=toolpath.launch_path(user_home, resolutions.values()))


def cmd_agent_install(args: argparse.Namespace) -> int:
    home, _, _ = _open(args)
    _, resolutions = _discover_tools(home, Path.home())
    destination = _install_runner(home, resolutions=resolutions)
    print("Runner 已安装并启动：%s" % destination)
    claude = resolutions.get("claude")
    if claude is not None and claude.path and not getattr(args, "no_statusline", False):
        _install_statusline()  # a failure is reported but does not fail the install
    return 0


def run_setup(args: argparse.Namespace, input_fn=input, print_fn=print) -> int:
    """`timetrace setup`: tools → repositories → pairing → LaunchAgent.

    Every step reuses the command it stands for (doctor's tool check,
    `workspace add`, `cloud login`, `agent install`). Flags answer the
    questions for scripted installs; end of input means "skip"."""
    out = print_fn

    def ask(question: str) -> Optional[str]:
        try:
            return input_fn(question).strip()
        except EOFError:
            return None

    def confirm(question: str, flag_off: bool) -> bool:
        if flag_off:
            return False
        if args.yes:
            return True
        answer = ask(question + " [Y/n] ")
        return answer is not None and answer.lower() in ("", "y", "yes", "是", "好")

    home, cfg, db = _open(args)
    result = 0
    out("刻迹 Runner 设置（%s）" % home)
    out()
    out("1/4 检查本机 AI 工具")
    user_home = Path.home()
    cfg, resolutions = _discover_tools(home, user_home)
    adapters = _adapters(cfg)
    verified = []
    installed_path = toolpath.installed_launch_path(user_home)
    # What the Runner sees today: the installed LaunchAgent's PATH, else the
    # fixed default an install without discovery would get.
    runner_path = installed_path if installed_path is not None else toolpath.join_path(
        toolpath.default_path_dirs(user_home))
    hidden = []
    for name in TOOLS:
        lines, ok = _tool_check(name, cfg, adapters, resolutions.get(name))
        for line in lines:
            out(line)
        if ok:
            verified.append(name)
        res = resolutions.get(name)
        if res is not None and res.path:
            visible, reason = toolpath.runner_visibility(res.path, res.needs_node, runner_path)
            if not visible:
                hidden.append(name)
                out("  注意：%s 在终端里能找到（%s），但后台 Runner 的 PATH 里没有（%s）。"
                    % (name, res.path, _VISIBILITY_REASON.get(reason, reason)))
                out("        %s第 4 步安装后台 Runner 时会把 %s 加入它的 PATH。"
                    % ("已记下 %s.bin；" % name if res.source != "config" else "",
                       "、".join(dict.fromkeys(res.dirs))))
    if not verified:
        out("  注意：没有工具通过零付费核验，Runner 不会派发任务。请先用订阅账号登录 claude / codex（不要用 API key）。")
    out()

    out("2/4 选择允许远程任务使用的 Git 仓库")
    for row in db.list_workspaces():
        out("  已登记：%s  %s" % (row["name"], row["path"]))
    pending = list(args.repo or [])
    interactive = not pending and not args.yes
    while True:
        if pending:
            path = pending.pop(0)
        elif interactive:
            path = ask("  仓库路径（回车结束）：")
        else:
            break
        if not path:
            break
        try:
            added = add_workspace(db, path, kind="git")
            out("  已添加：%s" % added["path"])
        except ValueError:
            out("  不是 git 仓库：%s" % path)
            if not interactive:
                result = 2
    out()

    out("3/4 与手机绑定")
    try:
        existing = CredentialStore().load()
    except Exception:
        existing = None
    if existing:
        out("  已绑定：%s" % ((existing.get("runner") or {}).get("name") or "Mac"))
        # Re-pairing asks with a "no" default and is never implied by --yes.
        do_pair = False
        if not args.no_pair and not args.yes:
            answer = ask("  重新绑定这台电脑？ [y/N] ")
            do_pair = bool(answer) and answer.lower() in ("y", "yes", "是")
    else:
        do_pair = confirm("  现在用手机扫码绑定？", args.no_pair)
    if do_pair:
        try:
            code = pair_computer(cfg, db, home, out=out, input_fn=ask)
        except Exception as exc:
            out("  绑定失败：%s" % exc.__class__.__name__)
            code = 1
        if code != 0:
            out("  没有完成绑定；之后可以运行 `timetrace cloud login` 再试。")
            result = result or 1
    out()

    out("4/4 后台 Runner（macOS LaunchAgent，开机自动运行）")
    if confirm("  安装并启动后台 Runner？", args.no_agent):
        try:
            destination = _install_runner(home, out, resolutions)
            out("  已安装：%s" % destination)
        except Exception as exc:
            out("  安装失败：%s；可稍后运行 `timetrace agent install`" % exc.__class__.__name__)
            result = result or 1
    else:
        out("  跳过；需要时运行 `timetrace agent install`，或前台运行 `timetrace agent run`。")
        if hidden and installed_path is not None:
            out("  注意：已安装的后台 Runner 仍找不到 %s，运行 `timetrace agent install` 修复。" % "、".join(hidden))
    claude = resolutions.get("claude")
    if claude is not None and claude.path and not args.no_statusline:
        if not config.claude_quota_probe_enabled(cfg["claude"]):
            out("  已关闭 Claude 余量嗅探，跳过安装状态栏钩子")
        elif statusline_hook.installed(user_home, home):
            out("  Claude 状态栏钩子：已安装")
        else:
            if args.yes:
                wanted = True
            else:
                answer = ask("  让刻迹读取 Claude 额度（安装状态栏钩子）？[Y/n] ")
                wanted = answer is not None and answer.lower() in ("", "y", "yes", "是", "好")
            if wanted:
                _install_statusline(out=lambda m: out("  " + m), err=lambda m: out("  " + m))
            else:
                out("  跳过状态栏钩子；需要时运行 `timetrace statusline --install`。")
    out()
    out("完成。随时运行 `timetrace agent doctor` 检查状态。" if result == 0 else "部分步骤未完成，见上方提示。")
    return result


def cmd_setup(args: argparse.Namespace) -> int:
    return run_setup(args)


def cmd_config(args: argparse.Namespace) -> int:
    home = config.home()
    try:
        if args.config_cmd == "list":
            cfg = config.load(home)
            for key in sorted(config.scalar_keys()):
                print("%s = %s" % (key, config.format_value(cfg.get(key))))
            for tool, value in _max_parallel_per_tool(cfg).items():
                print("%s.%s = %d" % (config.PER_TOOL_KEY, tool, value))
            for key in config.TOOL_CONFIG_KEYS:
                section, field = key.split(".", 1)
                print("%s = %s" % (key, config.format_value((cfg.get(section) or {}).get(field))))
            return 0
        if args.config_cmd == "get":
            if args.key.startswith(config.PER_TOOL_KEY + "."):
                limits = _max_parallel_per_tool(config.load(home))
                tool = args.key.split(".", 1)[1]
                if tool not in limits:
                    config.parse_value(args.key, "1")  # raises naming the tools
                print(limits[tool])
                return 0
            if args.key in config.TOOL_CONFIG_KEYS:
                section, field = args.key.split(".", 1)
                print(config.format_value((config.load(home).get(section) or {}).get(field)))
                return 0
            if args.key not in config.scalar_keys():
                config.parse_value(args.key, "")  # raises with the list of keys
            print(config.format_value(config.load(home).get(args.key)))
            return 0
        value = config.set_value(home, args.key, args.value)
    except ValueError as exc:
        print("error: %s" % exc, file=sys.stderr)
        return 2
    print("%s = %s  (%s)" % (args.key, config.format_value(value), home / "config.json"))
    if args.key in ("cloud_base_url", "upload_output_tail", "interval_sec", "max_parallel") \
            or args.key.startswith(config.PER_TOOL_KEY + ".") \
            or args.key in config.TOOL_MODEL_KEYS + (config.CLAUDE_QUOTA_PROBE_KEY,):
        print("restart the Runner to apply: launchctl kickstart -k gui/%d/com.atlaspaces.timetrace.agent" % os.getuid())
    if args.key in config.TOOL_BIN_KEYS:
        print("然后运行 timetrace agent install，让后台 Runner 使用它（并把它的目录加入 PATH）")
    return 0


# ---- commands -----------------------------------------------------------------
def cmd_status(args: argparse.Namespace) -> int:
    home, cfg, db = _open(args)
    now = int(time.time())
    adapters = _adapters(cfg)
    try:
        live = adapters[CODEX].read_limits()
        if live:
            limits.record_samples(db, live, now)
    except Exception as exc:
        db.add_event(EV_SAMPLE_FAILURE, tool=CODEX, payload={"error": str(exc)}, at=now)
        print("warning: live Codex quota read failed: %s" % exc, file=sys.stderr)
    rows = limits.snapshot(db)
    binding = limits.binding(rows)
    if args.json:
        print(json.dumps({"now": now, "buckets": rows, "binding": binding}, ensure_ascii=False,
                         indent=2))
    else:
        print(render.status_table(rows, binding, now))
    return 0


def cmd_add(args: argparse.Namespace) -> int:
    home, cfg, db = _open(args)
    repo = os.path.abspath(os.path.expanduser(args.repo))
    if not os.path.isdir(repo) or not worktree.is_git_repo(repo):
        print("error: --repo must be an existing git repository: %s" % repo, file=sys.stderr)
        return 2
    allowed = [os.path.abspath(os.path.expanduser(p)) for p in cfg.get("allowed_repos") or []]
    if allowed and not any(repo == a or repo.startswith(a.rstrip("/") + "/") for a in allowed):
        print("error: %s is outside allowed_repos (%s)" % (repo, ", ".join(allowed)), file=sys.stderr)
        return 2
    if args.after is not None and db.get_task(args.after) is None:
        print("error: --after %d: no such task" % args.after, file=sys.stderr)
        return 2
    prompt = args.prompt if args.prompt != "-" else sys.stdin.read()
    if not prompt.strip():
        print("error: empty prompt", file=sys.stderr)
        return 2
    tid = db.add_task(prompt.strip(), repo, tool=args.tool, any_tool=args.any_tool,
                      depends_on=args.after, on_success=args.on_success, priority=args.priority)
    if args.after is None:
        print("task %d added (runnable)" % tid)
    else:
        waits = prerequisites.check(db, db.get_task(tid))
        print("task %d added (pending) — %s" % (tid, prerequisites.describe(waits)))
    return 0


def cmd_ls(args: argparse.Namespace) -> int:
    home, cfg, db = _open(args)
    tasks = db.list_tasks(include_done=args.all)
    # What each pending task waits for is read from the parent chain as it is now, not stored: it changes as the
    # work before it moves, and a stored sentence would be stale the moment a parent is retried.
    waiting = {t["id"]: prerequisites.check(db, t) for t in tasks if t["state"] == "pending"}
    if args.json:
        print(json.dumps([dict(t, prerequisite=waiting[t["id"]].as_dict() if t["id"] in waiting else None)
                          for t in tasks], ensure_ascii=False, indent=2))
    else:
        print(render.tasks_table(tasks, int(time.time()), {i: prerequisites.describe(p) for i, p in waiting.items()}))
    return 0


def cmd_run(args: argparse.Namespace) -> int:
    home, cfg, db = _open(args)
    guard = _SchedulerGuard(home)
    err = guard.acquire()
    if err:
        print(err, file=sys.stderr)
        return 1
    adapters = _adapters(cfg)
    interval = args.interval or int(cfg.get("interval_sec", 30))
    # Beside an online agent the queue takes only tool slot 0 and overall slot 0: indices every agent
    # configuration has, so it never has to guess the agent's limits (remote configuration can lower them at
    # any time), and overall slot 0 is the slot an older `timetrace run` fences on.
    limits = SlotLimits(overall=1, per_tool={})
    # SIGINT / SIGTERM from here on are a request to stop, not a death: see _install_stop_signals.
    stop = process.StopRequest()
    previous_handlers = _install_stop_signals(stop)
    try:
        _log("timetrace %s daemon, home=%s, interval=%ss%s%s" % (
            __version__, home, interval, ", once" if args.once else "",
            ", beside an online agent (shared coding slots)" if guard.mode == "beside-agent" else ""))
        _recover_running(db)
        while not stop.is_set():
            try:
                out = scheduler.run_once(db, adapters, cfg, home, log=_log,
                                         slots=limits if guard.mode == "beside-agent" else None, stop=stop)
            except process.ToolExitUnconfirmed as exc:
                # A stop was requested and a tool's exit could not be confirmed: it may still be running. Starting
                # anything else is out of the question; the slot stays fenced for a person to check.
                _log("stop requested (%s) but the tool's exit is NOT confirmed (待核对): %s" % (stop.reason, exc))
                print("error: a tool may still be running; its slot lock stays fenced (manual recovery: verify "
                      "nothing is writing in the task's worktree, then clear the marker under %s)"
                      % (home / "locks"), file=sys.stderr)
                return 1
            except Exception as exc:  # keep the daemon alive; the event log has the details
                out = "loop error: %s" % exc
                db.add_event("loop_error", payload={"error": str(exc)})
            if out != "idle":
                _log(out)
            if args.once or stop.is_set():
                break
            stop.wait(interval if out in ("idle", "circuit open") or out.startswith("loop error") else 1)
        if stop.is_set():
            _log("stopped (%s)" % stop.reason)
        return 0
    finally:
        restore_handlers(previous_handlers)
        guard.release()


def _install_stop_signals(stop: "process.StopRequest") -> Dict[int, Any]:
    """SIGINT (Ctrl-C) and SIGTERM (launchd, `kill`) ask `timetrace run` to stop instead of killing it where it
    stands: the scheduler stops claiming, the running tool's process group is stopped within a bound, the run and
    the task are written up, the locks are released, and only then does it exit. The handler only records the
    request (see `process.StopRequest`); the loop and the process runner act on it. Repeated signals change
    nothing: a second Ctrl-C must not cut the cleanup short and leave the task `running` again. Returns the
    previous handlers; off the main thread signals cannot be taken and nothing is installed."""
    previous: Dict[int, Any] = {}

    def request_stop(signum, frame) -> None:
        stop.request(signal.Signals(signum).name)
    for signum in (signal.SIGINT, signal.SIGTERM):
        try:
            previous[signum] = signal.signal(signum, request_stop)
        except ValueError:
            break
    return previous


def _recover_running(db: Database) -> None:
    """A task still `running` when a scheduler starts was left by one that ended WITHOUT a record: a hard kill
    (SIGKILL), a crash, a power cut. (A stop by SIGINT / SIGTERM is recorded by the scheduler itself and leaves
    nothing running.) Whether that task's tool is still alive is unknown here, so nothing is claimed about it and
    nothing is run again on a guess:

      * the original record is closed as `待核对`: its unfinished run gets an end but NO exit code (nobody knows how
        the tool ended) and is marked interrupted, so the circuit breaker does not count it;
      * the task becomes `failed`, its session, worktree and branch kept, and waits for an explicit
        `timetrace retry`. The absence of a slot crash marker is not an authorization: the marker is only what
        happens to be left behind by some crashes, not by a home that was copied, a marker a person cleared or a
        database from before. Independent tasks go on and what waits `--after` it keeps waiting;
      * the slot's crash marker, if the dead scheduler left one, is not touched: after the retry it still refuses
        a second tool until a person has verified nothing is writing and cleared it.

    Each row is settled in one transaction and only while it is still `running` there, so a row that finished or
    was changed since the list was read is left as it is."""
    for t in db.tasks_in_state(RUNNING):
        with db.transaction():
            current = db.get_task(t["id"])
            if current is None or current["state"] != RUNNING:
                continue
            session = current.get("session_id")
            note = ("scheduler ended without a record (killed or crashed): whether its tool still runs is unverified "
                    "(待核对); not run again automatically. Verify nothing is writing in %s, then `timetrace retry %d` "
                    "resumes %s; a slot crash marker, if one was left, still refuses until it is cleared"
                    % (current.get("worktree") or "its worktree", t["id"],
                       "session " + session if session else "it from the start"))
            runs = db.end_unfinished_runs(t["id"], note[:500])
            db.move_task(t["id"], RUNNING, state=FAILED, last_error=note)
            db.add_event(EV_TASK_INTERRUPTED, tool=current.get("tool"), payload={
                "task_id": t["id"], "signal": None, "exit_confirmed": False, "session_id": session,
                "reason": "scheduler ended without a record", "unfinished_runs_closed": runs})
        _log("task %d was running when the scheduler ended without a record: whether its tool still runs is unverified "
             "(待核对), so it is NOT resumed automatically; `timetrace retry %d` resumes it (a crash marker on the slot, "
             "if there is one, still refuses until it is cleared)" % (t["id"], t["id"]))


def cmd_logs(args: argparse.Namespace) -> int:
    home, cfg, db = _open(args)
    run = db.latest_run(args.task_id)
    if not run or not run.get("log_path"):
        print("no runs for task %d" % args.task_id, file=sys.stderr)
        return 1
    path = run["log_path"]
    if not os.path.exists(path):
        print("log file missing: %s" % path, file=sys.stderr)
        return 1
    with open(path, "r", encoding="utf-8", errors="replace") as fh:
        sys.stdout.write(fh.read())
        sys.stdout.flush()
        if not args.follow:
            return 0
        try:
            while True:
                chunk = fh.read()
                if chunk:
                    sys.stdout.write(chunk)
                    sys.stdout.flush()
                else:
                    time.sleep(1)
        except KeyboardInterrupt:
            return 0


def cmd_retry(args: argparse.Namespace) -> int:
    home, cfg, db = _open(args)
    t = db.get_task(args.task_id)
    if not t:
        print("no such task", file=sys.stderr)
        return 1
    waiting_already = t["state"] == PENDING and t.get("depends_on") is not None
    if t["state"] not in (FAILED, BLOCKED) and not waiting_already:
        print("task %d is %s; only failed/blocked tasks can be retried" % (t["id"], t["state"]),
              file=sys.stderr)
        return 1
    fields = {"state": RUNNABLE, "blocked_until": None}
    if args.fresh:
        fields["session_id"] = None
    pre = prerequisites.check(db, t)
    if pre.status in (prerequisites.MISSING, prerequisites.UNAVAILABLE):
        print("task %d cannot be retried: %s" % (t["id"], prerequisites.describe(pre)), file=sys.stderr)
        return 1
    if pre.status == prerequisites.WAITING:
        # Its parent has not finished, so it must not become runnable ahead of it. A task that never ran just waits
        # (it starts when the work before it has passed). One that already ran is a person's call, later.
        if prerequisites.has_executed(db, t):
            print("task %d 已执行过，但它的前置工作还没完成：%s；前置通过后再运行 timetrace retry %d"
                  % (t["id"], prerequisites.describe(pre), t["id"]), file=sys.stderr)
            return 1
        fields["state"] = PENDING
        db.update_task(t["id"], **fields)
        if not waiting_already:
            db.add_event(EV_TASK_WAITING, tool=t.get("tool"), payload={
                "task_id": t["id"], "depends_on": pre.parent, "blocker": pre.blocker,
                "blocker_state": pre.blocker_state, "reason": "retried before its parent finished; waiting"})
        print("task %d → %s%s" % (t["id"], prerequisites.describe(pre), " (fresh session)" if args.fresh else ""))
        return 0
    db.update_task(t["id"], **fields)
    print("task %d → runnable%s" % (t["id"], " (fresh session)" if args.fresh else ""))
    last = db.latest_run(t["id"])
    if last and last.get("ended_at") is not None and last.get("exit_code") is None and last.get("interrupted"):
        # The retry is the decision to run it again. What it cannot know is whether the earlier tool still writes.
        print("note: the last run of task %d ended without a verified exit (待核对). Make sure nothing is still writing "
              "in %s before it runs; it will %s. A slot crash marker, if there is one, still refuses until a person "
              "clears it." % (t["id"], t.get("worktree") or "its worktree",
                              "start a new session there" if args.fresh or not t.get("session_id")
                              else "resume session %s" % t["session_id"]))
    return 0


def cmd_rm(args: argparse.Namespace) -> int:
    home, cfg, db = _open(args)
    t = db.get_task(args.task_id)
    if not t:
        print("no such task", file=sys.stderr)
        return 1
    if t["state"] == RUNNING:
        print("task %d is running; stop the daemon first" % t["id"], file=sys.stderr)
        return 1
    db.delete_task(t["id"])
    print("task %d removed (worktree %s left in place)" % (t["id"], t.get("worktree") or "-"))
    return 0


def cmd_events(args: argparse.Namespace) -> int:
    home, cfg, db = _open(args)
    ev = db.list_events(limit=args.limit, type_=args.type)
    if args.json:
        print(json.dumps(ev, ensure_ascii=False, indent=2))
    else:
        print(render.events_table(ev))
    return 0


def cmd_statusline(args: argparse.Namespace) -> int:
    """Claude Code statusLine hook: ingest the interactive session's rate_limits.

    Claude Code pipes a JSON document on stdin every time the status line refreshes.
    When it contains `rate_limits`, we store one sample per window with source
    `statusline`, so quota burned in your own Claude Code sessions (not only timetrace's
    headless runs) shows up in `timetrace status` and in the scheduler's exhaustion check.
    Prints a one-line quota summary for the status bar.
    """
    if args.install:
        return _install_statusline()
    if args.uninstall:
        return _uninstall_statusline()
    home = config.home()
    if not config.claude_quota_probe_enabled(config.load(home)["claude"]):
        return 0
    raw = sys.stdin.read()
    try:
        doc = json.loads(raw) if raw.strip() else {}
    except ValueError:
        doc = {}
    config.ensure_dirs(home)
    db = Database(home / "timetrace.db")
    now = int(time.time())
    runner_state.record(home, statusline_seen_at=now)
    rl = doc.get("rate_limits") or {}
    samples = []
    for key, w in rl.items():
        if not isinstance(w, dict) or w.get("used_percentage") is None:
            continue
        samples.append(Sample(
            bucket_key="claude:%s" % key, tool="claude", used_pct=float(w["used_percentage"]),
            reset_at=int(w["resets_at"]) if w.get("resets_at") else None,
            window_mins=300 if key.startswith("five_hour") else (10080 if key.startswith("seven_day") else None),
            is_representative=(key == "five_hour"), source="statusline",
        ))
    if samples:
        limits.record_samples(db, samples, now)
    rows = limits.snapshot(db)
    parts = []
    for r in rows:
        if r["tool"] == "claude" and r["bucket_key"] in ("claude:five_hour", "claude:seven_day"):
            parts.append("%s %d%%" % ("5h" if "five" in r["bucket_key"] else "7d",
                                      round(r["remaining_pct"])))
    codex_rows = [r for r in rows if r["bucket_key"] == "codex:codex:primary"]
    if codex_rows:
        parts.append("codex %d%%" % round(codex_rows[0]["remaining_pct"]))
    b = limits.binding(rows)
    if b:
        parts.append("⏳ %s" % render.countdown(b.get("reset_at"), now))
    print("timetrace · " + " · ".join(parts) if parts else "timetrace · no quota data yet")
    return 0


def _install_statusline(out=print, err=None) -> int:
    """Register `<timetrace> statusline` as Claude Code's statusLine command,
    chaining (never overwriting) a status line the user already has."""
    err = err or (lambda message: print(message, file=sys.stderr))
    home = config.home()
    if not config.claude_quota_probe_enabled(config.load(home)["claude"]):
        out("已关闭 Claude 余量嗅探，跳过安装状态栏钩子")
        return 0
    try:
        result, detail = statusline_hook.install(Path.home(), home, timetrace_command())
    except (OSError, ValueError) as exc:
        err("状态栏钩子未安装：%s 不是有效的 JSON 或无法写入（%s），请先修好它"
            % (statusline_hook.settings_path(Path.home()), exc.__class__.__name__))
        return 1
    if result == "refused":
        err("状态栏钩子未安装：%s" % detail)
        return 1
    if result == "chained":
        out("状态栏钩子已安装（与你原来的状态栏命令串联，原设置已备份；timetrace statusline --uninstall 可还原）")
    elif result == "unchanged":
        out("状态栏钩子：已安装")
    else:
        out("状态栏钩子已安装：%s" % detail)
    if result != "unchanged":
        out("重启 Claude Code 后，你自己在 Claude Code 里用掉的额度也会同步到刻迹")
    return 0


def _uninstall_statusline() -> int:
    try:
        result = statusline_hook.uninstall(Path.home(), config.home())
    except (OSError, ValueError) as exc:
        print("error: %s: %s" % (statusline_hook.settings_path(Path.home()), exc.__class__.__name__), file=sys.stderr)
        return 1
    print({"restored": "已还原原来的状态栏命令", "removed": "已移除状态栏钩子",
           "absent": "没有安装状态栏钩子"}[result])
    return 0


def _statusline_lines(home: Path, db: Database, cfg: Dict[str, Any]) -> List[str]:
    if not config.claude_quota_probe_enabled(cfg["claude"]):
        return ["Claude 状态栏钩子: 已关闭（claude.quota_probe=false）"]
    if not statusline_hook.installed(Path.home(), home):
        return ["Claude 状态栏钩子: 未安装 → 运行 timetrace statusline --install"]
    last = db.latest_sample_at("statusline")
    if last:
        return ["Claude 状态栏钩子: 已安装；上次额度样本 %s" % _iso_local(last)]
    return ["Claude 状态栏钩子: 已安装；还没有收到额度样本（在 Claude Code 里发一条消息后会出现）"]


# ---- parser ---------------------------------------------------------------------
def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="timetrace", description="刻迹 — quota-aware task queue for Claude Code and Codex")
    p.add_argument("--version", action="version", version="timetrace " + __version__)
    sub = p.add_subparsers(dest="cmd", required=True)
    from timetrace import inspections
    inspections.register(sub)

    s = sub.add_parser("status", help="quota buckets, reset countdowns, binding constraint")
    s.add_argument("--json", action="store_true")
    s.set_defaults(fn=cmd_status)

    a = sub.add_parser("add", help="queue a task")
    a.add_argument("prompt", help="task prompt ('-' reads stdin)")
    a.add_argument("--repo", required=True, help="git repository the task works in")
    a.add_argument("--tool", choices=TOOLS, default=None, help="force a tool (default: auto)")
    a.add_argument("--any-tool", action="store_true", dest="any_tool",
                   help="allow switching tool before start if the chosen one is exhausted")
    a.add_argument("--after", type=int, default=None, help="run only after this task is done")
    a.add_argument("--priority", type=int, default=0)
    a.add_argument("--on-success", dest="on_success", default=None,
                   help="prompt asking the finished session for follow-up tasks (v0.3)")
    a.set_defaults(fn=cmd_add)

    l = sub.add_parser("ls", help="list tasks")
    l.add_argument("--all", action="store_true", help="include done tasks")
    l.add_argument("--json", action="store_true")
    l.set_defaults(fn=cmd_ls)

    r = sub.add_parser("run", help="daemon loop")
    r.add_argument("--once", action="store_true", help="run a single loop iteration and exit")
    r.add_argument("--interval", type=int, default=None, help="seconds between idle polls")
    r.set_defaults(fn=cmd_run)

    g = sub.add_parser("logs", help="show the latest run log of a task")
    g.add_argument("task_id", type=int)
    g.add_argument("-f", "--follow", action="store_true")
    g.set_defaults(fn=cmd_logs)

    t = sub.add_parser("retry", help="put a failed/blocked task back in the queue")
    t.add_argument("task_id", type=int)
    t.add_argument("--fresh", action="store_true", help="drop the session and start over")
    t.set_defaults(fn=cmd_retry)

    d = sub.add_parser("rm", help="delete a task")
    d.add_argument("task_id", type=int)
    d.set_defaults(fn=cmd_rm)

    e = sub.add_parser("events", help="recent events")
    e.add_argument("--limit", type=int, default=50)
    e.add_argument("--type", default=None)
    e.add_argument("--json", action="store_true")
    e.set_defaults(fn=cmd_events)

    sl = sub.add_parser("statusline", help="Claude Code statusLine hook: ingest interactive quota")
    sl.add_argument("--uninstall", action="store_true",
                    help="remove the hook from ~/.claude/settings.json, restoring a chained original")
    sl.add_argument("--install", action="store_true",
                    help="register this command in ~/.claude/settings.json")
    sl.set_defaults(fn=cmd_statusline)

    cloud = sub.add_parser("cloud", help="bind this Mac to a TimeTrace account")
    cloud_sub = cloud.add_subparsers(dest="cloud_cmd", required=True)
    cloud_sub.add_parser("login", help="pair this computer").set_defaults(fn=cmd_cloud_login)
    cloud_sub.add_parser("status", help="show pairing status").set_defaults(fn=cmd_cloud_status)
    cloud_sub.add_parser("logout", help="remove local runner credentials").set_defaults(fn=cmd_cloud_logout)

    workspace = sub.add_parser("workspace", help="manage repositories exposed to remote tasks")
    workspace_sub = workspace.add_subparsers(dest="workspace_cmd", required=True)
    wa = workspace_sub.add_parser("add")
    wa.add_argument("path")
    wa.add_argument("--id")
    wa.add_argument("--name")
    wa.add_argument("--kind", choices=folder.KINDS, help="default: git when the path has .git, else folder")
    wa.set_defaults(fn=cmd_workspace_add)
    wl = workspace_sub.add_parser("list")
    wl.add_argument("--json", action="store_true")
    wl.set_defaults(fn=cmd_workspace_list)
    wr = workspace_sub.add_parser("remove")
    wr.add_argument("id")
    wr.set_defaults(fn=cmd_workspace_remove)
    wc = workspace_sub.add_parser("check", help="check commands a step's automatic acceptance may run")
    wc_sub = wc.add_subparsers(dest="check_cmd", required=True)
    trust = wc_sub.add_parser("trust", help="bind a finite objective to an independent external checker")
    trust.add_argument("workspace")
    trust.add_argument("name")
    trust.add_argument("--objective", required=True)
    trust.add_argument("--checker", required=True)
    trust.add_argument("--protect", action="append", default=[])
    trust.add_argument("--workflow", help="operator-owned JSON component DAG; final integration is automatic")
    trust.set_defaults(fn=cmd_workspace_check)
    wca = wc_sub.add_parser("add", help="register: timetrace workspace check add <workspace> <name> -- <command...>")
    wca.add_argument("workspace", help="workspace id, name or path")
    wca.add_argument("name", help="[a-z0-9_-]{1,40}")
    wca.add_argument("command", nargs=argparse.REMAINDER, help="program and arguments after --, run without a shell")
    wca.set_defaults(fn=cmd_workspace_check)
    wcl = wc_sub.add_parser("list")
    wcl.add_argument("workspace", nargs="?")
    wcl.set_defaults(fn=cmd_workspace_check)
    wcr = wc_sub.add_parser("remove")
    wcr.add_argument("workspace")
    wcr.add_argument("name")
    wcr.set_defaults(fn=cmd_workspace_check)

    rel = sub.add_parser("release", help="prepare, explicitly authorize, and verify a registered release")
    rel_sub = rel.add_subparsers(dest="release_cmd", required=True)
    rp = rel_sub.add_parser("prepare")
    rp.add_argument("workspace")
    rp.add_argument("--previous", required=True, help="exact known-good Git revision for rollback")
    rp.add_argument("--timeout", type=int, default=300)
    rp.set_defaults(fn=cmd_release)
    re = rel_sub.add_parser("execute")
    re.add_argument("id")
    re.add_argument("--approve", required=True, help="authorization hash from the reviewed prepare receipt, including rollback")
    re.set_defaults(fn=cmd_release)
    rs = rel_sub.add_parser("status")
    rs.add_argument("id")
    rs.set_defaults(fn=cmd_release)

    st = sub.add_parser("setup", help="guided setup: tools, repositories, pairing, LaunchAgent")
    st.add_argument("--repo", action="append", help="register this git repository (repeatable)")
    st.add_argument("--yes", "-y", action="store_true", help="accept the defaults without asking")
    st.add_argument("--no-pair", dest="no_pair", action="store_true", help="skip pairing with the phone")
    st.add_argument("--no-agent", dest="no_agent", action="store_true", help="skip installing the LaunchAgent")
    st.add_argument("--no-statusline", dest="no_statusline", action="store_true",
                    help="skip installing the Claude Code statusLine hook")
    st.set_defaults(fn=cmd_setup)

    conf = sub.add_parser("config", help="read or change ~/.timetrace/config.json")
    conf_sub = conf.add_subparsers(dest="config_cmd", required=True)
    conf_sub.add_parser("list", help="show every settable key").set_defaults(fn=cmd_config)
    cg = conf_sub.add_parser("get", help="print a key's effective value")
    cg.add_argument("key")
    cg.set_defaults(fn=cmd_config)
    cs = conf_sub.add_parser("set", help="write a top-level scalar key")
    cs.add_argument("key")
    cs.add_argument("value")
    cs.set_defaults(fn=cmd_config)

    agent = sub.add_parser("agent", help="run the Valley-connected local executor")
    agent_sub = agent.add_subparsers(dest="agent_cmd", required=True)
    ar = agent_sub.add_parser("run")
    ar.add_argument("--once", action="store_true")
    ar.add_argument("--interval", type=int, default=5)
    ar.set_defaults(fn=cmd_agent_run)
    sessions = agent_sub.add_parser("sessions", help="list work sessions and plan checkpoints saved on this computer")
    sessions.add_argument("--task", type=int, metavar="ID", help="show the session and run history of a local queue task")
    sessions.add_argument("--json", action="store_true", help="print the list as JSON")
    sessions.set_defaults(fn=cmd_agent_sessions)
    agent_sub.add_parser("doctor", help="check pairing, tools and workspaces").set_defaults(fn=cmd_agent_doctor)
    agent_sub.add_parser("pause", help="stop taking new work on this computer (running jobs continue)"
                         ).set_defaults(fn=cmd_agent_pause)
    agent_sub.add_parser("resume", help="take new work again after `agent pause`").set_defaults(fn=cmd_agent_pause)
    ad = agent_sub.add_parser("discard-results", help="set aside the results of an attempt the server refused (HTTP 409)")
    ad.add_argument("job")
    ad.add_argument("attempt")
    ad.add_argument("--yes", action="store_true", help="really set them aside (without it only shows what would be)")
    ad.set_defaults(fn=cmd_agent_discard_results)
    ar2 = agent_sub.add_parser("retry-results", help="send the stopped results of an attempt again (the server kept refusing them, HTTP 409)")
    ar2.add_argument("job")
    ar2.add_argument("attempt")
    ar2.add_argument("--yes", action="store_true", help="really send them again (without it only shows what would be)")
    ar2.set_defaults(fn=cmd_agent_retry_results)
    sync_p =agent_sub.add_parser("sync", help="have the running Runner re-check logins and report to Valley now")
    sync_p.add_argument("--timeout", type=int, default=120, help="seconds to wait for the Runner (default 120)")
    sync_p.set_defaults(fn=cmd_agent_sync)
    ai = agent_sub.add_parser("install", help="install the macOS LaunchAgent (and the Claude Code statusLine hook)")
    ai.add_argument("--no-statusline", dest="no_statusline", action="store_true",
                    help="do not register the Claude Code statusLine hook")
    ai.set_defaults(fn=cmd_agent_install)
    return p


def main(argv: Optional[List[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    return int(args.fn(args) or 0)
