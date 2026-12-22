"""Structured results: `.timetrace/out/result.json` uploaded with the completion event."""
import json
import os
import subprocess
import tempfile
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path

from timetrace import results, worktree
from timetrace.adapters.base import SAFETY_RULES
from timetrace.agent import Agent
from timetrace.db import Database
from timetrace.models import RunResult

SECRET = "AKIA" + "ABCDEFGHIJKLMNOP"


def git(*args, cwd):
    return subprocess.run(["git"] + list(args), cwd=cwd, check=True, capture_output=True,
                          text=True).stdout.strip()


def init_repo(path: Path) -> None:
    path.mkdir()
    git("init", "-q", "-b", "main", cwd=path)
    git("config", "user.email", "t@example.invalid", cwd=path)
    git("config", "user.name", "t", cwd=path)
    (path / "README.md").write_text("hi\n")
    git("add", "README.md", cwd=path)
    git("commit", "-qm", "init", cwd=path)


class CollectTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / "wt"
        self.root.mkdir()
        (self.root / ".timetrace" / "out").mkdir(parents=True)

    def tearDown(self):
        self.tmp.cleanup()

    def write(self, value):
        data = value if isinstance(value, (bytes, str)) else json.dumps(value)
        path = self.root / ".timetrace" / "out" / "result.json"
        if isinstance(data, bytes):
            path.write_bytes(data)
        else:
            path.write_text(data, encoding="utf-8")

    def collect(self):
        return results.collect(str(self.root), head=lambda: "abc1234")

    def test_absent_file_means_no_structured_result(self):
        self.assertIsNone(self.collect())

    def test_valid_result_keeps_only_known_keys_and_redacts_strings(self):
        self.write({"artifacts": [{"kind": "link", "ref": "https://example.com/pr/1", "extra": "dropped"},
                                  {"kind": "note", "ref": "note", "content": "token " + SECRET}],
                    "pipeline_draft": {"title": "t", "stages": [{"key": "a", "brief": "use " + SECRET}]},
                    "unknown": {"x": 1}})
        got = self.collect()
        self.assertTrue(got["valid"])
        self.assertEqual(got["artifacts"][0], {"kind": "link", "ref": "https://example.com/pr/1"})
        self.assertNotIn(SECRET, json.dumps(got))
        self.assertIn("[REDACTED:aws]", got["artifacts"][1]["content"])
        self.assertEqual(set(got["result"]), {"pipeline_draft"})
        self.assertIn("[REDACTED:aws]", got["result"]["pipeline_draft"]["stages"][0]["brief"])

    def test_result_without_pipeline_draft_has_no_result(self):
        self.write({"artifacts": []})
        got = self.collect()
        self.assertTrue(got["valid"])
        self.assertEqual(got["artifacts"], [])
        self.assertIsNone(got["result"])

    def test_invalid_inputs(self):
        cases = {
            "oversize": json.dumps({"artifacts": [], "pad": "x" * (64 * 1024)}),
            "not json": "{broken",
            "not utf-8": b"\xff\xfe{}",
            "top-level list": json.dumps([{"kind": "doc", "ref": "a"}]),
        }
        for name, data in cases.items():
            with self.subTest(name=name):
                self.write(data)
                got = self.collect()
                self.assertFalse(got["valid"])
                self.assertEqual(got["artifacts"], [])
                self.assertIsNone(got["result"])

    def test_each_bad_artifact_is_dropped_alone(self):
        cases = {
            "artifacts not a list": {"kind": "doc"},
            "unknown kind": [{"kind": "exe", "ref": "a"}],
            "missing ref": [{"kind": "doc"}],
            "ref too long": [{"kind": "link", "ref": "r" * 513}],
            "content not text": [{"kind": "note", "ref": "n", "content": 5}],
            "bad commit sha": [{"kind": "commit", "ref": "c", "commit_sha": "zz"}],
            "empty string": [" "],
        }
        for name, bad in cases.items():
            with self.subTest(name=name):
                self.write({"artifacts": bad, "pipeline_draft": {"title": "t"}})
                got = self.collect()
                self.assertTrue(got["valid"])
                self.assertEqual(got["artifacts"], [])
                self.assertEqual(got["dropped_artifacts"], 1)
                self.assertEqual(got["result"], {"pipeline_draft": {"title": "t"}})

    def test_a_draft_that_is_not_an_object_is_dropped_not_fatal(self):
        # Real breakdown output: a one-line "draft" string next to valid sub-tasks.
        self.write({"pipeline_draft": "a ∥ b → c", "subtasks": [{"key": "a", "title": "A"}]})
        got = self.collect()
        self.assertTrue(got["valid"])
        self.assertEqual(set(got["result"]), {"subtasks"})
        self.assertEqual(got["dropped_artifacts"], 0)
        self.assertEqual(got["dropped_draft"], True)

    def test_a_report_is_kept_bounded_and_redacted(self):
        self.write({"artifacts": [], "report": {
            "verdict": " needs_review ", "summary": "  did it with " + SECRET + "  ",
            "unfinished": ["windows steps", "", 3, "x" * 400] + ["more"] * 20, "review_focus": None, "extra": 1}})
        got = self.collect()
        self.assertTrue(got["valid"])
        self.assertIs(got["dropped_report"], False)
        report = got["result"]["report"]
        self.assertEqual(set(report), {"verdict", "summary", "unfinished", "review_focus"})
        self.assertEqual(report["verdict"], "needs_review")
        self.assertIn("[REDACTED:aws]", report["summary"])
        self.assertNotIn(SECRET, json.dumps(got))
        self.assertEqual(len(report["unfinished"]), results.REPORT_ITEMS_MAX)
        self.assertEqual(report["unfinished"][0], "windows steps")
        self.assertEqual(len(report["unfinished"][1]), results.REPORT_ITEM_CHARS)
        self.assertTrue(report["unfinished"][1].endswith("…"))
        self.assertEqual(report["review_focus"], [])

    def test_a_secret_across_the_cut_is_redacted_before_the_cut(self):
        # A token that ends past the limit would lose the tail its pattern needs if the text were cut first.
        token = "ghp_" + "A" * 36
        self.assertIn("[REDACTED", results.redact(token))
        summary_pad = "x" * (results.REPORT_SUMMARY_CHARS - 41) + " "
        item_pad = "y" * (results.REPORT_ITEM_CHARS - 41) + " "
        self.write({"report": {"verdict": "success", "summary": summary_pad + token + " trailing",
                               "unfinished": [item_pad + token + " t"], "review_focus": [item_pad + token + " t"]}})
        got = self.collect()
        uploaded = json.dumps(got)
        self.assertNotIn("A" * 20, uploaded)
        report = got["result"]["report"]
        self.assertLessEqual(len(report["summary"]), results.REPORT_SUMMARY_CHARS)
        for key in ("unfinished", "review_focus"):
            self.assertLessEqual(len(report[key][0]), results.REPORT_ITEM_CHARS)

    def test_an_unusable_report_is_dropped_alone(self):
        for bad in ("done", [], {"summary": "no verdict"}, {"verdict": "passed"},
                    {"verdict": "success", "summary": 3}, {"verdict": "success", "unfinished": "x"}):
            self.write({"artifacts": [{"kind": "link", "ref": "https://example.com/1"}],
                        "subtasks": [{"key": "a", "title": "A"}], "report": bad})
            got = self.collect()
            self.assertTrue(got["valid"], bad)
            self.assertIs(got["dropped_report"], True, bad)
            self.assertEqual(set(got["result"]), {"subtasks"}, bad)
            self.assertEqual(len(got["artifacts"]), 1, bad)

    def test_a_path_string_is_read_as_a_doc_artifact(self):
        (self.root / "docs").mkdir()
        (self.root / "docs" / "req.md").write_text("# req\n")
        self.write({"artifacts": ["docs/req.md", {"kind": "link", "ref": "https://example.com"}]})
        got = self.collect()
        self.assertTrue(got["valid"])
        self.assertEqual(got["artifacts"], [{"kind": "doc", "ref": "docs/req.md", "content": "# req\n", "commit_sha": "abc1234"},
                                            {"kind": "link", "ref": "https://example.com"}])
        self.assertEqual(got["dropped_artifacts"], 0)

    def test_ref_at_the_limit_is_valid(self):
        self.write({"artifacts": [{"kind": "link", "ref": "r" * 512}]})
        self.assertTrue(self.collect()["valid"])

    def test_symlinked_result_is_never_followed(self):
        outside = Path(self.tmp.name) / "secret.json"
        outside.write_text(json.dumps({"artifacts": [{"kind": "note", "ref": SECRET}]}))
        os.symlink(outside, self.root / ".timetrace" / "out" / "result.json")
        got = self.collect()
        self.assertFalse(got["valid"])
        self.assertNotIn(SECRET, json.dumps(got))

    def test_doc_inside_the_repo_gets_content_and_head(self):
        (self.root / "docs").mkdir()
        (self.root / "docs" / "req.md").write_text("# 需求\npassword = " + "hunter2hunter2\n" + "刻" * 30000)
        self.write({"artifacts": [{"kind": "doc", "ref": "docs/req.md", "content": "model's copy"}]})
        art = self.collect()["artifacts"][0]
        self.assertEqual(art["commit_sha"], "abc1234")
        self.assertTrue(art["content"].startswith("# 需求"))
        self.assertNotIn("hunter2hunter2", art["content"])
        self.assertLessEqual(len(art["content"].encode("utf-8")), 64 * 1024)
        art["content"].encode("utf-8").decode("utf-8")

    def test_doc_outside_the_repo_gets_no_content(self):
        outside = Path(self.tmp.name) / "outside.md"
        outside.write_text(SECRET)
        os.symlink(outside, self.root / "link.md")
        (self.root / ".git").write_text("gitdir: /nowhere\n")
        for ref in ("../outside.md", str(outside), "link.md", ".git", "missing.md"):
            with self.subTest(ref=ref):
                self.write({"artifacts": [{"kind": "doc", "ref": ref}]})
                got = self.collect()
                self.assertTrue(got["valid"])
                self.assertNotIn("content", got["artifacts"][0])
                self.assertNotIn("commit_sha", got["artifacts"][0])
                self.assertNotIn(SECRET, json.dumps(got))

    def test_many_docs_stay_within_the_total_artifact_budget(self):
        (self.root / "docs").mkdir()
        refs = []
        for i in range(4):
            (self.root / "docs" / ("d%d.md" % i)).write_text("line\n" * 20000)
            refs.append({"kind": "doc", "ref": "docs/d%d.md" % i})
        self.write({"artifacts": refs})
        got = self.collect()
        self.assertTrue(got["valid"])
        self.assertEqual(len(got["artifacts"]), 4)
        self.assertLessEqual(len(json.dumps(got["artifacts"], ensure_ascii=False).encode("utf-8")),
                             results.ARTIFACTS_BYTES)


