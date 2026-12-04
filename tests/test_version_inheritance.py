"""Verified Git version inheritance: Valley's `required_base_commit` on a task job,
the runner's `verified_base_commit` on its completion. Real git throughout."""
import json
import os
import subprocess
import tempfile
import unittest
import zlib
from pathlib import Path

from timetrace import inheritance, worktree
from timetrace.agent import Agent
from timetrace.db import Database
from timetrace.models import RunResult
from tests.test_remote_jobs import Adapter, Base, ControlCloud
from tests.test_parallel import QueueCloud

AUTHOR = ("-c", "user.name=Test", "-c", "user.email=test@example.invalid", "-c", "commit.gpgsign=false")


def git(*args, cwd):
    return subprocess.run(["git", *args], cwd=str(cwd), check=True, capture_output=True, text=True).stdout.strip()


def commit(cwd, name, text, message=None):
    path = Path(cwd) / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    git("add", name, cwd=cwd)
    git(*AUTHOR, "commit", "-qm", message or "change " + name, cwd=cwd)
    return git("rev-parse", "HEAD", cwd=cwd)


def short(sha):
    return sha[:12]


def write_result(cwd, value):
    """The run's own `.timetrace/out/result.json` (a str is written as it is)."""
    out = Path(cwd) / ".timetrace" / "out"
    out.mkdir(parents=True, exist_ok=True)
    (out / "result.json").write_text(value if isinstance(value, str) else json.dumps(value))


# What a provider wrote when its dependencies could not be installed: text that must never be relayed.
BLOCKED_SUMMARY = "npm install failed: getaddrinfo ENOTFOUND registry.npmjs.org in /Users/someone/private/worktree"
BLOCKED = {"report": {"verdict": "blocked", "summary": BLOCKED_SUMMARY, "unfinished": ["run the frontend tests"],
                      "review_focus": ["package.json"]},
           "artifacts": [{"kind": "doc", "ref": "NOTES.md"}, {"kind": "link", "ref": "https://example.invalid/log"}]}


class Script(Adapter):
    """Each run does the next step in the worktree (`step(Path(cwd))`), then
    returns the step's RunResult or a plain success."""

    def __init__(self, *steps):
        super().__init__()
        self.steps = list(steps)

    def _run(self, kind, cwd, session_id):
        self.calls.append((kind, cwd, git("rev-parse", "HEAD", cwd=cwd)))
        step = self.steps.pop(0) if self.steps else None
        result = step(Path(cwd)) if step else None
        return result or RunResult(exit_code=0, ok=True, output="done", session_id=session_id or "thread-1")

    def start(self, prompt, cwd, session_id, log_file, cancel_event=None, **kw):
        return self._run("start", cwd, session_id)

    def resume(self, prompt, cwd, session_id, log_file, cancel_event=None, **kw):
        return self._run("resume", cwd, session_id)


class SessionScript(Script):
    def capabilities(self):
        return dict(super().capabilities(), can_interact=True)

    def work_session(self, prompt, cwd, session_id, log_file, cancel_event, *, control, resuming, read_only, mcp=None):
        self.calls.append(("chat" if read_only else "turn", cwd, git("rev-parse", "HEAD", cwd=cwd)))
        control.provider_session("native-thread")
        if not read_only:
            step = self.steps.pop(0) if self.steps else None
            if step:
                result = step(Path(cwd))
                if result is not None:
                    return result
        control.assistant_message("reply")
        return RunResult(ok=True, session_id="native-thread", output="reply")


def session_job(job_id, mode="execute", **extra):
    return dict(id=job_id, plan_id="plan-" + job_id, kind="task_chat" if mode == "chat" else "task",
                work_session_id="session-1", work_session_turn_id="turn-" + job_id,
                work_session_message_id="message-" + job_id, work_session_mode=mode, **extra)


class History(Base):
    """main: initial (I0) → V (the version to inherit) → later (main moved on)."""

    def setUp(self):
        super().setUp()
        self.i0 = git("rev-parse", "HEAD", cwd=self.repo)
        self.v = commit(self.repo, "base.txt", "accepted version\n", "accepted version")
        self.later = commit(self.repo, "later.txt", "main moved on\n", "main moved on")

    def terminal(self, cloud, job="j1"):
        return self.events(cloud, job)[-1]

    def assert_verified(self, event, base, output=None):
        self.assertEqual(event["type"], "completed", event.get("message"))
        self.assertEqual(event["verified_base_commit"], base)
        if output:
            self.assertEqual(event["output_commit"], output)
        self.assertIn(base, git("rev-list", "--first-parent", event["output_commit"], cwd=self.repo).split())
        self.assertNotEqual(event["output_commit"], base)

    def assert_refused(self, event, *phrases):
        self.assertEqual(event["type"], "failed")
        self.assertNotIn("verified_base_commit", event)
        self.assertNotIn("output_commit", event)
        for phrase in phrases:
            self.assertIn(phrase, event["message"])

    def assert_no_proof_anywhere(self, cloud, job="j1"):
        for event in self.events(cloud, job):
            if event["type"] != "completed":
                self.assertNotIn("verified_base_commit", event)


# ---- the module on its own --------------------------------------------------------------------------------------


