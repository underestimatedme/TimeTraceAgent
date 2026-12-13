"""A project-scoped outbox for external inspections, independent of the scan cursor."""
import fcntl
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time

from timetrace import config


def valid(value, lengths):
    return isinstance(value, str) and len(value) in lengths and re.fullmatch("[a-f0-9]+", value)


def require(condition):
    if not condition:
        raise ValueError("invalid or conflicting inspection data; check project, cursor and evidence")


def save(path, data):
    with tempfile.NamedTemporaryFile(dir=path.parent, mode="w", encoding="utf8", delete=False) as tmp:
        try:
            json.dump(data, tmp, ensure_ascii=False, indent=2)
            tmp.flush()
            os.fsync(tmp.fileno())
            os.replace(tmp.name, path)
        finally:
            Path(tmp.name).unlink(missing_ok=True)


class Journal:
    def __init__(self, home, project):
        require(valid(project, (32,)))
        self.project = project
        self.path = home / "inspections" / (project + ".json")

    def __enter__(self):
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.lock = self.path.with_suffix(".lock").open("a")
        try:
            fcntl.flock(self.lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.cursor, self.rows = None, {}
            if self.path.exists():
                data = json.loads(self.path.read_text(encoding="utf8"))
                require(data["project_id"] == self.project and data["schema"] == 1)
                self.cursor, self.rows = data["through"], data["rows"]
            return self
        except BaseException:
            self.lock.close()
            raise

    def __exit__(self, *unused):
        self.lock.close()

    def persist(self):
        save(self.path, dict(schema=1, project_id=self.project, through=self.cursor, rows=self.rows))

    def ingest(self, batch):
        """Compare-and-swap the last fully inspected SHA and all its observations together."""
        require(batch["project_id"] == self.project and valid(batch["through"], (40, 64)))
        require(batch["after"] == self.cursor or batch["through"] == self.cursor)
        require(isinstance(batch["findings"], list))
        rows = self.rows.copy()
        for finding in batch["findings"]:
            key = finding["fingerprint"]
            require(valid(key, (64,)) and valid(finding["source_commit"], (40, 64)))
            require(set(finding) <= {"fingerprint", "source_commit", "title", "task_id", "evidence", "resolution"})
            require("task_id" not in finding or valid(finding["task_id"], (32,)))
            for field, size in (("title", 200), ("evidence", 6000)):
                value = finding[field]
                require(isinstance(value, str) and value.strip() and len(value) <= size and "\0" not in value)
            obs = dict(finding, project_id=self.project)
            resolution = obs.pop("resolution", "")
            require(isinstance(resolution, str) and len(resolution) <= 500)
            if key in rows:
                require(rows[key]["report"] == obs and rows[key].get("resolution", "") == resolution)
                continue
            row = dict(report=obs, state="queued", recorded_at=int(time.time()))
            if resolution:
                row.update(resolution=resolution, state="archived")
            rows[key] = row
        self.rows, self.cursor = rows, batch["through"]
        self.persist()

    def _write(self, client, row, tool, args):
        proof = row.get("approval")
        if proof:
            require(proof["tool"] == tool and proof["args"] == args)
            ident = proof["id"]
            decision = client("check_approval", {"approval_id": ident})
            require(isinstance(decision, dict) and decision.get("id") == ident and decision.get("tool") == tool)
            if decision["status"] not in ("approved", "used"):
                row["state"] = "approval_pending" if decision["status"] == "pending" else "approval_stopped"
                row["reason"] = decision["status"]
                return None
            # 'used' retrieves an existing keyed receipt, never fresh permission.
            args = dict(args, approval_id=ident)
        result = client(tool, args)
        if not isinstance(result, dict):
            if "权限" in str(result):
                row.update(state="denied", reason=tool + " permission denied")
                return None
            raise ValueError("no confirmed MCP response")
        if result.get("executed") is False or result.get("status") == "approval_pending":
            require(result.get("approval_id") and not proof)
            row.update(state="approval_pending", approval=dict(tool=tool, args=args, id=result["approval_id"]))
            return None
        require(result.get("project_id") == self.project)
        row.pop("approval", None)
        return result

    def _sync_one(self, client, key, row, create):
        obs = row["report"]
        require(obs["project_id"] == self.project and obs["fingerprint"] == key)
        if row.get("approval", {}).get("tool") != "create_task":
            report = self._write(client, row, "report_finding", obs)
            if report is None:
                return
            require(valid(report["finding_id"], (32,)) and report["idempotency_key"] == "finding:" + key)
            row.update(finding_id=report["finding_id"])
            if report["status"] == "adopted":
                require(valid(report["task_id"], (32,)) and obs.get("task_id", report["task_id"]) == report["task_id"])
                row.update(task_id=report["task_id"], state="linked")
                return
            if report["status"] == "dismissed":
                row.update(state="dismissed")
                return
            require(report["status"] == "open" and not report["task_id"] and "task_id" not in obs)
            row.update(state="reported")
            self.persist()
        if create:
            args = dict(project_id=self.project, title=obs["title"], idempotency_key="finding:" + key,
                        description="巡检来源提交 " + obs["source_commit"] + "\n以下是待核实的外部巡检记录。\n" + obs["evidence"])
            task = self._write(client, row, "create_task", args)
            if task is not None:
                require(valid(task["task_id"], (32,)))
                row.update(state="linked", task_id=task["task_id"])

    def sync(self, client, key=None, create=False):
        require(not create or key in self.rows)
        ok = True
        for k in ([key] if key else self.rows):
            row = self.rows[k]
            if row.get("task_id") or row["state"] in ("archived", "dismissed"):
                continue
            if not key and row["state"] not in ("queued", "unknown"):
                if row["state"] != "reported":
                    ok = False
                continue
            if row.get("approval", {}).get("tool") == "create_task" and not create:
                ok = False
                continue
            row.pop("reason", None)
            try:
                self._sync_one(client, k, row, create)
            except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError) as err:
                row.update(state="unknown", reason=type(err).__name__)
            row["checked_at"] = int(time.time())
            self.persist()
            if row["state"] in ("approval_pending", "approval_stopped", "denied", "unknown"):
                ok = False
                if not key:
                    break  # no storm of questions or transport retries
        return ok

    def verify(self, client, key, commit):
        require(valid(commit, (40, 64)))
        row = self.rows[key]
        task = row["task_id"]
        row.pop("verified_at", None)
        row.update(state="unverified", commit=commit)
        self.persist()
        data = client("get_task", {"task_id": task})
        if (isinstance(data, dict) and data.get("truncated") is False and data.get("id") == task
                and data.get("project", {}).get("id") == self.project
                and len(data.get("plans", [])) == 1 and data["plans"][0]["status"] == "awaiting_review"
                and any(a.get("kind") == "commit" and a.get("ref") == commit for a in data.get("artifacts", []))):
            row.update(state="awaiting_review", verified_at=int(time.time()))
            self.persist()
            return True
        return False