class FreshOutDirTest(unittest.TestCase):
    def test_fresh_run_moves_a_previous_out_dir_aside(self):
        with tempfile.TemporaryDirectory() as d:
            out = Path(d) / ".timetrace" / "out"
            out.mkdir(parents=True)
            (out / "result.json").write_text('{"artifacts": [{"kind": "note", "ref": "stale"}]}')
            self.assertTrue(results.prepare_out_dir(d, fresh=True))
            self.assertTrue(out.is_dir())
            self.assertEqual(list(out.iterdir()), [])
            self.assertIsNone(results.collect(d))
            moved = [p for p in (Path(d) / ".timetrace").iterdir() if p.name.startswith("out.prev-")]
            self.assertEqual(len(moved), 1)
            self.assertTrue((moved[0] / "result.json").is_file())

    def test_resume_keeps_the_out_dir(self):
        with tempfile.TemporaryDirectory() as d:
            out = Path(d) / ".timetrace" / "out"
            out.mkdir(parents=True)
            (out / "result.json").write_text("{}")
            self.assertTrue(results.prepare_out_dir(d))
            self.assertTrue((out / "result.json").is_file())

    def test_a_symlinked_out_dir_is_moved_aside_not_followed(self):
        with tempfile.TemporaryDirectory() as d:
            elsewhere = Path(d) / "elsewhere"; elsewhere.mkdir()
            (elsewhere / "result.json").write_text("{}")
            (Path(d) / "wt" / ".timetrace").mkdir(parents=True)
            (Path(d) / "wt" / ".timetrace" / "out").symlink_to(elsewhere)
            self.assertTrue(results.prepare_out_dir(str(Path(d) / "wt"), fresh=True))
            self.assertFalse((Path(d) / "wt" / ".timetrace" / "out").is_symlink())
            self.assertTrue((elsewhere / "result.json").is_file(), "the target is untouched")


