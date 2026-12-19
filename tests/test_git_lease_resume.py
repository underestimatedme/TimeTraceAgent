import sys
import json
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from tests.test_agent import Adapter, FakeCloud, init_repo
from timetrace.agent import Agent
from timetrace.db import Database
from timetrace.models import RunResult
from timetrace.adapters.codex import CodexAdapter
from timetrace.run_facts import Commands


class GitLeaseResumeTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        home = Path(tmp.name)
        repo = home / "repo"
        init_repo(repo)
        self.db = Database(home / "timetrace.db")
        self.db.upsert_workspace("ws1", "repo", str(repo), "main")
        self.cloud = FakeCloud()
        self.claim = self.cloud.claim("token")
        self.claim["job"].update(kind="task", plan_id="p1")
        self.offers = []
        self.calls = []
        self.commands = 0
        self.session = True
        test = self

        def claim(token, git_resume=None):
            test.offers.append(git_resume)
            return dict(test.claim)

        class Writer(Adapter):
            def start(self, prompt, cwd, session_id, log_file, cancel_event=None):
                test.calls.append("start")
                test.file = Path(cwd) / "partial"
                messages = [{"type": "thread.started", "thread_id": "native-one"}] if test.session else []
                if test.commands:
                    messages.append({"type": "item.started", "item": {"type": "command_execution"}})
                script = ("import time;print(%r,flush=True);open('partial','x').write('first');time.sleep(20)"
                          % "\n".join(map(json.dumps, messages)))
                return CodexAdapter({})._run([sys.executable, "-c", script], cwd, log_file, cancel_event)

            def resume(self, prompt, cwd, session_id, log_file, cancel_event=None):
                test.assertEqual(session_id, "native-one")
                test.assertEqual((Path(cwd) / "partial").read_text(), "first")
                test.assertNotEqual(prompt, "do it")
                test.calls.append("resume")
                return RunResult(ok=True, output="done", session_id=session_id)

        self.cloud.claim = claim
        self.agent = Agent(self.db, self.cloud, {"codex": Writer()}, home, lambda: "token", heartbeat_interval=.03)

    def interrupt(self):
        def expire(*args):
            if hasattr(self, "file") and self.file.exists() and self.file.stat().st_size:
                return time.time() - 1, "lease_expired"
            return time.time() + 60, ""
        with patch.object(self.agent, "_renew_running", side_effect=expire):
            self.assertIn("fenced", self.agent.run_once())
        self.assertEqual(self.calls, ["start"])
        self.claim.update(attempt_id="a2", lease_epoch=2, git_resume_attempt_id="a1")

    def test_continue_once(self):
        self.interrupt()
        self.assertIn("awaiting_review", self.agent.run_once())
        self.assertEqual(self.offers, [None, [{"job_id": "j1", "attempt_id": "a1"}]])
        self.assertEqual(self.calls, ["start", "resume"])
        self.assertEqual(self.db.git_resume_offers(), [])

    def test_changes_block(self):
        self.interrupt()
        self.file.write_text("new work")
        self.assertIn("checkpoint", self.agent.run_once())
        self.assertEqual(self.calls, ["start"])

    def test_unconfirmed_stop(self):
        with patch("timetrace.process._group_emptied", return_value=False):
            self.interrupt()
        self.assertEqual(self.db.git_resume_offers(), [])
        self.agent.run_once()
        self.assertEqual(self.calls, ["start"])

    def test_shell_side_effect(self):
        self.commands = 1
        self.interrupt()
        self.assertEqual(self.db.git_resume_offers(), [])

    def test_wrong_attempt(self):
        self.interrupt()
        self.claim["git_resume_attempt_id"] = "different"
        self.agent.run_once()
        self.assertEqual(self.calls, ["start"])

    def test_no_offer_echo(self):
        self.interrupt()
        del self.claim["git_resume_attempt_id"]
        self.agent.run_once()
        self.assertEqual(self.calls, ["start"])

    def test_branch_switched_blocks_resume(self):
        # HEAD commit and file contents are unchanged, so only the branch check can catch this.
        self.interrupt()
        subprocess.run(["git", "-C", str(self.file.parent), "checkout", "-q", "-b", "elsewhere"], check=True)
        self.agent.run_once()
        self.assertEqual(self.calls, ["start"])

    def test_missing_session_offers_nothing(self):
        self.session = False
        self.interrupt()
        self.assertEqual(self.db.git_resume_offers(), [])
        self.agent.run_once()
        self.assertEqual(self.calls, ["start"])

    def test_changed_prompt_blocks_resume(self):
        self.interrupt()
        self.claim["job"]["prompt"] = self.claim["job"]["prompt"] + " and also delete things"
        self.agent.run_once()
        self.assertEqual(self.calls, ["start"])

    def test_background_or_external_tool_is_not_editor_only(self):
        for name in ("Bash", "Agent", "mcp__tool"):
            commands = Commands("claude")
            commands.add({"type": "assistant", "message": {"content": [
                {"type": "tool_use", "name": name, "input": {"run_in_background": True}}]}})
            self.assertFalse(commands.editor_only)
