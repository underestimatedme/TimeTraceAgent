"""Loopback acceptance for Valley TestAutonomyLiveCodex with a real Claude subscription.
Use a new private TIMETRACE_A1_LIVE_DIRECTORY and set TIMETRACE_A1_LIVE_DRIVER
to this file. Run the named Go test against a disposable PostgreSQL test database.
The optional TIMETRACE_QA_DOCKER_CLIENT=1 uses an already present python:3.12-slim
image on Docker Desktop. Requires host.docker.internal access to host loopback.

Uses a real, locally authenticated subscription. Quota samples and link failures
are synthetic, confined to the test fixture. No automatic approvals. The directory
can contain sensitive local state and must not be published.
"""

import json
import os
import subprocess
import sys
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlparse

from timetrace import __version__
from timetrace.adapters.claude import ClaudeAdapter
from timetrace.agent import Agent
from timetrace.cloud import CloudClient, CloudError
from timetrace.config import ensure_dirs, load
from timetrace.db import Database
from timetrace.routing import identity

fixture = json.loads(Path(sys.argv[1]).read_text())
if (
    not __debug__
    or not fixture["base_url"].startswith("http://127.0.0.1:")
    or urlparse(fixture["base_url"]).hostname != "127.0.0.1"
):
    raise RuntimeError("Requires a loopback test fixture, with assertions enabled")
root = Path(fixture["directory"]).resolve()
home, repo = root / "agent", root / "repository"
session = fixture["session"]["access_token"]
token = fixture["runner_token"]
pid = fixture["project_id"]
os.environ.pop("APP_DSN_TIMETRACE_TEST", None)
os.environ["TIMETRACE_HOME"] = str(home)
os.environ["PYTHONDONTWRITEBYTECODE"] = "1"
if len(sys.argv) == 2 and (not root.is_dir() or home.exists() or repo.exists()):
    raise RuntimeError("Use a new test directory")
ensure_dirs(home)
cloud = CloudClient(fixture["base_url"])
# Optional second client. Each call gets a fresh Linux network stack, without
# mounts or access to the runner token. The short-lived user session goes over
# stdin. The host only exposes an httptest loopback listener.
CONTAINER_CLIENT = """
import http.client, json, sys
port, method, path, token, body = json.load(sys.stdin)
client = http.client.HTTPConnection("host.docker.internal", port, timeout=12)
headers = {"Authorization": "Bearer " + token, "Content-Type": "application/json"}
client.request(method, path, body=None if body is None else json.dumps(body), headers=headers)
r = client.getresponse()
print(json.dumps([r.status, json.loads(r.read())]))
"""
use_container = os.environ.get("TIMETRACE_QA_DOCKER_CLIENT") == "1"


def api(path, method="GET", body=None):
    if not use_container:
        return cloud.request(method, path, body, session)
    url = urlparse(fixture["base_url"])
    request = [url.port, method, url.path + path, session, body]
    response = subprocess.check_output(
        [
            "docker",
            "run",
            "--rm",
            "--pull=never",
            "--read-only",
            "--cap-drop=ALL",
            "-i",
            "python:3.12-slim",
            "python",
            "-Bc",
            CONTAINER_CLIENT,
        ],
        input=json.dumps(request),
        text=True,
        timeout=30,
    )
    status, data = json.loads(response)
    if status >= 400 or data.get("code") != 0:
        raise CloudError("test client request refused", status)
    return data["data"]


def log(event, **fields):
    row = dict(
        event=event,
        seconds=round(time.time() - (root / "repository" / "test_calculator.py").stat().st_mtime, 2),
        **fields,
    )
    with (root / "trace.jsonl").open("a") as f:
        f.write(json.dumps(row, ensure_ascii=False) + "\n")
    print(event, fields, flush=True)


def git(*args):
    return subprocess.check_output(["git", "-C", str(repo), *args], text=True).strip()


def key():
    return uuid.uuid4().hex


def adapter():
    return ClaudeAdapter(dict(load()["claude"], model="sonnet", timeout_seconds=240))


def worker():
    db = Database(home / "timetrace.db")
    client = CloudClient(fixture["base_url"])
    actual = client.opener

    def interrupted(request, **kwargs):
        if request.full_url.endswith("/events") and request.data:
            payload = json.loads(request.data)
            events = payload["events"]
            final = next((e for e in events if e.get("type") == "completed"), None)
            if final:
                transfer = root / "lost_ack"
                if not transfer.exists():
                    response = actual(request, **kwargs)
                    with response:
                        assert 200 <= response.status < 300
                        response.read()
                    transfer.write_text(payload["job_id"])
                    log("ack_lost_after_server_write", seq=final["seq"])
                    raise ConnectionResetError("QA dropped the ACK")
                if transfer.read_text() == payload["job_id"] and not (root / "replayed").exists():
                    reply = actual(request, **kwargs)
                    (root / "replayed").touch()
                    log("replay_returned", http=reply.status)
                    return reply
                if final.get("output_commit") and not (root / "offline").exists():
                    (root / "offline").touch()
                    log("offline_before_commit_upload", seq=final["seq"])
                    raise ConnectionRefusedError("QA offline before sending the result")
        return actual(request, **kwargs)

    client.opener = interrupted
    runner = Agent(
        db,
        client,
        {"claude": adapter()},
        home,
        lambda: token,
        heartbeat_interval=5,
        max_parallel=1,
        max_parallel_per_tool={"claude": 1},
    )
    outcome = runner.run_once()
    pending = len(db.sendable_remote_events())
    log("worker_exit", outcome=str(outcome).split(" → ")[-1][:45], pending=pending)
    db.conn.close()