class ExcludeTest(unittest.TestCase):
    def test_out_dir_never_shows_in_git_status_of_a_task_worktree(self):
        with tempfile.TemporaryDirectory() as d:
            repo = Path(d) / "repo"; init_repo(repo)
            path, _ = worktree.ensure(str(repo), 7, Path(d) / "home")
            out = Path(path) / ".timetrace" / "out"
            out.mkdir(parents=True)
            (out / "result.json").write_text("{}")
            self.assertEqual(git("status", "--porcelain", cwd=path), "")
            git("add", "-A", cwd=path)
            self.assertEqual(git("diff", "--cached", "--name-only", cwd=path), "")
            # Idempotent: a second ensure does not duplicate the pattern.
            worktree.ensure(str(repo), 7, Path(d) / "home")
            exclude = Path(git("rev-parse", "--git-path", "info/exclude", cwd=path))
            exclude = exclude if exclude.is_absolute() else Path(path) / exclude
            self.assertEqual(exclude.read_text().count(".timetrace/out/"), 1)

    def test_moved_aside_out_dirs_never_show_in_git_status(self):
        with tempfile.TemporaryDirectory() as d:
            repo = Path(d) / "repo"; init_repo(repo)
            path, _ = worktree.ensure(str(repo), 7, Path(d) / "home")
            results.prepare_out_dir(path)
            (Path(path) / ".timetrace" / "out" / "result.json").write_text("{}")
            results.prepare_out_dir(path, fresh=True)
            self.assertEqual(git("status", "--porcelain", "--ignored=no", cwd=path), "")

    def test_safety_rules_name_the_result_file(self):
        self.assertIn(".timetrace/out/result.json", SAFETY_RULES)