class RequiredBaseValueTest(unittest.TestCase):
    def test_absent_or_empty_means_no_requirement(self):
        for job in ({}, {"required_base_commit": None}, {"required_base_commit": ""}):
            self.assertEqual(inheritance.required_base(job), "")

    def test_only_a_full_lowercase_sha_is_accepted(self):
        self.assertEqual(inheritance.required_base({"required_base_commit": "a" * 40}), "a" * 40)
        self.assertEqual(inheritance.required_base({"required_base_commit": "b" * 64}), "b" * 64)
        for bad in ("main", "HEAD", "a" * 39, "a" * 41, "A" * 40, " " + "a" * 40, "a" * 40 + "\n",
                    "-" + "a" * 39, 12, ["a" * 40], {"sha": "a" * 40}, True, "a" * 7):
            with self.subTest(bad=bad):
                with self.assertRaises(inheritance.InheritanceError) as raised:
                    inheritance.required_base({"required_base_commit": bad})
                self.assertIn("完整", str(raised.exception))


class ModuleTest(History):
    def worktree(self, base, n=1):
        path, branch = worktree.ensure(str(self.repo), n, self.home, base=base)
        return path, branch

    def test_fast_forwards_a_clean_worktree_exactly_to_the_required_base(self):
        path, branch = self.worktree(self.i0)
        start, moved = inheritance.ensure_base(str(self.repo), path, branch, self.v)
        self.assertTrue(moved)
        self.assertEqual(start, self.v)
        self.assertEqual(git("rev-parse", "HEAD", cwd=path), self.v)
        self.assertEqual(git("rev-parse", "refs/heads/" + branch, cwd=self.repo), self.v)
        self.assertEqual(git("status", "--porcelain", cwd=path), "")
        # The user's checkout never moves.
        self.assertEqual(git("rev-parse", "HEAD", cwd=self.repo), self.later)

    def test_never_moves_backwards_from_work_already_on_the_base(self):
        path, branch = self.worktree(self.v)
        ahead = commit(path, "work.txt", "done\n")
        (Path(path) / "partial.txt").write_text("legitimate partial work\n")
        start, moved = inheritance.ensure_base(str(self.repo), path, branch, self.v, may_be_dirty=True)
        self.assertEqual((start, moved), (ahead, False))
        self.assertEqual(git("rev-parse", "HEAD", cwd=path), ahead)
        self.assertTrue((Path(path) / "partial.txt").exists())

    def test_a_fresh_run_needs_a_clean_worktree_even_without_a_move(self):
        path, branch = self.worktree(self.v)
        (Path(path) / "leftover.txt").write_text("from a crashed run\n")
        with self.assertRaises(inheritance.InheritanceError) as raised:
            inheritance.ensure_base(str(self.repo), path, branch, self.v)
        self.assertIn("未提交", str(raised.exception))
        self.assertIn("leftover.txt", str(raised.exception))

    def test_dirty_worktree_is_never_fast_forwarded(self):
        path, branch = self.worktree(self.i0)
        (Path(path) / "notes.txt").write_text("uncommitted\n")
        with self.assertRaises(inheritance.InheritanceError) as raised:
            inheritance.ensure_base(str(self.repo), path, branch, self.v, may_be_dirty=True)
        self.assertIn("未提交", str(raised.exception))
        self.assertIn(short(self.v), str(raised.exception))
        self.assertEqual(git("rev-parse", "HEAD", cwd=path), self.i0)
        self.assertEqual((Path(path) / "notes.txt").read_text(), "uncommitted\n")

    def test_diverged_worktree_is_refused_and_left_alone(self):
        path, branch = self.worktree(self.i0)
        wrong = commit(path, "wrong.txt", "built on the old version\n")
        with self.assertRaises(inheritance.InheritanceError) as raised:
            inheritance.ensure_base(str(self.repo), path, branch, self.v)
        message = str(raised.exception)
        self.assertIn("分叉", message)
        self.assertIn("git rebase", message)
        self.assertIn(branch, message)
        self.assertEqual(git("rev-parse", "HEAD", cwd=path), wrong)

    def test_base_reached_only_through_a_merge_is_not_inheritance(self):
        path, branch = self.worktree(self.i0)
        commit(path, "wrong.txt", "built on the old version\n")
        git(*AUTHOR, "merge", "--no-ff", "-q", "-m", "launder", self.v, cwd=path)
        laundered = git("rev-parse", "HEAD", cwd=path)
        with self.assertRaises(inheritance.InheritanceError) as raised:
            inheritance.ensure_base(str(self.repo), path, branch, self.v)
        self.assertIn("合并", str(raised.exception))
        self.assertEqual(git("rev-parse", "HEAD", cwd=path), laundered)

    def test_unfinished_merge_blocks_the_fast_forward(self):
        path, branch = self.worktree(self.i0)
        # A merge stopped half way with nothing left to resolve: the status is
        # clean, but moving the branch now would mix two operations.
        merge_head = Path(git("rev-parse", "--path-format=absolute", "--git-path", "MERGE_HEAD", cwd=path))
        merge_head.write_text(self.later + "\n")
        self.assertEqual(git("status", "--porcelain", cwd=path), "")
        with self.assertRaises(inheritance.InheritanceError) as raised:
            inheritance.ensure_base(str(self.repo), path, branch, self.v, may_be_dirty=True)
        self.assertIn("合并", str(raised.exception))
        self.assertEqual(git("rev-parse", "HEAD", cwd=path), self.i0)

    def test_unfinished_operation_is_partial_work_only_for_a_matched_resume(self):
        path, branch = self.worktree(self.v)
        merge_head = Path(git("rev-parse", "--path-format=absolute", "--git-path", "MERGE_HEAD", cwd=path))
        merge_head.write_text(self.later + "\n")
        with self.assertRaises(inheritance.InheritanceError) as raised:
            inheritance.ensure_base(str(self.repo), path, branch, self.v)  # a fresh run
        self.assertIn("合并", str(raised.exception))
        self.assertEqual(inheritance.ensure_base(str(self.repo), path, branch, self.v, may_be_dirty=True),
                         (self.v, False))
        self.assertTrue(merge_head.exists())

    def test_missing_base_object_asks_for_a_fetch(self):
        path, branch = self.worktree(self.i0)
        with self.assertRaises(inheritance.InheritanceError) as raised:
            inheritance.ensure_base(str(self.repo), path, branch, "0123456789" * 4)
        self.assertIn("git fetch", str(raised.exception))
        self.assertEqual(git("rev-parse", "HEAD", cwd=path), self.i0)

    def test_the_users_own_checkout_is_never_moved(self):
        with self.assertRaises(inheritance.InheritanceError):
            inheritance.ensure_base(str(self.repo), str(self.repo), "main", self.v)
        self.assertEqual(git("rev-parse", "HEAD", cwd=self.repo), self.later)

    def test_detached_or_other_branch_is_refused(self):
        path, branch = self.worktree(self.i0)
        git("checkout", "-q", "--detach", cwd=path)
        with self.assertRaises(inheritance.InheritanceError) as raised:
            inheritance.ensure_base(str(self.repo), path, branch, self.v)
        self.assertIn(branch, str(raised.exception))

    # -- the completion check --

    def test_single_and_multi_commit_outputs_are_strict_first_parent_descendants(self):
        path, _ = self.worktree(self.v)
        one = commit(path, "a.txt", "1\n")
        inheritance.verify_output(str(self.repo), self.v, one)
        commit(path, "b.txt", "2\n")
        git("checkout", "-qb", "side", self.v, cwd=path)
        side = commit(path, "side.txt", "side\n")
        git("checkout", "-q", "-", cwd=path)
        git(*AUTHOR, "merge", "--no-ff", "-q", "-m", "bring in side work", side, cwd=path)
        many = commit(path, "c.txt", "3\n")
        inheritance.verify_output(str(self.repo), self.v, many)

    def test_unchanged_output_is_not_a_new_version(self):
        with self.assertRaises(inheritance.Unchanged) as raised:
            inheritance.verify_output(str(self.repo), self.v, self.v)
        self.assertIsInstance(raised.exception, inheritance.InheritanceError)
        self.assertIn("没有", str(raised.exception))

    def test_older_or_unrelated_output_is_refused(self):
        for output in (self.i0,):
            with self.assertRaises(inheritance.InheritanceError) as raised:
                inheritance.verify_output(str(self.repo), self.v, output)
            self.assertIn("第一父", str(raised.exception))
            self.assertNotIsInstance(raised.exception, inheritance.Unchanged)

    def test_wrong_base_merge_cannot_launder_ancestry(self):
        path, _ = self.worktree(self.i0)
        commit(path, "wrong.txt", "built on the old version\n")
        git(*AUTHOR, "merge", "--no-ff", "-q", "-m", "launder", self.v, cwd=path)
        laundered = git("rev-parse", "HEAD", cwd=path)
        git("merge-base", "--is-ancestor", self.v, laundered, cwd=path)  # plain ancestry would pass
        with self.assertRaises(inheritance.InheritanceError) as raised:
            inheritance.verify_output(str(self.repo), self.v, laundered)
        self.assertIn("合并", str(raised.exception))

    def test_replace_refs_and_grafts_cannot_forge_ancestry(self):
        path, _ = self.worktree(self.i0)
        wrong = commit(path, "wrong.txt", "built on the old version\n")
        git("replace", "--graft", wrong, self.v, cwd=path)
        self.assertIn(self.v, git("rev-list", "--first-parent", wrong, cwd=path).split())  # git itself is fooled
        with self.assertRaises(inheritance.InheritanceError):
            inheritance.verify_output(str(self.repo), self.v, wrong)
        git("replace", "-d", wrong, cwd=path)
        common = Path(worktree.git_common_dir(str(self.repo)))
        (common / "info").mkdir(exist_ok=True)
        (common / "info" / "grafts").write_text("%s %s\n" % (wrong, self.v))
        with self.assertRaises(inheritance.InheritanceError):
            inheritance.verify_output(str(self.repo), self.v, wrong)

    def test_rewritten_object_file_is_detected(self):
        path, _ = self.worktree(self.i0)
        wrong = commit(path, "wrong.txt", "built on the old version\n")
        raw = subprocess.run(["git", "cat-file", "commit", wrong], cwd=path, check=True, capture_output=True).stdout
        forged = raw.replace(b"parent " + self.i0.encode(), b"parent " + self.v.encode())
        loose = Path(worktree.git_common_dir(str(self.repo))) / "objects" / wrong[:2] / wrong[2:]
        self.assertTrue(loose.is_file())
        os.chmod(loose, 0o644)
        loose.write_bytes(zlib.compress(b"commit %d\0" % len(forged) + forged))
        with self.assertRaises(inheritance.InheritanceError) as raised:
            inheritance.verify_output(str(self.repo), self.v, wrong)
        self.assertIn("git fsck", str(raised.exception))


