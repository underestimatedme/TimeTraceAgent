"""Claude Code may exit 143 (128 + SIGTERM) after the supervisor's own SIGTERM. Only then is it a signalled stop."""
import json
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from tests.test_agent import Adapter, FakeCloud, init_repo
from timetrace.agent import Agent
from timetrace.db import Database
from timetrace.models import RunResult
from timetrace.adapters.claude import ClaudeAdapter
from timetrace.process import run_streaming
from timetrace.run_facts import Commands

SID = "11111111-1111-4111-8111-111111111111"
INIT = json.dumps({"type": "system", "subtype": "init", "session_id": SID})
WRITE = json.dumps({"type": "assistant", "session_id": SID, "message": {"content": [
    {"type": "tool_use", "id": "t1", "name": "Write", "input": {"file_path": "a"}}]}})
# A tool that turns SIGTERM into a plain exit status 143, as Claude Code 2.1.x does.
TERM_143 = ("import signal,sys,time\n"
            "signal.signal(signal.SIGTERM, lambda *a: sys.exit(143))\n"
            "print(%r,flush=True);print(%r,flush=True);time.sleep(30)" % (INIT, WRITE))
SELF_143 = "print(%r,flush=True);print(%r,flush=True);raise SystemExit(143)" % (INIT, WRITE)


def event(term=False):
    ev = threading.Event()
    ev.git_stopped = False
    ev.git_term_143 = False
    return ev


def cancel_soon(ev):
    timer = threading.Timer(1.0, ev.set)
    timer.start()
    return timer