class TaskCloud:
    def __init__(self):
        self.events = []

    def claim(self, token):
        return {"job": {"id": "j1", "workspace_id": "ws1", "tool_profile_id": "codex-default",
                        "provider": "codex", "prompt": "write the doc"},
                "attempt_id": "a1", "lease_epoch": 1,
                "lease_expires_at": datetime.fromtimestamp(time.time() + 90, timezone.utc).isoformat()}

    def append_events(self, token, job_id, attempt_id, epoch, events):
        self.events.extend(events)

    def renew(self, token, attempt_id, epoch):
        return {"lease_expires_at": datetime.fromtimestamp(time.time() + 90, timezone.utc).isoformat()}

    def post_quota_samples(self, token, samples):
        return {}


class WritingAdapter:
    def __init__(self, payload):
        self.payload = payload

    def capabilities(self):
        return {"can_record": True, "can_read_quota": False, "can_dispatch": True,
                "can_resume": True, "can_enforce_zero_spend": True}

    def start(self, prompt, cwd, session_id, log_file, cancel_event=None):
        out = Path(cwd) / ".timetrace" / "out"
        assert out.is_dir(), "the runner prepares .timetrace/out before the run"
        if self.payload is not None:
            (Path(cwd) / "docs").mkdir(exist_ok=True)
            (Path(cwd) / "docs" / "req.md").write_text("# req\n")
            git("add", "docs/req.md", cwd=cwd)
            git("commit", "-qm", "doc", cwd=cwd)
            (out / "result.json").write_text(self.payload)
        return RunResult(exit_code=0, ok=True, output="done", session_id=session_id)