# ---- task jobs through the Agent --------------------------------------------------------------------------------


def task(job_id="j1", **extra):
    return dict(id=job_id, plan_id=extra.pop("plan_id", "p-" + job_id), **extra)


class TaskJobTest(History):
    def run_job(self, adapter, id="j1", **job):
        cloud = QueueCloud([task(id, **job)])
        outcome = self.agent(cloud, adapter).run_once()
        return outcome, cloud

    def test_without_a_requirement_nothing_changes(self):
        for job_id, value in (("absent", None), ("empty", ""), ("null", "null")):
            with self.subTest(value=value):
                extra = ({} if value is None else
                         {"required_base_commit": None if value == "null" else value})
                adapter = Script(lambda cwd: commit(cwd, "f.txt", "x\n") and None)
                outcome, cloud = self.run_job(adapter, id=job_id, **extra)
                self.assertEqual(outcome, "job %s → awaiting_review" % job_id)
                event = self.terminal(cloud, job_id)
                self.assertNotIn("verified_base_commit", event)
                self.assertNotIn("output_commit", event)
                self.assertEqual(adapter.calls[0][2], self.later)  # the default branch, as before

    def test_fresh_task_starts_exactly_at_the_required_base_and_single_commit_is_verified(self):
        made = []
        adapter = Script(lambda cwd: made.append(commit(cwd, "feature.txt", "feature\n")))
        outcome, cloud = self.run_job(adapter, required_base_commit=self.v)
        self.assertEqual(outcome, "job j1 → awaiting_review")
        self.assertEqual(adapter.calls[0][2], self.v)  # not main's newer HEAD
        running, done = self.events(cloud)
        self.assertEqual(running["input_head"], self.v)
        self.assertEqual(done["input_head"], self.v)
        self.assert_verified(done, self.v, made[0])
        self.assertEqual(git("rev-parse", made[0] + "^", cwd=self.repo), self.v)
        self.assertNotIn("verified_base_commit", running)
        self.assertEqual(git("rev-parse", "HEAD", cwd=self.repo), self.later)

    def test_multi_commit_output_with_a_merge_on_the_line_is_verified(self):
        def work(cwd):
            commit(cwd, "one.txt", "1\n")
            git("checkout", "-qb", "helper", cwd=cwd)
            helper = commit(cwd, "helper.txt", "h\n")
            git("checkout", "-q", "-", cwd=cwd)
            git(*AUTHOR, "merge", "--no-ff", "-q", "-m", "merge helper", helper, cwd=cwd)
            commit(cwd, "two.txt", "2\n")
        outcome, cloud = self.run_job(Script(work), required_base_commit=self.v)
        self.assertEqual(outcome, "job j1 → awaiting_review")
        done = self.terminal(cloud)
        self.assert_verified(done, self.v)
        self.assertGreaterEqual(len(git("rev-list", "--first-parent", "%s..%s" % (self.v, done["output_commit"]),
                                        cwd=self.repo).split()), 3)

    def test_unchanged_run_is_refused_not_accepted(self):
        adapter = Script(lambda cwd: None)
        outcome, cloud = self.run_job(adapter, required_base_commit=self.v)
        self.assertEqual(outcome, "job j1 → failed")
        self.assert_refused(self.terminal(cloud), "没有", short(self.v))
        self.assert_no_proof_anywhere(cloud)

    def test_unchanged_run_that_reported_itself_blocked_says_so_and_still_fails(self):
        # Codex started at the right version, could not install the test dependencies, exited normally and wrote a
        # blocked report: no new commit, so still no delivery. The refusal now says the AI reported itself blocked.
        def blocked(cwd):
            (cwd / "NOTES.md").write_text("scratch the AI wrote\n")  # untracked: not part of any delivery
            write_result(cwd, BLOCKED)
        lines = []
        cloud = QueueCloud([task("j1", required_base_commit=self.v)])
        outcome = self.agent(cloud, Script(blocked), log=lines.append).run_once()
        self.assertEqual(outcome, "job j1 → failed")
        event = self.terminal(cloud)
        self.assert_refused(event, "主动报告", "受阻", "没有", "新的提交", short(self.v), "执行日志")
        self.assertEqual(event["message"], inheritance.UNCHANGED_BLOCKED % short(self.v))
        self.assertNotIn(inheritance.UNCHANGED % short(self.v), event["message"])
        self.assert_no_proof_anywhere(cloud)
        # Only the checked verdict changed the words: none of the run's own text, no result, no artifact.
        for key in ("result", "artifacts", "result_invalid", "run_facts", "branch"):
            self.assertNotIn(key, event)
        sent = json.dumps(self.events(cloud), ensure_ascii=False)
        for text in (BLOCKED_SUMMARY, "/Users/someone", "run the frontend tests", "package.json", "NOTES.md",
                     "example.invalid", str(self.d)):
            self.assertNotIn(text, sent)
        self.assertIn("job j1: delivery did not pass the version inheritance check "
                      "(no new commit; the run reported itself blocked)", lines)
        # The required version itself never became a delivery, and the user's checkout did not move.
        self.assertEqual(git("rev-parse", "HEAD", cwd=self.repo), self.later)

    def test_unchanged_run_without_a_checked_blocked_report_keeps_the_old_refusal(self):
        outside = self.d / "outside.json"
        outside.write_text(json.dumps(BLOCKED))
        cases = {
            "no result.json": None,
            "no report": {"artifacts": []},
            "needs_review": {"report": {"verdict": "needs_review", "summary": "x"}},
            "success": {"report": {"verdict": "success"}},
            "unknown verdict": {"report": {"verdict": "stuck"}},
            "verdict not text": {"report": {"verdict": ["blocked"]}},
            "report part of the wrong type": {"report": {"verdict": "blocked", "unfinished": "x"}},
            "blocked only in free text": {"report": {"verdict": "needs_review", "summary": "blocked"}, "verdict": "blocked"},
            "not JSON": "{\"report\": {\"verdict\": \"blocked\"",
            "invalid result (bad subtasks)": dict(BLOCKED, subtasks="not a list"),
            "too large": json.dumps(dict(BLOCKED, pad="x" * (64 * 1024))),
            "symlink": "symlink",
        }
        for n, (name, value) in enumerate(cases.items()):
            with self.subTest(case=name):
                def step(cwd, value=value):
                    if value == "symlink":
                        (cwd / ".timetrace" / "out").mkdir(parents=True, exist_ok=True)
                        os.symlink(str(outside), str(cwd / ".timetrace" / "out" / "result.json"))
                    elif value is not None:
                        write_result(cwd, value)
                job_id = "keep-%d" % n
                outcome, cloud = self.run_job(Script(step), id=job_id, required_base_commit=self.v)
                self.assertEqual(outcome, "job %s → failed" % job_id)
                event = self.terminal(cloud, job_id)
                self.assert_refused(event)
                self.assertEqual(event["message"], inheritance.UNCHANGED % short(self.v))
                self.assert_no_proof_anywhere(cloud, job_id)

    def test_a_blocked_report_never_changes_the_other_refusals_or_a_verified_delivery(self):
        def wrong(cwd):
            git("reset", "-q", "--hard", self.i0, cwd=cwd)
            commit(cwd, "wrong.txt", "old base\n")
            write_result(cwd, BLOCKED)

        def launder(cwd):
            wrong(cwd)
            git(*AUTHOR, "merge", "--no-ff", "-q", "-m", "make it look inherited", self.v, cwd=cwd)

        def uncommitted(cwd):
            (cwd / "base.txt").write_text("edited, never committed\n")
            write_result(cwd, BLOCKED)

        for job_id, step, phrases in (("wrong", wrong, ("第一父",)), ("launder", launder, ("合并",)),
                                      ("uncommitted", uncommitted, ("未提交",))):
            with self.subTest(case=job_id):
                outcome, cloud = self.run_job(Script(step), id=job_id, required_base_commit=self.v)
                self.assertEqual(outcome, "job %s → failed" % job_id)
                event = self.terminal(cloud, job_id)
                self.assert_refused(event, *phrases)
                self.assertNotIn("主动报告", event["message"])
                self.assert_no_proof_anywhere(cloud, job_id)

        # A new commit on the base is verified as before; the report rides on the completion as before.
        made = []
        def committed(cwd):
            made.append(commit(cwd, "partial.txt", "what could be done\n"))
            write_result(cwd, {"report": BLOCKED["report"]})
        outcome, cloud = self.run_job(Script(committed), id="committed", required_base_commit=self.v)
        self.assertEqual(outcome, "job committed → awaiting_review")
        done = self.terminal(cloud, "committed")
        self.assert_verified(done, self.v, made[0])
        self.assertEqual(done["result"]["report"]["verdict"], "blocked")
        self.assertEqual(done["message"].split(";")[0], "completed")

    def test_work_on_the_wrong_base_is_refused(self):
        def wrong(cwd):
            git("reset", "-q", "--hard", self.i0, cwd=cwd)
            commit(cwd, "wrong.txt", "old base\n")
        outcome, cloud = self.run_job(Script(wrong), required_base_commit=self.v)
        self.assertEqual(outcome, "job j1 → failed")
        self.assert_refused(self.terminal(cloud), short(self.v), "第一父")

    def test_merging_the_base_into_wrong_work_is_refused(self):
        def launder(cwd):
            git("reset", "-q", "--hard", self.i0, cwd=cwd)
            commit(cwd, "wrong.txt", "old base\n")
            git(*AUTHOR, "merge", "--no-ff", "-q", "-m", "make it look inherited", self.v, cwd=cwd)
        outcome, cloud = self.run_job(Script(launder), required_base_commit=self.v)
        self.assertEqual(outcome, "job j1 → failed")
        self.assert_refused(self.terminal(cloud), "合并")

    def test_replace_ref_planted_by_the_model_is_not_proof(self):
        def forge(cwd):
            git("reset", "-q", "--hard", self.i0, cwd=cwd)
            wrong = commit(cwd, "wrong.txt", "old base\n")
            git("replace", "--graft", wrong, self.v, cwd=cwd)
        outcome, cloud = self.run_job(Script(forge), required_base_commit=self.v)
        self.assertEqual(outcome, "job j1 → failed")
        self.assert_refused(self.terminal(cloud))

    def test_result_json_cannot_forge_proof(self):
        claims = {"verified_base_commit": self.v, "output_commit": self.v, "input_head": self.v,
                  "required_base_commit": self.v, "artifacts": [{"kind": "commit", "ref": "x", "commit_sha": self.v}]}
        def forge(cwd, change):
            out = cwd / ".timetrace" / "out"
            out.mkdir(parents=True, exist_ok=True)
            (out / "result.json").write_text(json.dumps(claims))
            if change:
                commit(cwd, "real.txt", "real\n")
        outcome, cloud = self.run_job(Script(lambda cwd: forge(cwd, False)), required_base_commit=self.v)
        self.assertEqual(outcome, "job j1 → failed")
        self.assert_refused(self.terminal(cloud), "没有")
        outcome, cloud = self.run_job(Script(lambda cwd: forge(cwd, True)), id="j2", required_base_commit=self.v)
        done = self.terminal(cloud, "j2")
        self.assert_verified(done, self.v)
        self.assertNotEqual(done["output_commit"], self.v)
        self.assertNotIn("verified_base_commit", json.dumps(done.get("result") or {}))

    def test_uncommitted_implementation_is_refused(self):
        adapter = Script(lambda cwd: (cwd / "base.txt").write_text("edited, never committed\n") and None)
        outcome, cloud = self.run_job(adapter, required_base_commit=self.v)
        self.assertEqual(outcome, "job j1 → failed")
        self.assert_refused(self.terminal(cloud), "提交")

    def test_malformed_requirement_never_starts_the_ai(self):
        for n, bad in enumerate(("main", self.v[:12], self.v.upper(), 42)):
            with self.subTest(bad=bad):
                adapter = Script()
                job_id = "bad-%d" % n
                outcome, cloud = self.run_job(adapter, id=job_id, required_base_commit=bad)
                self.assertEqual(outcome, "job %s → failed" % job_id)
                self.assertEqual(adapter.calls, [])
                self.assert_refused(self.terminal(cloud, job_id), "完整")
                self.assertEqual(len(self.events(cloud, job_id)), 1)

    def test_missing_base_never_starts_the_ai(self):
        adapter = Script()
        outcome, cloud = self.run_job(adapter, required_base_commit="0123456789" * 4)
        self.assertEqual(outcome, "job j1 → failed")
        self.assertEqual(adapter.calls, [])
        self.assert_refused(self.terminal(cloud), "git fetch")

    def test_input_commit_behind_the_base_is_fast_forwarded(self):
        adapter = Script(lambda cwd: commit(cwd, "f.txt", "x\n") and None)
        outcome, cloud = self.run_job(adapter, stage_iteration=1, input_commit=self.i0, input_commits=[self.i0],
                                      required_base_commit=self.v)
        self.assertEqual(outcome, "job j1 → awaiting_review")
        self.assertEqual(adapter.calls[0][2], self.v)
        done = self.terminal(cloud)
        self.assertEqual(done["input_head"], self.v)
        self.assert_verified(done, self.v)

    def test_input_commit_diverged_from_the_base_never_starts_the_ai(self):
        git("checkout", "-qb", "other", self.i0, cwd=self.repo)
        other = commit(self.repo, "other.txt", "other line\n")
        git("checkout", "-q", "main", cwd=self.repo)
        adapter = Script()
        outcome, cloud = self.run_job(adapter, stage_iteration=1, input_commit=other, input_commits=[other],
                                      required_base_commit=self.v)
        self.assertEqual(outcome, "job j1 → failed")
        self.assertEqual(adapter.calls, [])
        self.assert_refused(self.terminal(cloud), "分叉")

    def test_extra_workflow_inputs_cannot_move_the_pinned_start_before_the_ai_runs(self):
        branches = []
        for name in ("a", "b"):
            git("checkout", "-qb", "input-" + name, self.v, cwd=self.repo)
            branches.append(commit(self.repo, name + ".txt", name + "\n"))
        git("checkout", "-q", "main", cwd=self.repo)
        adapter = Script(lambda cwd: None)  # the model adds nothing; the runner's merge is the output
        outcome, cloud = self.run_job(adapter, stage_iteration=1, input_commit=self.v,
                                      input_commits=[self.v] + branches, required_base_commit=self.v)
        self.assertEqual(outcome, "job j1 → failed")
        self.assertEqual(adapter.calls, [])
        self.assert_refused(self.terminal(cloud), "起点")

    def test_workflow_input_that_launders_the_base_never_starts_the_ai(self):
        git("checkout", "-qb", "laundered", self.i0, cwd=self.repo)
        commit(self.repo, "wrong.txt", "old base\n")
        git(*AUTHOR, "merge", "--no-ff", "-q", "-m", "launder", self.v, cwd=self.repo)
        laundered = git("rev-parse", "HEAD", cwd=self.repo)
        git("checkout", "-q", "main", cwd=self.repo)
        adapter = Script()
        outcome, cloud = self.run_job(adapter, stage_iteration=1, input_commit=self.v,
                                      input_commits=[self.v, laundered], required_base_commit=self.v)
        self.assertEqual(outcome, "job j1 → failed")
        self.assertEqual(adapter.calls, [])
        self.assert_refused(self.terminal(cloud), "第一父")

    def test_folder_workspace_cannot_prove_inheritance(self):
        from tests.test_folder_workspace import FolderAdapter
        folder = self.d / "footage"
        folder.mkdir()
        self.db.upsert_workspace("ws1", "footage", str(folder), "", kind="folder")
        adapter = FolderAdapter()
        outcome, cloud = self.run_job(adapter, required_base_commit=self.v)
        self.assertEqual(outcome, "job j1 → failed")
        self.assertEqual(adapter.calls, [])
        self.assert_refused(self.terminal(cloud), "Git")

    def test_wrong_first_run_then_redo_from_a_fresh_job(self):
        def wrong(cwd):
            git("reset", "-q", "--hard", self.i0, cwd=cwd)
            commit(cwd, "wrong.txt", "old base\n")
        cloud = QueueCloud([task("j1", plan_id="p1", required_base_commit=self.v),
                            task("j2", plan_id="p1", required_base_commit=self.v, recovery_confirmed=True)])
        adapter = Script(wrong, lambda cwd: commit(cwd, "right.txt", "on the base\n") and None)
        agent = self.agent(cloud, adapter)
        self.assertEqual(agent.run_once(), "job j1 → failed")
        self.assert_refused(self.terminal(cloud, "j1"))
        self.assertEqual(agent.run_once(), "job j2 → awaiting_review")
        self.assertEqual(adapter.calls[1][2], self.v)
        self.assert_verified(self.terminal(cloud, "j2"), self.v)


