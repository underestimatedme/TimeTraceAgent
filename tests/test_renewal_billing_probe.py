"""Lease renewal while the host is under heavy pressure (2026-12-04 incident).

Every renewal of a running job re-checks the subscription login with a fresh `claude auth status`. On a 16 GB
runner with ~9 GB in the memory compressor each fresh probe needed more than STATUS_TIMEOUT_SECONDS; it was
killed at 20 s, the renewal was held without being sent, and after three such attempts the 90 s lease ran out
and the run was stopped as `billing_unverified`, with no reason or timing in the log.

These tests drive the real Agent and the real `verify_claude` against a fake CLI subprocess that answers
"logged in" but slowly once the AI process has started, on a scaled-down lease.
"""
import json
import os
import shlex
import sys
import tempfile
import threading
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from timetrace import billing
from timetrace.agent import Agent
from timetrace.db import Database
from timetrace.models import RunResult
from tests.test_agent import FakeCloud, init_repo

FAKE_CLI = Path(__file__).with_name("fake_claude_auth_status.py")

# Scaled from production (lease 90 s, hold margin 15 s, status timeout 20 s, observed probe > 20 s).
LEASE = 6.5
MARGIN = 1.0
STATUS_TIMEOUT = 1.0  # well above a cold start of the fake CLI on a loaded test host
SLOW_PROBE = 1.6
HEARTBEAT = 0.3
RUN = 7.5  # longer than one lease: the run lives only if renewals succeed


def lease_at(seconds):
    return datetime.fromtimestamp(time.time() + seconds, timezone.utc).isoformat()


class ShortLeaseCloud(FakeCloud):
    def __init__(self):
        super().__init__()
        self.renewals = 0

    def claim(self, token):
        claim = super().claim(token)
        claim["job"]["tool_profile_id"], claim["job"]["provider"] = "claude-default", "claude"
        claim["lease_expires_at"] = lease_at(LEASE)
        return claim

    def renew(self, token, attempt_id, epoch):
        self.renewals += 1
        return {"lease_expires_at": lease_at(LEASE)}


class PressureRenewalTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        home = Path(tmp.name)
        repo = home / "repo"
        init_repo(repo)
        self.db = Database(home / "timetrace.db")
        self.db.upsert_workspace("ws1", "repo", str(repo), "main")
        self.cloud = ShortLeaseCloud()
        self.slow_flag = home / "host-under-pressure"
        self.calls = home / "probe-calls"
        self.scenario = home / "scenario.json"
        cli = home / "claude"
        cli.write_text("#!/bin/sh\nexec %s -I %s %s \"$@\"\n" % (
            shlex.quote(sys.executable), shlex.quote(str(FAKE_CLI)), shlex.quote(str(self.scenario))))
        cli.chmod(0o755)
        # The real verifier, isolated: no billing variables, no settings file, the fake CLI.
        cfg = {"bin": str(cli)}
        self.verifier = billing.BillingVerifier(lambda now: billing.verify_claude(
            cfg, env={}, settings_path=str(home / "no-settings.json"), now=now))
        self.logs = []
        self.cancelled = []
        self.renewals_at_pressure = None
        test = self

        class Claude:
            name = "claude"
            billing = self.verifier

            def capabilities(self):
                return {"can_record": True, "can_read_quota": False, "can_dispatch": True, "can_resume": True,
                        "can_enforce_zero_spend": self.billing.verdict().verified}

            def start(self, prompt, cwd, session_id, log_file, cancel_event=None):
                # The host comes under pressure once the AI process runs.
                test.renewals_at_pressure = test.cloud.renewals
                test.slow_flag.touch()
                if cancel_event is not None and cancel_event.wait(RUN):
                    test.cancelled.append(True)
                    return RunResult(exit_code=-9, error="killed")
                return RunResult(exit_code=0, ok=True, output="finished", session_id=session_id)

        self.agent = Agent(self.db, self.cloud, {"claude": Claude()}, home, lambda: "token",
                           prepare_workspace=lambda repo, task_id, home, base: (repo, "branch"),
                           heartbeat_interval=HEARTBEAT, log=self.logs.append)

    def write_scenario(self, delay):
        self.scenario.write_text(json.dumps({"slow_flag": str(self.slow_flag), "calls": str(self.calls),
                                             "delay": delay}))

    def probes(self):
        return len(self.calls.read_text().splitlines()) if self.calls.exists() else 0

    def run_job(self):
        with patch("timetrace.billing.STATUS_TIMEOUT_SECONDS", STATUS_TIMEOUT), \
                patch("timetrace.agent.RENEW_HOLD_MARGIN_SECONDS", MARGIN), \
                patch("timetrace.agent.SLOW_RENEW_LOG_SECONDS", SLOW_PROBE * .75):
            return self.agent.run_once()

    def test_slow_but_successful_login_check_keeps_the_lease(self):
        self.write_scenario(SLOW_PROBE)
        outcome = self.run_job()
        self.assertEqual(outcome, "job j1 → awaiting_review", self.logs)
        self.assertEqual(self.cancelled, [])
        in_run = self.cloud.renewals - self.renewals_at_pressure
        self.assertGreaterEqual(in_run, 1, "the run outlived its first lease only through renewals")
        # Nothing was cached: every renewal was sent only after a fresh probe answered (one before, one after it).
        self.assertGreaterEqual(self.probes(), 2 * in_run)
        slow = [line for line in self.logs if "billing check" in line]
        self.assertTrue(slow, self.logs)
        self.assertRegex(slow[0], r"renewal took \d+\.\ds; billing check verified after \d+\.\ds$")

    def test_check_that_cannot_answer_in_the_lease_still_stops_the_run_and_says_why(self):
        self.write_scenario(60.0)  # hangs: never answers within what the lease can afford
        started = time.monotonic()
        outcome = self.run_job()
        self.assertIsNotNone(self.renewals_at_pressure, "the run started: the login was verified before the spawn")
        self.assertIn("billing_unverified", outcome)
        self.assertEqual(self.cancelled, [True])
        self.assertLess(time.monotonic() - started, LEASE + 3, "stopped when the lease ran out, not after the probe")
        # No renewal was sent while the login could not be verified.
        self.assertEqual(self.cloud.renewals, self.renewals_at_pressure)
        stop = [line for line in self.logs if "stopping the run: billing_unverified" in line]
        self.assertTrue(stop, self.logs)
        self.assertRegex(stop[0], r"billing check auth_status_unavailable:TimeoutExpired after \d+\.\ds; "
                                  r"renewal attempt \d+\.\ds$")


class ProbeBudgetTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.settings = os.path.join(self.tmp.name, "settings.json")

    def verify(self, run):
        return billing.verify_claude({"bin": "claude"}, run=run, env={}, settings_path=self.settings, now=1.0)

    def test_default_wait_is_the_status_timeout(self):
        self.assertEqual(billing.status_timeout(), billing.STATUS_TIMEOUT_SECONDS)
        with billing.probe_budget(None):
            self.assertEqual(billing.status_timeout(), billing.STATUS_TIMEOUT_SECONDS)

    def test_budget_lengthens_but_never_shortens_and_is_capped(self):
        with billing.probe_budget(45.0):
            self.assertEqual(billing.status_timeout(), 45.0)
            with billing.probe_budget(2.0):
                self.assertEqual(billing.status_timeout(), billing.STATUS_TIMEOUT_SECONDS)
            self.assertEqual(billing.status_timeout(), 45.0)
        with billing.probe_budget(10_000.0):
            self.assertEqual(billing.status_timeout(), billing.STATUS_TIMEOUT_MAX_SECONDS)
        self.assertEqual(billing.status_timeout(), billing.STATUS_TIMEOUT_SECONDS)

    def test_probe_is_given_the_budget_and_its_time_is_recorded(self):
        seen = []

        def run(cmd, timeout):
            seen.append(timeout)
            time.sleep(.05)
            return 0, json.dumps({"loggedIn": True, "authMethod": "claude.ai", "apiProvider": "firstParty",
                                  "subscriptionType": "max"})
        with billing.probe_budget(33.0):
            verdict = self.verify(run)
        self.assertEqual(seen, [33.0])
        self.assertTrue(verdict.verified)
        self.assertGreaterEqual(verdict.probe_seconds, .05)

    def test_failed_probe_keeps_its_reason_and_time(self):
        def run(cmd, timeout):
            raise billing.subprocess.TimeoutExpired(cmd, timeout)
        verdict = self.verify(run)
        self.assertFalse(verdict.verified)
        self.assertEqual(verdict.reason, "auth_status_unavailable:TimeoutExpired")
        self.assertIsNotNone(verdict.probe_seconds)

    def test_no_probe_no_probe_time(self):
        verdict = billing.verify_claude({"bin": "claude"}, run=lambda c, t: self.fail("must not probe"),
                                        env={"ANTHROPIC_API_KEY": "k"}, settings_path=self.settings, now=1.0)
        self.assertEqual(verdict.reason, "api_key_fallback_in_env:ANTHROPIC_API_KEY")
        self.assertIsNone(verdict.probe_seconds)

    def test_codex_probe_time_is_recorded(self):
        verdict = billing.verify_codex({"bin": "codex"}, run=lambda c, t: (0, "Logged in using ChatGPT"), env={},
                                       auth_path=os.path.join(self.tmp.name, "auth.json"), now=1.0)
        self.assertTrue(verdict.verified)
        self.assertIsNotNone(verdict.probe_seconds)

    def test_last_never_probes(self):
        checks = []
        verifier = billing.BillingVerifier(lambda now: checks.append(now) or billing.BillingVerdict(
            "claude", True, "", "claude.ai/max", now))
        self.assertIsNone(verifier.last())
        verifier.verdict(force=True)
        self.assertEqual(len(checks), 1)
        self.assertTrue(verifier.last().verified)
        self.assertEqual(len(checks), 1)

    def test_budget_is_per_thread(self):
        other = []
        with billing.probe_budget(45.0):
            t = threading.Thread(target=lambda: other.append(billing.status_timeout()))
            t.start()
            t.join()
        self.assertEqual(other, [billing.STATUS_TIMEOUT_SECONDS])


if __name__ == "__main__":
    unittest.main()