class AgentResultTest(unittest.TestCase):
    def run_job(self, payload):
        with tempfile.TemporaryDirectory() as d:
            db = Database(Path(d) / "timetrace.db")
            repo = Path(d) / "repo"; init_repo(repo)
            db.upsert_workspace("ws1", "repo", str(repo.resolve()), "main")
            cloud = TaskCloud()
            agent = Agent(db, cloud, {"codex": WritingAdapter(payload)}, Path(d), lambda: "token")
            self.assertEqual(agent.run_once(), "job j1 → awaiting_review")
            wt = next((Path(d) / "worktrees").iterdir())
            head = git("rev-parse", "HEAD", cwd=wt)
            self.assertEqual(git("status", "--porcelain", cwd=wt), "")
            return cloud.events[-1], head

    def test_completion_event_carries_artifacts_and_draft(self):
        event, head = self.run_job(json.dumps({
            "artifacts": [{"kind": "doc", "ref": "docs/req.md"}],
            "pipeline_draft": {"title": "p", "note": SECRET}}))
        self.assertEqual(event["type"], "completed")
        self.assertEqual(event["message"], "completed")
        self.assertEqual(event["artifacts"], [{"kind": "doc", "ref": "docs/req.md",
                                               "content": "# req\n", "commit_sha": head}])
        self.assertEqual(event["result"], {"pipeline_draft": {"title": "p", "note": "[REDACTED:aws]"}})

    def test_invalid_result_uploads_empty_artifacts_and_says_so(self):
        event, _ = self.run_job("{not json")
        self.assertEqual(event["type"], "completed")
        self.assertEqual(event["artifacts"], [])
        self.assertNotIn("result", event)
        self.assertIn("结构化结果无效", event["message"])
        self.assertIs(event["result_invalid"], True)

    def test_oversize_result_is_flagged_invalid(self):
        event, _ = self.run_job(json.dumps({"artifacts": [], "pad": "x" * (64 * 1024)}))
        self.assertIs(event["result_invalid"], True)
        self.assertIn("结构化结果无效", event["message"])

    def test_dropped_artifacts_are_noted_without_invalidating(self):
        event, _ = self.run_job(json.dumps({"artifacts": ["docs/req.md", {"kind": "exe", "ref": "a"}],
                                            "pipeline_draft": {"title": "p"}}))
        self.assertNotIn("result_invalid", event)
        self.assertNotIn("结构化结果无效", event["message"])
        self.assertIn("忽略 1 项格式无效的产出物", event["message"])
        self.assertEqual([a["ref"] for a in event["artifacts"]], ["docs/req.md"])
        self.assertEqual(event["result"], {"pipeline_draft": {"title": "p"}})

    def test_dropped_draft_is_noted_without_invalidating(self):
        event, _ = self.run_job(json.dumps({"pipeline_draft": "a → b"}))
        self.assertNotIn("result_invalid", event)
        self.assertIn("忽略格式无效的 pipeline_draft", event["message"])

    def test_completion_event_carries_the_report(self):
        event, _ = self.run_job(json.dumps({"artifacts": [], "report": {
            "verdict": "blocked", "summary": "tests need a database", "unfinished": ["migrations"]}}))
        self.assertNotIn("result_invalid", event)
        self.assertEqual(event["result"], {"report": {"verdict": "blocked", "summary": "tests need a database",
                                                      "unfinished": ["migrations"], "review_focus": []}})

    def test_dropped_report_is_noted_without_invalidating(self):
        event, _ = self.run_job(json.dumps({"artifacts": [], "report": {"verdict": "great"}}))
        self.assertNotIn("result_invalid", event)
        self.assertIn("忽略格式无效的 report", event["message"])
        self.assertNotIn("result", event)

    def test_valid_result_is_not_flagged(self):
        event, _ = self.run_job(json.dumps({"artifacts": []}))
        self.assertNotIn("result_invalid", event)

    def test_stale_result_in_a_reused_worktree_is_not_reported(self):
        with tempfile.TemporaryDirectory() as d:
            db = Database(Path(d) / "timetrace.db")
            repo = Path(d) / "repo"; init_repo(repo)
            db.upsert_workspace("ws1", "repo", str(repo.resolve()), "main")
            reused = Path(d) / "reused"; reused.mkdir()
            (reused / ".timetrace" / "out").mkdir(parents=True)
            (reused / ".timetrace" / "out" / "result.json").write_text(json.dumps({"pipeline_draft": {"old": 1}}))
            cloud = TaskCloud()
            agent = Agent(db, cloud, {"codex": WritingAdapter(None)}, Path(d), lambda: "token",
                          prepare_workspace=lambda *args, **kwargs: (str(reused), "timetrace/x"))
            self.assertEqual(agent.run_once(), "job j1 → awaiting_review")
            self.assertNotIn("result", cloud.events[-1])

    def test_no_result_file_adds_no_fields(self):
        event, _ = self.run_job(None)
        self.assertEqual(event["message"], "completed")
        self.assertNotIn("artifacts", event)
        self.assertNotIn("result", event)


