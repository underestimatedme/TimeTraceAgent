import json
import sys
import threading
import unittest
from unittest.mock import patch

from timetrace.adapters import codex
from timetrace.remote_control import RunControl
from tests.test_remote_jobs import Adapter, Base, ControlCloud


def error(message):
    return {"type": "error", "message": message}


def lines(*events):
    return [json.dumps(event) for event in events]


CAPACITY = "Reconnecting... 2/5 (Selected model is at capacity. Please try a different model.)"
NEUTRAL = "Reconnecting... 3/5 (transport disconnected; private detail /private/job)"
DONE = {"type": "turn.completed"}


class ReconnectResultTest(unittest.TestCase):
    def test_retry_does_not_decide_the_terminal_outcome(self):
        for event in [error(CAPACITY), error(NEUTRAL), error("Reconnecting... 1/5")]:
            with self.subTest(event=event):
                recovered = codex.parse_exec(lines(event, DONE))
                self.assertTrue(recovered.ok)
                self.assertFalse(recovered.error)
                self.assertFalse(codex.parse_exec(lines(event)).ok)
                failed = codex.parse_exec(lines(event, {"type": "turn.failed", "error": {"message": "failed"}}))
                self.assertFalse(failed.ok)
                self.assertEqual(failed.error, "failed")

        self.assertFalse(codex.parse_exec(lines(error("unknown error"), DONE)).ok)


class ReconnectDeliveryTest(Base):
    def test_subprocess_waits_for_live_delivery_then_recovers(self):
        received = self.d / "received"
        tool = self.d / "fake-codex"
        tool.write_text(
            f"#!{sys.executable}\n"
            "import pathlib, sys, time\n"
            "if 'exec' not in sys.argv[1:]: raise SystemExit(1)\n"
            f"print({json.dumps(error(CAPACITY))!r}, flush=True)\n"
            "deadline = time.monotonic() + 5\n"
            f"while not pathlib.Path({str(received)!r}).exists():\n"
            "    if time.monotonic() > deadline: raise SystemExit(1)\n"
            "    time.sleep(.02)\n"
            f"print({json.dumps(DONE)!r}, flush=True)\n"
        )
        tool.chmod(0o700)

        class Cloud(ControlCloud):
            def append_events(self, token, job_id, attempt_id, epoch, events):
                super().append_events(token, job_id, attempt_id, epoch, events)
                if any("重新连接" in e.get("message", "") for e in events):
                    received.touch()

        adapter = codex.CodexAdapter({"bin": str(tool)})
        cloud = Cloud([{"id": "j1", "plan_id": "p1"}])
        with patch.object(adapter, "capabilities", Adapter().capabilities):
            outcome = self.agent(cloud, adapter, upload_output_tail=False).run_once()
        self.assertEqual(outcome, "job j1 → awaiting_review")
        self.assertEqual([e["type"] for e in self.events(cloud)], ["running", "running", "completed"])

    def test_quick_retry_and_exit_keep_observation_order_when_uploaded_together(self):
        cloud = ControlCloud([{"id": "j1", "plan_id": "p1"}])
        adapter = codex.CodexAdapter({})
        agent = self.agent(cloud, adapter)
        draining_terminal = threading.Event()
        real_report = agent._report
        take_events = RunControl.take_events

        def report(claim, events, flush=True):
            if any(e["type"] == "failed" for e in events):
                draining_terminal.set()
            return real_report(claim, events, flush)

        def stream(cmd, cwd, log_file, *, on_line, **kwargs):
            output = lines(error(CAPACITY), DONE)
            for line in output:
                on_line(line)
            return 1, output

        with patch.object(adapter, "capabilities", Adapter().capabilities), patch.object(codex, "run_streaming", stream), \
                patch.object(agent, "_report", report), \
                patch.object(RunControl, "take_events", lambda c: take_events(c) if draining_terminal.is_set() else []):
            agent.run_once()
        events = self.events(cloud)
        self.assertEqual([e["type"] for e in events], ["running", "running", "failed"])
        self.assert_contiguous(events)
        times = [e["observed_at"] for e in events]
        self.assertEqual(times, sorted(times))

    def test_only_bounded_distinct_progress_arrives_before_completion(self):
        received = threading.Event()
        class Cloud(ControlCloud):
            def append_events(self, token, job_id, attempt_id, epoch, events):
                super().append_events(token, job_id, attempt_id, epoch, events)
                if any("重新连接" in event.get("message", "") for event in events):
                    received.set()

        cloud = Cloud([{"id": "j1", "plan_id": "p1"}])
        adapter = codex.CodexAdapter({})
        progress_while_running = []
        def stream(cmd, cwd, log_file, *, on_line, **kwargs):
            for line in lines(
                {"type": "item.completed", "item": {"type": "agent_message", "text": CAPACITY}},
                {"type": "item.completed", "item": {"type": "command_execution", "aggregated_output": CAPACITY}},
                error("private " + CAPACITY), error("Reconnecting... 6/5"),
                error("Reconnecting... 2/9999999999999"), error(CAPACITY), error(CAPACITY),
                error(NEUTRAL), error("Reconnecting... 4/5 (does not say Selected model is at capacity.)"),
                *(error("Reconnecting... %s/20" % n) for n in range(1, 21))
            ):
                on_line(line)
            progress_while_running.append(received.wait(2))
            return 0, lines(error(CAPACITY), DONE)

        with patch.object(adapter, "capabilities", Adapter().capabilities), patch.object(codex, "run_streaming", stream):
            outcome = self.agent(cloud, adapter, upload_output_tail=False).run_once()
        self.assertEqual(progress_while_running, [True])
        self.assertEqual(outcome, "job j1 → awaiting_review")
        events = self.events(cloud)
        self.assert_contiguous(events)
        self.assertEqual(events[0]["message"], "started")
        self.assertEqual([e["type"] for e in events], ["running"] * 6 + ["completed"])
        self.assertEqual([e["message"] for e in events[1:-1]], [
            "Codex 正在重新连接上游服务（2/5），当前所选模型容量已满。",
            "Codex 正在重新连接上游服务（3/5）。",
            "Codex 正在重新连接上游服务（4/5）。",
            "Codex 正在重新连接上游服务（1/20）。",
            "Codex 正在重新连接上游服务（2/20）。",
        ])
        self.assertTrue(all("output_tail" not in e for e in events))