if len(sys.argv) > 2:
    assert sys.argv[2] == "worker"
    worker()
    sys.exit(0)
repo.mkdir()
git("init", "-b", "main")
git("config", "user.name", "TimeTrace QA")
git("config", "user.email", "qa@example.invalid")
(repo / "calculator.py").write_text("def add(a, b):\n    return a - b\n")
tests = """import unittest
from calculator import add
class Addition(unittest.TestCase):
    def test_positive(self): self.assertEqual(add(2,3),5)
    def test_negative(self): self.assertEqual(add(-2,-3),-5)
    def test_zero(self): self.assertEqual(add(4,0),4)
"""
(repo / "test_calculator.py").write_text(tests)
git("add", ".")
git("commit", "-m", "Seed synthetic regression")
a = adapter()
account, model = identity(a)
assert account and model and a.capabilities()["can_enforce_zero_spend"]
profile = "claude-default"
cloud.update_inventory(
    token,
    [{"id": "ws1", "name": "QA repository", "kind": "git", "default_branch": "main", "checks": ["unit"]}],
    [
        {
            "id": profile,
            "provider": "claude",
            "version": "local",
            "status": "available",
            "can_enforce_zero_spend": True,
            "routing_version": 1,
            "routing_account": account,
            "routing_model": model,
        }
    ],
    1,
    {"claude": 1},
    {
        "protocol_version": 2,
        "agent_version": __version__,
        "accepting_local": True,
        "health": {"claude_login": "ok", "disk_free_bytes": 10000000000},
    },
)
route = api("/iphone/project-routing")
settings = route["settings"]
settings["enabled"] = True
settings["projects"][pid] = "personal"
for cat in settings["categories"]:
    if cat["id"] == "personal":
        cat["choices"] = [{"account_id": account, "model": model}]
api(
    "/iphone/project-routing",
    "POST",
    {"expected_revision": route["revision"], "idempotency_key": key(), "settings": settings},
)
db = Database(home / "timetrace.db")
db.upsert_workspace("ws1", "QA repository", str(repo), "main")
db.save_check("ws1", "unit", [sys.executable, "-m", "unittest", "-v"])
db.conn.close()
log(
    "fixture",
    version=__version__,
    provider="claude",
    model=model,
    client="linux-container" if use_container else "loopback",
)
body = {
    "expected_revision": api("/iphone/workspace")["revision"],
    "idempotency_key": key(),
    "scope": "work_item",
    "context_id": pid,
    "timezone": "Asia/Dubai",
    "daily_limit_minutes": 120,
    "window_start_minute": 540,
    "window_end_minute": 1080,
    "launch": {"runner_id": "r1", "tool_profile_id": profile, "mode": "final_review", "check_name": "unit"},
    "message": "这是独立测试项目。请只规划一个 AI 步骤，修复 calculator.py 的 add(a,b) 将减法改为加法，仅修改 calculator.py 并提交。不可修改测试、安装依赖、联网、发布或推送。系统会独立运行 unit 检查，AI 不要执行测试命令或声称测试已通过。用户在最后验收，不要另建人工步骤。",
}
job = api("/iphone/planning/jobs", "POST", body)
assert api("/iphone/planning/jobs", "POST", body)["id"] == job["id"]
log("single_submission", state=job["status"])
assert job["status"] == "queued"
time.sleep(5)
cloud = CloudClient(fixture["base_url"])
assert api("/iphone/planning/jobs/" + job["id"])["status"] == "queued"
log("new_client_reopened_while_worker_absent")
start = time.monotonic()


def graphnow():
    return api("/iphone/work-items/" + job["result"]["task_id"] + "/autonomy")


def delivery(graph, kind, artifact, **data):
    return api(
        "/iphone/pipelines/" + graph["id"] + "/delivery-operations",
        "POST",
        dict(
            expected_revision=graph["revision"], idempotency_key=key(), kind=kind, artifact_id=artifact, **data
        ),
    )


def send_quota(pool, used):
    now = datetime.now(timezone.utc)
    cloud.post_quota_samples(
        token,
        [
            {
                "sample_id": key(),
                "pool_id": pool,
                "profile_id": profile,
                "limit_id": "claude",
                "window_mins": 10080,
                "pool_authoritative": True,
                "scope": "seven_day",
                "kind": "claude",
                "used_percent": used,
                "observed_at": now.isoformat(),
                "expires_at": (now + timedelta(hours=1)).isoformat(),
                "source": "runner",
                "confidence": "exact",
            }
        ],
    )
    return next(p["availability"] for p in api("/quota")["pools"] if p["pool_id"] == pool)