if __name__ == "__main__":
    unittest.main()


class FileArtifactTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / "wt"
        (self.root / "dist").mkdir(parents=True)

    def tearDown(self):
        self.tmp.cleanup()

    def test_a_text_file_goes_up_without_a_timetrace_token_and_a_binary_one_as_it_is(self):
        token = "ttm_" + "Qw3rTy" * 5
        (self.root / "dist" / "run.log").write_text("TIMETRACE_MCP_TOKEN=" + token + "\nrest\n")
        data = results.read_file_artifact(str(self.root), "dist/run.log")
        self.assertNotIn(token.encode(), data)
        self.assertIn(b"rest", data)
        clean = b"\xff\xfe\x00\x01 harmless bytes ttm_short"
        (self.root / "dist" / "clean.bin").write_bytes(clean)
        self.assertEqual(results.read_file_artifact(str(self.root), "dist/clean.bin"), clean)
        # A file that is not text cannot be rewritten; one that holds a token is not uploaded, in any way it writes it.
        for name, blob in {"raw.bin": b"\xff\xfe" + token.encode() + b"\x00",
                           "utf16le.bin": b"\xff\xfe" + token.encode("utf-16-le"), "utf16be.bin": b"\xfe\xff" + token.encode("utf-16-be"),
                           "odd.bin": b"\x00" + token.encode("utf-16-le"), "shifted.bin": b"\xff" + token.encode("utf-16-le"), "run-in.bin": b"\xff" + b"prefix" + token.encode()}.items():
            (self.root / "dist" / name).write_bytes(blob)
            self.assertIsNone(results.read_file_artifact(str(self.root), "dist/" + name), name)
        (self.root / "dist" / "plain.txt").write_text("nothing to mask\n")
        self.assertEqual(results.read_file_artifact(str(self.root), "dist/plain.txt"), b"nothing to mask\n")

    def test_only_a_bounded_regular_file_inside_the_worktree_is_read(self):
        (self.root / "dist" / "pkg.zip").write_bytes(b"PK\x03\x04data")
        self.assertEqual(results.read_file_artifact(str(self.root), "dist/pkg.zip"), b"PK\x03\x04data")
        outside = Path(self.tmp.name) / "secret.txt"
        outside.write_text("secret")
        os.symlink(outside, self.root / "dist" / "link.zip")
        self.assertIsNone(results.read_file_artifact(str(self.root), "dist/link.zip"))
        self.assertIsNone(results.read_file_artifact(str(self.root), "../secret.txt"))
        (self.root / ".git").mkdir()
        (self.root / ".git" / "config").write_text("x")
        self.assertIsNone(results.read_file_artifact(str(self.root), ".git/config"))
        self.assertIsNone(results.read_file_artifact(str(self.root), "dist/missing.zip"))
        from unittest import mock
        with mock.patch.object(results, "FILE_BYTES", 4):
            self.assertIsNone(results.read_file_artifact(str(self.root), "dist/pkg.zip"))


class UploadCloud(TaskCloud):
    def __init__(self, fail=False):
        super().__init__()
        self.uploads, self.fail = [], fail

    def upload_job_file(self, token, job_id, name, data):
        if self.fail:
            raise RuntimeError("offline")
        self.uploads.append((token, job_id, name, data))
        return {"id": "file%d" % len(self.uploads)}