class QuotaResumeTest(History):
    """A run blocked by quota keeps partial work in a checkpoint; the
    recovery job (same plan, possibly after a runner restart) resumes it."""

    def blocked_first(self):
        def partial(cwd):
            self.partial = commit(cwd, "step1.txt", "first half\n")
            (cwd / "step2.txt").write_text("unfinished\n")  # legitimate uncommitted partial work
            return RunResult(exit_code=1, blocked=True, error="usage limit", session_id="thread-1")
        adapter = Script(partial)
        cloud = QueueCloud([task("j1", plan_id="p1", required_base_commit=self.v)])
        self.assertEqual(self.agent(cloud, adapter).run_once(), "job j1 → waiting_quota")
        checkpoint = self.db.get_checkpoint("p1")
        self.assertEqual(checkpoint.git_head, self.partial)
        return checkpoint

    def restarted(self, cloud, adapter):
        self.db.close()
        self.db = Database(self.d / "timetrace.db")
        return self.agent(cloud, adapter)

    def test_restart_resumes_partial_work_without_moving_and_verifies(self):
        checkpoint = self.blocked_first()
        def finish(cwd):
            git("add", "step2.txt", cwd=cwd)
            git(*AUTHOR, "commit", "-qm", "second half", cwd=cwd)
        adapter = Script(finish)
        cloud = QueueCloud([task("j2", plan_id="p1", required_base_commit=self.v)])
        self.assertEqual(self.restarted(cloud, adapter).run_once(), "job j2 → awaiting_review")
        self.assertEqual(adapter.calls[0][0], "resume")
        self.assertEqual(adapter.calls[0][2], self.partial)
        done = self.terminal(cloud, "j2")
        self.assertEqual(done["input_head"], self.partial)  # the actual starting HEAD
        self.assert_verified(done, self.v)
        self.assertEqual(git("rev-parse", done["output_commit"] + "^", cwd=self.repo), checkpoint.git_head)

    def test_resumed_protected_round_reports_its_original_verified_start(self):
        self.blocked_first()
        cloud = QueueCloud([task("j2", plan_id="p1", stage_iteration=1, input_head=self.v,
                                 required_base_commit=self.v)])
        def finish(cwd):
            git("add", "step2.txt", cwd=cwd)
            git(*AUTHOR, "commit", "-qm", "finish", cwd=cwd)
        self.assertEqual(self.restarted(cloud, Script(finish)).run_once(), "job j2 → awaiting_review")
        done = self.terminal(cloud, "j2")
        self.assertEqual(done["input_head"], self.v)
        self.assert_verified(done, self.v)

    def test_resumed_protected_round_with_no_original_start_preserves_its_checkpoint(self):
        self.blocked_first()
        adapter = Script()
        cloud = QueueCloud([task("j2", plan_id="p1", stage_iteration=1, required_base_commit=self.v)])
        self.assertEqual(self.restarted(cloud, adapter).run_once(), "job j2 → failed")
        self.assertEqual(adapter.calls, [])
        self.assert_refused(self.terminal(cloud, "j2"), "起点")

    def test_dirty_partial_work_that_needs_a_newer_base_is_blocked_and_kept(self):
        checkpoint = self.blocked_first()
        newer = git("commit-tree", "-p", self.partial, "-m", "newer accepted version",
                    git("rev-parse", self.partial + "^{tree}", cwd=self.repo), cwd=self.repo)
        adapter = Script()
        cloud = QueueCloud([task("j2", plan_id="p1", required_base_commit=newer)])
        self.assertEqual(self.restarted(cloud, adapter).run_once(), "job j2 → failed")
        self.assertEqual(adapter.calls, [])
        self.assert_refused(self.terminal(cloud, "j2"), "未提交", "step2.txt")
        kept = self.db.get_checkpoint("p1")
        self.assertEqual((kept.git_head, kept.dirty_paths_digest), (checkpoint.git_head, checkpoint.dirty_paths_digest))
        self.assertEqual(worktree.snapshot(checkpoint.execution_path), (checkpoint.git_head, checkpoint.dirty_paths_digest))

    def test_partial_work_diverged_from_a_new_base_is_blocked_and_kept(self):
        checkpoint = self.blocked_first()
        adapter = Script()
        cloud = QueueCloud([task("j2", plan_id="p1", required_base_commit=self.later)])
        self.assertEqual(self.restarted(cloud, adapter).run_once(), "job j2 → failed")
        self.assertEqual(adapter.calls, [])
        self.assert_refused(self.terminal(cloud, "j2"), short(self.later))
        self.assertEqual(worktree.snapshot(checkpoint.execution_path), (checkpoint.git_head, checkpoint.dirty_paths_digest))
        self.assertIsNotNone(self.db.get_checkpoint("p1"))