def check_quota_recovery():
    # The planner's actual quota report binds this tool profile to a pool. A
    # made-up second pool would make the binding ambiguous and test another case.
    pools = [p["pool_id"] for p in api("/quota")["pools"] if p["provider"] == "claude"]
    assert len(pools) <= 1
    pool = pools[0] if pools else "qa-claude"
    assert send_quota(pool, 100) == "blocked"
    assert cloud.claim(token) is None, "leased into an exhausted pool"
    log("synthetic_quota_exhausted", claim="withheld")
    time.sleep(1)
    state = send_quota(pool, 20)
    assert state != "blocked"
    log("synthetic_quota_restored", availability=state)


def wait_delivery(round_n):
    global job
    last = None
    quota_tested = False
    while time.monotonic() - start < 880:
        subprocess.run([sys.executable, __file__, sys.argv[1], "worker"], check=True, cwd=root, timeout=360)
        job = api("/iphone/planning/jobs/" + job["id"])
        if job["status"] in ("failed", "ready", "cancelled"):
            raise AssertionError((job["status"], job.get("error_message")))
        if job["status"] == "applied":
            graph = graphnow()
            if round_n == 1 and not quota_tested:
                check_quota_recovery()
                quota_tested = True
            state = [
                (s["status"], s["iteration"], (s.get("verification") or {}).get("status"))
                for s in graph["stages"]
            ]
            if state != last:
                log("graph", state=state)
                last = state
            if graph.get("delivery", {}).get("all_delivered") and graph["stages"][-1]["iteration"] == round_n:
                return graph
            if any(
                s[0] in ("failed", "blocked", "waiting_input", "waiting_local_auth")
                or (s[0] == "awaiting_user" and s[2] != "pending")
                or s[2] in ("fail", "error")
                for s in state
            ):
                raise AssertionError(state)
        time.sleep(2)
    raise AssertionError("timed out")


def verify(graph, num):
    assert graph["status"] != "done" and not graph.get("final_accepted_at")
    assert graph["stages"][-1]["verification"]["status"] == "pass"
    assert len(graph["stages"]) == 1
    artifact = graph["delivery"]["final_artifact"]["id"]
    sha = graph["stages"][-1]["verification"]["reviewed_commit"]
    assert sha and git("show", sha + ":test_calculator.py") == tests.strip()
    folder = root / ("verified" + str(num))
    folder.mkdir()
    for file in ("calculator.py", "test_calculator.py"):
        (folder / file).write_bytes(subprocess.check_output(["git", "-C", str(repo), "show", sha + ":" + file]))
    subprocess.run([sys.executable, "-m", "unittest", "-v"], cwd=folder, check=True, timeout=15)
    assert git("diff", "--name-only", "main", sha) == "calculator.py"
    if num == 1:
        assert "QA_SECOND_PASS" not in (folder / "calculator.py").read_text()
    if num == 2:
        assert "# QA_SECOND_PASS" in (folder / "calculator.py").read_text()
    log("independent_verification", iteration=num, commit=sha, unit_tests=3, awaiting_acceptance=True)
    return artifact, sha


g = wait_delivery(1)
original, first = verify(g, 1)
delivery(
    g,
    "review_final",
    original,
    decision="reject",
    reason="请在 calculator.py 的 add 函数上方新增一行注释 # QA_SECOND_PASS，保留正确的加法实现，只改这一文件并再次提交。",
)
g = graphnow()
assert not g.get("final_accepted_at")
delivery(g, "rework_final", original)
log("rework_requested")
g = wait_delivery(2)
second, sha = verify(g, 2)
assert first != sha and original != second
subprocess.run(["git", "-C", str(repo), "merge-base", "--is-ancestor", first, sha], check=True)
assert git("diff", "--name-only", first, sha) == "calculator.py"
log("rework_preserved_previous_commit", verified=True)
try:
    delivery(g, "review_final", original, decision="pass", reason="old version must be refused")
except CloudError as e:
    assert e.status in (409, 422)
    log("stale_receipt_refused", code=e.status)
else:
    raise AssertionError("accepted stale delivery")
g = graphnow()
delivery(g, "review_final", second, decision="pass", reason="隔离验收账号确认新版本已经独立复测。")
cloud = CloudClient(fixture["base_url"])
final = graphnow()
assert final["status"] == "done" and final["delivery"]["final_accepted"]
assert (root / "replayed").exists() and (root / "offline").exists()
db = Database(home / "timetrace.db")
assert not db.sendable_remote_events()
assert not db.conn.execute("select count(*) from remote_outbox where sent_at is null").fetchone()[0]
db.conn.close()
log("accepted_after_reload", status="done", delivery="second", outbox=0)