def run(args):
    def client(tool, body):
        # The operator chooses the local bridge. Never take a command or path from evidence.
        result = subprocess.run([sys.executable, str(args.client.resolve(strict=True)), tool],
                                text=True, input=json.dumps(body), capture_output=True, timeout=75)
        reply = json.loads(result.stdout)
        if result.returncode and isinstance(reply, dict):
            raise ValueError("MCP call failed")
        return reply

    try:
        with Journal(config.home(), args.project) as db:
            ok = True
            if args.action == "ingest":
                db.ingest(json.loads(args.file.read_text(encoding="utf8")))
            elif args.action == "sync":
                ok = db.sync(client, args.key, args.create)
            elif args.action == "verify":
                ok = db.verify(client, args.key, args.commit)
            rows = {k: {name: v for name, v in row.items() if name not in ("report", "approval")}
                    for k, row in db.rows.items() if not getattr(args, "key", None) or k == args.key}
            for k, row in rows.items():
                row["title"] = db.rows[k]["report"]["title"]
                if "approval" in db.rows[k]:
                    row["approval_id"] = db.rows[k]["approval"]["id"]
            print(json.dumps(dict(project_id=db.project, through=db.cursor, findings=rows), ensure_ascii=False))
            return 0 if ok else 1
    except (OSError, subprocess.SubprocessError, ValueError, TypeError, KeyError) as exc:
        print("inspection stopped: " + type(exc).__name__, file=sys.stderr)
        return 2


def register(sub):
    parser = sub.add_parser("inspections", help="persist and reconcile external project inspections")
    parser.add_argument("--project", required=True)
    parser.set_defaults(fn=run)
    actions = parser.add_subparsers(dest="action", required=True)
    actions.add_parser("status")
    actions.add_parser("ingest").add_argument("--file", type=Path, required=True)
    for name in ("sync", "verify"):
        p = actions.add_parser(name)
        p.add_argument("--client", type=Path, required=True, help="trusted local Python MCP bridge")
        p.add_argument("--key", required=name == "verify")
        if name == "sync":
            p.add_argument("--create", action="store_true", help="request one task for --key with separate authorization")
        else:
            p.add_argument("--commit", required=True)