class FileWritingAdapter(WritingAdapter):
    def start(self, prompt, cwd, session_id, log_file, cancel_event=None):
        (Path(cwd) / "dist").mkdir(exist_ok=True)
        (Path(cwd) / "dist" / "pkg.zip").write_bytes(b"PK\x03\x04zip")
        return super().start(prompt, cwd, session_id, log_file, cancel_event)


class AgentFileUploadTest(unittest.TestCase):
    def run_job(self, cloud, payload):
        with tempfile.TemporaryDirectory() as d:
            db = Database(Path(d) / "timetrace.db")
            repo = Path(d) / "repo"; init_repo(repo)
            db.upsert_workspace("ws1", "repo", str(repo.resolve()), "main")
            agent = Agent(db, cloud, {"codex": FileWritingAdapter(payload)}, Path(d), lambda: "token")
            agent.run_once()
            return cloud.events[-1]

    def test_a_declared_file_is_uploaded_and_sent_by_its_id(self):
        cloud = UploadCloud()
        event = self.run_job(cloud, json.dumps({"artifacts": [
            {"kind": "file", "ref": "dist/pkg.zip", "content": "四个文件"},
            {"kind": "file", "ref": "dist/missing.zip"},
            {"kind": "doc", "ref": "docs/req.md"}]}))
        self.assertEqual(cloud.uploads, [("token", "j1", "pkg.zip", b"PK\x03\x04zip")])
        self.assertEqual(event["artifacts"][0], {"kind": "file", "ref": "file1", "content": "四个文件"})
        self.assertEqual([a["kind"] for a in event["artifacts"]], ["file", "doc"])
        self.assertIn("1 个文件未能上传", event["message"])

    def test_an_upload_failure_drops_the_file_but_keeps_the_completion(self):
        event = self.run_job(UploadCloud(fail=True), json.dumps({"artifacts": [
            {"kind": "file", "ref": "dist/pkg.zip"}]}))
        self.assertEqual(event["type"], "completed")
        self.assertEqual(event["artifacts"], [])
        self.assertIn("1 个文件未能上传", event["message"])


class DocDeliveryAdapter(WritingAdapter):
    """Runs `script(cwd)` in the task copy, then declares `artifacts` in result.json."""
    def __init__(self, script, artifacts):
        super().__init__(None)
        self.script, self.artifacts = script, artifacts

    def start(self, prompt, cwd, session_id, log_file, cancel_event=None):
        self.script(Path(cwd))
        (Path(cwd) / ".timetrace" / "out" / "result.json").write_text(json.dumps({"artifacts": self.artifacts}))
        return RunResult(exit_code=0, ok=True, output="done", session_id=session_id)


def commit(cwd, name, text="x\n"):
    path = Path(cwd) / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    git("add", "--", name, cwd=cwd)
    git("commit", "-qm", "add " + name, cwd=cwd)