class ClaudeExit143Test(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.log = str(self.dir / "run.log")

    def run_adapter(self, script, cancel=True, ev=None):
        ev = ev or event()
        timer = cancel_soon(ev) if cancel else None
        try:
            result = ClaudeAdapter({})._run([sys.executable, "-c", script], str(self.dir), self.log, SID, ev)
        finally:
            if timer:
                timer.cancel()
        return result, ev

    def test_own_sigterm_exit_143_is_editor_only(self):
        result, ev = self.run_adapter(TERM_143)
        self.assertEqual(result.exit_code, 143)
        self.assertTrue(ev.git_term_143)
        self.assertTrue(result.editor_only)
        self.assertFalse(result.ok)

    def test_independent_exit_143_proves_nothing(self):
        result, ev = self.run_adapter(SELF_143, cancel=False)
        self.assertEqual(result.exit_code, 143)
        self.assertFalse(ev.git_term_143)
        self.assertFalse(result.editor_only)

    def test_unconfirmed_group_is_not_confirmed(self):
        with patch("timetrace.process._group_emptied", return_value=False):
            result, ev = self.run_adapter(TERM_143)
        self.assertEqual(result.exit_code, 143)
        self.assertFalse(ev.git_term_143)
        self.assertFalse(result.editor_only)

    def test_no_supervisor_flag_means_no_editor_only(self):
        result = ClaudeAdapter._result(143, [INIT, WRITE], SID, _Tokens(), _commands(), None)
        self.assertFalse(result.editor_only)
        plain = threading.Event()  # no git_term_143 attribute at all
        result = ClaudeAdapter._result(143, [INIT, WRITE], SID, _Tokens(), _commands(), plain)
        self.assertFalse(result.editor_only)

    def test_confirmed_143_still_needs_the_stream_evidence(self):
        ev = event()
        ev.git_term_143 = True
        # session not echoed by the tool
        self.assertFalse(ClaudeAdapter._result(143, [WRITE.replace(SID, "")], SID, _Tokens(), _commands(), ev).editor_only)
        # a different session
        self.assertFalse(ClaudeAdapter._result(143, [INIT.replace(SID, "other")], SID, _Tokens(), _commands(), ev).editor_only)
        # an action beyond the editor tools
        commands = _commands()
        commands.add({"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "Bash", "input": {}}]}})
        self.assertFalse(ClaudeAdapter._result(143, [INIT], SID, _Tokens(), commands, ev).editor_only)
        # a final result message is a terminal state
        commands = _commands()
        commands.add({"type": "result"})
        self.assertFalse(ClaudeAdapter._result(143, [INIT], SID, _Tokens(), commands, ev).editor_only)

    def test_other_exit_codes_are_never_signalled(self):
        ev = event()
        ev.git_term_143 = True
        for code in (1, 137, 142, 144):
            self.assertFalse(ClaudeAdapter._result(code, [INIT, WRITE], SID, _Tokens(), _commands(), ev).editor_only)

    def test_negative_signal_still_works(self):
        result = ClaudeAdapter._result(-15, [INIT, WRITE], SID, _Tokens(), _commands(), None)
        self.assertTrue(result.editor_only)

    def test_supervisor_without_flag_attribute_is_untouched(self):
        ev = threading.Event()
        timer = cancel_soon(ev)
        self.addCleanup(timer.cancel)
        code, _ = run_streaming([sys.executable, "-c", TERM_143], str(self.dir), self.log, cancel_event=ev)
        self.assertEqual(code, 143)
        self.assertFalse(hasattr(ev, "git_term_143"))


class ClaudeExit143RunOnceTest(unittest.TestCase):
    """Agent.run_once saves a git resume offer after Claude's own-SIGTERM exit 143."""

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
        self.claim["job"].update(kind="task", plan_id="p1", provider="claude")
        self.offers, self.calls, self.script = [], [], None
        test = self

        def claim(token, git_resume=None):
            test.offers.append(git_resume)
            return dict(test.claim)

        class Writer(Adapter):
            def start(self, prompt, cwd, session_id, log_file, cancel_event=None):
                test.calls.append("start")
                test.file = Path(cwd) / "partial"
                return ClaudeAdapter({})._run([sys.executable, "-c", test.script], cwd, log_file, SID, cancel_event)

            def resume(self, prompt, cwd, session_id, log_file, cancel_event=None):
                test.assertEqual(session_id, SID)
                test.calls.append("resume")
                return RunResult(ok=True, output="done", session_id=session_id)

        self.cloud.claim = claim
        self.agent = Agent(self.db, self.cloud, {"claude": Writer()}, home, lambda: "token", heartbeat_interval=.03)

    def interrupt(self, script):
        self.script = ("import signal,sys,time\n"
                       "signal.signal(signal.SIGTERM, lambda *a: sys.exit(143))\n"
                       "print(%r,flush=True);print(%r,flush=True);open('partial','x').write('first');time.sleep(30)"
                       % (INIT, WRITE)) if script is None else script

        def expire(*args):
            if hasattr(self, "file") and self.file.exists() and self.file.stat().st_size:
                return time.time() - 1, "lease_expired"
            return time.time() + 60, ""
        with patch.object(self.agent, "_renew_running", side_effect=expire):
            self.assertIn("fenced", self.agent.run_once())

    def test_own_sigterm_143_produces_git_resume_offer(self):
        self.interrupt(None)
        self.assertEqual(self.calls, ["start"])
        offers = self.db.git_resume_offers()
        self.assertEqual(offers, [{"job_id": "j1", "attempt_id": "a1"}])
        self.claim.update(attempt_id="a2", lease_epoch=2, git_resume_attempt_id="a1")
        self.assertIn("awaiting_review", self.agent.run_once())
        self.assertEqual(self.offers[-1], [{"job_id": "j1", "attempt_id": "a1"}])
        self.assertEqual(self.calls, ["start", "resume"])

    def test_unconfirmed_group_offers_nothing(self):
        with patch("timetrace.process._group_emptied", return_value=False):
            self.interrupt(None)
        self.assertEqual(self.db.git_resume_offers(), [])

    def test_other_provider_143_offers_nothing(self):
        self.claim["job"]["provider"] = "codex"
        self.agent.adapters["codex"] = self.agent.adapters["claude"]
        self.interrupt(None)
        self.assertEqual(self.db.git_resume_offers(), [])


def _Tokens():
    from timetrace import usage
    return usage.ClaudeTokens()


def _commands():
    commands = Commands("claude")
    commands.add(json.loads(WRITE))
    return commands


if __name__ == "__main__":
    unittest.main()