class WorkSessionTest(History):
    def test_first_turn_rework_identical_redo_and_newer_base_across_restarts(self):
        outputs = []
        adapter = SessionScript(lambda cwd: outputs.append(commit(cwd, "one.txt", "1\n")) and None,
                                lambda cwd: outputs.append(commit(cwd, "two.txt", "2\n")) and None,
                                lambda cwd: None,
                                lambda cwd: outputs.append(commit(cwd, "three.txt", "3\n")) and None)
        cloud = ControlCloud([session_job("first", required_base_commit=self.v)])
        self.assertEqual(self.agent(cloud, adapter).run_once(), "job first → awaiting_review")
        first = self.terminal(cloud, "first")
        self.assertEqual(adapter.calls[0][2], self.v)
        self.assertEqual(first["input_head"], self.v)
        self.assert_verified(first, self.v, outputs[0])
        cwd = adapter.calls[0][1]

        # Rework on the same base, by a restarted runner: starts where the last turn ended.
        cloud.jobs.append(session_job("rework", provider_session_id="native-thread", required_base_commit=self.v))
        self.db.close(); self.db = Database(self.d / "timetrace.db")
        self.assertEqual(self.agent(cloud, adapter).run_once(), "job rework → awaiting_review")
        rework = self.terminal(cloud, "rework")
        self.assertEqual(adapter.calls[1], ("turn", cwd, outputs[0]))
        self.assertEqual(rework["input_head"], outputs[0])
        self.assert_verified(rework, self.v, outputs[1])

        # An identical redo (same base, nothing new needed): the delivered version still inherits the base.
        cloud.jobs.append(session_job("redo", provider_session_id="native-thread", required_base_commit=self.v))
        self.assertEqual(self.agent(cloud, adapter).run_once(), "job redo → awaiting_review")
        redo = self.terminal(cloud, "redo")
        self.assertEqual(redo["input_head"], outputs[1])
        self.assert_verified(redo, self.v, outputs[1])

        # A read-only chat turn never moves anything and proves nothing.
        cloud.jobs.append(session_job("chat", "chat", provider_session_id="native-thread",
                                      required_base_commit=self.v))
        self.assertEqual(self.agent(cloud, adapter).run_once(), "job chat → replied")
        self.assertNotIn("verified_base_commit", self.terminal(cloud, "chat"))

        # Valley accepted the delivery and merged it to main: the next turn fast-forwards to that version.
        git(*AUTHOR, "merge", "--no-ff", "-q", "-m", "accept delivery", outputs[1], cwd=self.repo)
        accepted = git("rev-parse", "HEAD", cwd=self.repo)
        cloud.jobs.append(session_job("next", provider_session_id="native-thread", required_base_commit=accepted))
        self.assertEqual(self.agent(cloud, adapter).run_once(), "job next → awaiting_review")
        nxt = self.terminal(cloud, "next")
        self.assertEqual(adapter.calls[-1], ("turn", cwd, accepted))
        self.assertEqual(nxt["input_head"], accepted)
        self.assert_verified(nxt, accepted, outputs[2])
        self.assertEqual(git("rev-parse", "HEAD", cwd=self.repo), accepted)  # the user's checkout untouched

    def test_crash_after_the_fast_forward_resumes_after_a_restart(self):
        outputs = []
        adapter = SessionScript(lambda cwd: outputs.append(commit(cwd, "one.txt", "1\n")) and None)
        cloud = ControlCloud([session_job("first", required_base_commit=self.v)])
        self.assertEqual(self.agent(cloud, adapter).run_once(), "job first → awaiting_review")
        git(*AUTHOR, "merge", "--no-ff", "-q", "-m", "accept", outputs[0], cwd=self.repo)
        accepted = git("rev-parse", "HEAD", cwd=self.repo)

        class Crash(SessionScript):
            def work_session(self, *args, **kwargs):
                raise RuntimeError("provider process died before it started")
        cloud.jobs.append(session_job("crash", provider_session_id="native-thread", required_base_commit=accepted))
        outcome = self.agent(cloud, Crash()).run_once()
        self.assertTrue(outcome.startswith("job crash → ") and "awaiting_review" not in outcome, outcome)
        self.assertNotIn("completed", [e["type"] for e in self.events(cloud, "crash")])
        self.assert_no_proof_anywhere(cloud, "crash")
        checkpoint = self.db.get_checkpoint("work-session:session-1")
        self.assertEqual(checkpoint.git_head, accepted)  # the runner's own move is recorded

        self.db.close(); self.db = Database(self.d / "timetrace.db")
        again = SessionScript(lambda cwd: outputs.append(commit(cwd, "two.txt", "2\n")) and None)
        cloud.jobs.append(session_job("again", provider_session_id="native-thread", required_base_commit=accepted))
        self.assertEqual(self.agent(cloud, again).run_once(), "job again → awaiting_review")
        self.assertEqual(again.calls[0][2], accepted)
        self.assert_verified(self.terminal(cloud, "again"), accepted, outputs[1])

    def test_wrong_first_turn_then_rework_is_refused_without_moving_back(self):
        def wrong(cwd):
            git("reset", "-q", "--hard", self.i0, cwd=cwd)
            commit(cwd, "wrong.txt", "old base\n")
        adapter = SessionScript(wrong)
        cloud = ControlCloud([session_job("first", required_base_commit=self.v)])
        self.assertEqual(self.agent(cloud, adapter).run_once(), "job first → failed")
        first = self.terminal(cloud, "first")
        self.assert_refused(first, short(self.v))
        self.assertEqual(first["provider_session_id"], "native-thread")
        cwd = adapter.calls[0][1]
        wrong_head = git("rev-parse", "HEAD", cwd=cwd)

        cloud.jobs.append(session_job("rework", provider_session_id="native-thread", required_base_commit=self.v))
        self.assertEqual(self.agent(cloud, adapter).run_once(), "job rework → failed")
        self.assertEqual(len(adapter.calls), 1)  # the AI was not started again
        self.assert_refused(self.terminal(cloud, "rework"), "分叉", "git rebase")
        self.assertEqual(git("rev-parse", "HEAD", cwd=cwd), wrong_head)  # never moved back
        self.assert_no_proof_anywhere(cloud, "rework")

    def test_unchanged_first_turn_is_refused(self):
        adapter = SessionScript(lambda cwd: None)
        cloud = ControlCloud([session_job("first", required_base_commit=self.v)])
        self.assertEqual(self.agent(cloud, adapter).run_once(), "job first → failed")
        self.assert_refused(self.terminal(cloud, "first"), "没有")

    def test_unchanged_turn_that_reported_blocked_says_so(self):
        adapter = SessionScript(lambda cwd: write_result(cwd, BLOCKED) and None)
        cloud = ControlCloud([session_job("first", required_base_commit=self.v)])
        self.assertEqual(self.agent(cloud, adapter).run_once(), "job first → failed")
        first = self.terminal(cloud, "first")
        self.assert_refused(first)
        self.assertEqual(first["message"], inheritance.UNCHANGED_BLOCKED % short(self.v))
        self.assertEqual(first["provider_session_id"], "native-thread")  # the session can still take a rework turn
        sent = json.dumps(self.events(cloud, "first"), ensure_ascii=False)
        for text in (BLOCKED_SUMMARY, "run the frontend tests", "example.invalid"):
            self.assertNotIn(text, sent)
        self.assert_no_proof_anywhere(cloud, "first")


if __name__ == "__main__":
    unittest.main()