class DocDeliveryTest(unittest.TestCase):
    workflow = False

    def run_job(self, script, artifacts):
        workflow = self.workflow
        with tempfile.TemporaryDirectory() as d:
            db = Database(Path(d) / "timetrace.db")
            repo = Path(d) / "repo"; init_repo(repo)
            base = git("rev-parse", "HEAD", cwd=repo)
            db.upsert_workspace("ws1", "repo", str(repo.resolve()), "main")

            class Cloud(TaskCloud):
                def claim(inner, token):
                    claim = super().claim(token)
                    if workflow:
                        claim["job"].update(stage_iteration=1, input_commit=base, input_commits=[base])
                    return claim
            cloud = Cloud()
            agent = Agent(db, cloud, {"codex": DocDeliveryAdapter(script, artifacts)}, Path(d), lambda: "token")
            outcome = agent.run_once()
            wt = next((Path(d) / "worktrees").iterdir())
            kept = sorted(p.name for p in (wt / "docs").glob("*")) if (wt / "docs").is_dir() else []
            return outcome, cloud.events, git("rev-parse", "HEAD", cwd=wt), kept, d

    def assert_refused(self, script, artifacts, kept):
        outcome, events, _, files, tmp = self.run_job(script, artifacts)
        self.assertEqual(outcome, "job j1 → failed")
        # The runner may report "running" first; what matters is that no "completed" follows.
        self.assertEqual(events[-1]["type"], "failed")
        self.assertNotIn("completed", [e["type"] for e in events])
        self.assertNotIn("artifacts", events[-1])
        self.assertNotIn(tmp, events[-1]["message"])
        self.assertNotIn("docs/", events[-1]["message"])
        self.assertEqual(files, kept, "files stay in the task copy")

    def test_declared_but_missing_doc_is_a_failure(self):
        self.assert_refused(lambda wt: None, [{"kind": "doc", "ref": "docs/gone.md"}], [])

    def test_uncommitted_doc_is_a_failure_and_the_file_is_kept(self):
        def script(wt):
            (wt / "docs").mkdir()
            (wt / "docs" / "new.md").write_text("draft\n")
        self.assert_refused(script, [{"kind": "doc", "ref": "docs/new.md"}], ["new.md"])

    def test_modified_after_commit_is_a_failure(self):
        def script(wt):
            commit(wt, "docs/a.md", "v1\n")
            (wt / "docs" / "a.md").write_text("v2\n")
        self.assert_refused(script, [{"kind": "doc", "ref": "docs/a.md"}], ["a.md"])

    def test_symlink_to_a_committed_file_is_a_failure(self):
        def script(wt):
            commit(wt, "docs/real.md", "r\n")
            os.symlink("real.md", wt / "docs" / "link.md")
            git("add", "--", "docs/link.md", cwd=wt)
            git("commit", "-qm", "link", cwd=wt)
        self.assert_refused(script, [{"kind": "doc", "ref": "docs/link.md"}], ["link.md", "real.md"])

    def test_committed_doc_is_delivered_with_the_delivered_sha(self):
        def script(wt):
            commit(wt, "docs/a.md", "# a\n")
            commit(wt, "src.txt")
        outcome, events, head, _, _ = self.run_job(script, [{"kind": "doc", "ref": "docs/a.md"}])
        self.assertEqual(outcome, "job j1 → awaiting_review")
        self.assertEqual(events[-1]["type"], "completed")
        doc = next(a for a in events[-1]["artifacts"] if a["ref"] == "docs/a.md")
        self.assertEqual((doc["content"], doc["commit_sha"]), ("# a\n", head))
        self.assertNotIn("output_commit", events[-1], "a plain task is not a workflow step")

    def test_inline_doc_without_a_file_stays_allowed(self):
        outcome, events, _, _, _ = self.run_job(
            lambda wt: None, [{"kind": "doc", "ref": "summary", "content": "inline"}])
        self.assertEqual(outcome, "job j1 → awaiting_review")
        self.assertEqual(events[-1]["type"], "completed")

    def test_failure_message_gives_a_count_not_paths(self):
        def script(wt):
            (wt / "docs").mkdir()
            (wt / "docs" / "secret-name.md").write_text("draft\n")
        _, events, _, _, _ = self.run_job(script, [{"kind": "doc", "ref": "docs/secret-name.md"}])
        self.assertNotIn("secret-name", events[-1]["message"])
        self.assertIn("1 个", events[-1]["message"])
        self.assertIn("重试", events[-1]["message"])


class WorkflowDocDeliveryTest(DocDeliveryTest):
    """The same cases as a real workflow step (stage_iteration=1)."""
    workflow = True

    def test_committed_doc_is_delivered_with_the_delivered_sha(self):
        def script(wt):
            commit(wt, "docs/a.md", "# a\n")
            commit(wt, "src.txt")
        outcome, events, head, _, _ = self.run_job(script, [{"kind": "doc", "ref": "docs/a.md"}])
        self.assertEqual(outcome, "job j1 → awaiting_review")
        done = events[-1]
        self.assertEqual(done["type"], "completed")
        doc = next(a for a in done["artifacts"] if a["ref"] == "docs/a.md")
        self.assertEqual(doc["commit_sha"], head)
        self.assertEqual(done["output_commit"], doc["commit_sha"])
        self.assertEqual(done["output_commit"], head)
