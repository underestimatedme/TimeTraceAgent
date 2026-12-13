"""Lease renewal and the login check (0.6.19).

On 2026-12-04 two runs on a heavily loaded runner were stopped after their renewals were held as `billing_unverified`;
each held attempt took about 21-25 s, longer than STATUS_TIMEOUT_SECONDS. 0.6.18 logged no sub-reason, so that the
fresh status probe ran into its timeout there is inferred from those timings, not recorded.

These tests drive the real Agent and the real `verify_claude` against a fake CLI subprocess that answers "logged in"
but slowly once the AI process has started (the inferred pattern), on scaled-down leases. A lease-bounded probe may
wait longer than its default, never past the lease, and is not started once the lease has lapsed or the job is
cancelled; the log carries only fixed reason categories, exit statuses, exception names and durations.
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

# Scaled from production (lease 90 s, hold margin 15 s, status timeout 20 s, held attempts of ~21-25 s).
LEASE = 6.5
MARGIN = 1.0
STATUS_TIMEOUT = 1.0  # well above a cold start of the fake CLI on a loaded test host
SLOW_PROBE = 1.6
HEARTBEAT = 0.3
RUN = 7.5  # longer than one lease: the run lives only if renewals succeed
HANG = 30.0  # a probe that never answers within any lease below
SLACK = 1.5  # scheduling and process start-up on a loaded test host
# Stand-ins for whatever free text a tool could print; never real values.
PLACEHOLDER = "PLACEHOLDER-TOOL-TEXT\nsecond line"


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


class FakeCliAgent(unittest.TestCase):
    """A real Agent whose Claude adapter verifies its login with the real verify_claude against the fake CLI,
    isolated: no billing variables, no settings file."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = home = Path(tmp.name)
        repo = home / "repo"
        init_repo(repo)
        self.db = Database(home / "timetrace.db")
        self.addCleanup(self.db.close)
        self.db.upsert_workspace("ws1", "repo", str(repo), "main")
        self.cloud = ShortLeaseCloud()
        self.slow_flag = home / "host-under-pressure"
        self.calls = home / "probe-calls"
        self.scenario = home / "scenario.json"
        self.cli = home / "claude"
        self.cli.write_text("#!/bin/sh\nexec %s -I %s %s \"$@\"\n" % (
            shlex.quote(sys.executable), shlex.quote(str(FAKE_CLI)), shlex.quote(str(self.scenario))))
        self.cli.chmod(0o755)
        self.write_scenario(0)
        self.logs = []
        self.cancelled = []
        self.renewals_at_pressure = None
        self.capability_delay = 0.0
        self.adapter = self.claude_adapter({})
        self.agent = self.make_agent()

    def claude_adapter(self, env):
        cfg = {"bin": str(self.cli)}
        verifier = billing.BillingVerifier(lambda now: billing.verify_claude(
            cfg, env=env, settings_path=str(self.home / "no-settings.json"), now=now))
        test = self

        class Claude:
            name = "claude"
            billing = verifier

            def capabilities(self):
                time.sleep(test.capability_delay)
                return {"can_record": True, "can_read_quota": False, "can_dispatch": True, "can_resume": True,
                        "can_interact": True, "can_enforce_zero_spend": self.billing.verdict().verified}

            def start(self, prompt, cwd, session_id, log_file, cancel_event=None):
                # The host comes under pressure once the AI process runs.
                test.renewals_at_pressure = test.cloud.renewals
                test.slow_flag.touch()
                if cancel_event is not None and cancel_event.wait(RUN):
                    test.cancelled.append(True)
                    return RunResult(exit_code=-9, error="killed")
                return RunResult(exit_code=0, ok=True, output="finished", session_id=session_id)

        return Claude()

    def make_agent(self, adapter=None, **options):
        return Agent(self.db, self.cloud, {"claude": adapter or self.adapter}, self.home, lambda: "token",
                     prepare_workspace=lambda repo, task_id, home, base: (repo, "branch"),
                     heartbeat_interval=HEARTBEAT, log=self.logs.append, **options)

    def write_scenario(self, delay, status=None):
        self.scenario.write_text(json.dumps({"slow_flag": str(self.slow_flag), "calls": str(self.calls),
                                             "delay": delay, "status": status}))

    def hang(self):
        self.write_scenario(HANG)
        self.slow_flag.touch()

    def probes(self):
        return len(self.calls.read_text().splitlines()) if self.calls.exists() else 0

    @staticmethod
    def job(**fields):
        return dict({"id": "j1", "provider": "claude", "tool_profile_id": "claude-default"}, **fields)


class PressureRenewalTest(FakeCliAgent):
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

    def test_a_hung_check_after_a_recent_answer_keeps_the_run_and_says_so(self):
        # 2026-12-11: the login was verified before the spawn; under memory pressure the status command then hung.
        # The verified answer stands in for timeouts (billing.reuse_recent_answer), so renewals still go out.
        self.write_scenario(60.0)
        outcome = self.run_job()
        self.assertEqual(outcome, "job j1 → awaiting_review", self.logs)
        self.assertEqual(self.cancelled, [])
        self.assertGreaterEqual(self.cloud.renewals - self.renewals_at_pressure, 1, self.logs)
        reused = [line for line in self.logs if "billing check verified by reusing the answer from" in line]
        self.assertTrue(reused, self.logs)
        self.assertRegex(reused[0], r"renewal took \d+\.\ds; billing check verified by reusing the answer from \d+s "
                                    r"earlier \(status timed out after \d+\.\ds\)$")
        self.assertFalse([line for line in self.logs if "stopping the run" in line], self.logs)

    def test_check_that_cannot_answer_in_the_lease_still_stops_the_run_and_says_why(self):
        self.write_scenario(60.0)  # hangs: never answers within what the lease can afford
        started = time.monotonic()
        with patch("timetrace.billing.VERIFIED_REUSE_SECONDS", 0.0):  # no earlier answer may stand in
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


class LeaseBoundedGateTest(FakeCliAgent):
    """The production margin (15 s) and status timeout (20 s), unpatched: larger than every lease here."""

    def gate(self, deadline, job=None, agent=None):
        started = time.monotonic()
        reason = (agent or self.agent)._gate(self.adapter, job or self.job(), deadline)
        return reason, time.monotonic() - started

    def test_a_probe_that_hangs_is_stopped_when_a_short_lease_ends(self):
        self.hang()
        # Count the actual launches at the parent. A heavily loaded Mac may
        # stop the child before Python in the CLI fixture reaches its log.
        with patch.object(billing.subprocess, "run", wraps=billing.subprocess.run) as launched:
            reason, took = self.gate(time.time() + 1.0)
        self.assertEqual(reason, "lease_expired")
        self.assertLess(took, 1.0 + SLACK, "waited past the lease for the probe")
        launched.assert_called_once()
        self.assertEqual(launched.call_args.args[0], [str(self.cli), "auth", "status"])
        self.assertEqual(self.adapter.billing.last().reason, "auth_status_unavailable:TimeoutExpired")

    def test_a_fresh_lease_with_seconds_left_still_passes_a_quick_check(self):
        reason, _ = self.gate(time.time() + 3.0)
        self.assertEqual(reason, "")
        self.assertEqual(self.probes(), 1)
        self.assertTrue(self.adapter.billing.last().verified)

    def test_a_lapsed_lease_or_a_cancel_blocks_at_once_without_a_probe(self):
        self.hang()
        self.assertEqual(self.gate(time.time() - 1.0)[0], "lease_expired")
        for job in (self.job(desired_action="cancel"), self.job(status="cancelled")):
            reason, took = self.gate(time.time() + 60.0, job)
            self.assertEqual(reason, "cancelled")
            self.assertLess(took, SLACK)
        self.assertEqual(self.probes(), 0)
        self.assertIsNone(self.adapter.billing.last())

    def test_a_lease_that_lapses_during_the_routing_read_starts_no_probe(self):
        with patch("timetrace.routing.problem", lambda adapter, job: time.sleep(.5) or ""):
            reason, _ = self.gate(time.time() + .2)
        self.assertEqual(reason, "lease_expired")
        self.assertEqual(self.probes(), 0)

    def test_a_lease_that_lapses_during_the_capability_read_does_not_pass(self):
        agent = self.make_agent(zero_spend_verified=lambda adapter, job: True)
        self.capability_delay = .6
        reason, _ = self.gate(time.time() + .3, agent=agent)
        self.assertEqual(reason, "lease_expired")


class FakeControl:
    def __init__(self):
        self.cancel_event = threading.Event()
        self.interrupted = False
        self.authorized = []
        self.applied = []

    def authorize_provider_input(self, deadline):
        self.authorized.append(deadline)

    def apply_lease(self, lease, hold_input=False):
        self.applied.append(lease)


class SessionPostRenewalTest(FakeCliAgent):
    """A work session keeps authority only while it is continuous: until the check after a renewal passes, it ends
    with the old lease, however long the new one is."""

    def renew(self, old_left, lease=None):
        job = self.job(work_session_id="ws-session")
        claim = {"job": job, "attempt_id": "a1", "lease_epoch": 1}
        control = FakeControl()
        deadline = time.time() + old_left
        started = time.monotonic()
        renewed, reason = self.agent._renew_work_session(
            claim, deadline, lambda at: self.agent._gate(self.adapter, job, at), control,
            lease or {"lease_expires_at": lease_at(90)})
        return deadline, renewed, reason, control, time.monotonic() - started

    def test_the_check_after_a_renewal_cannot_outlast_the_old_lease(self):
        self.hang()
        deadline, renewed, reason, control, took = self.renew(1.0)
        self.assertEqual(reason, "lease_expired")
        self.assertEqual(renewed, deadline, "no authority past the old lease")
        self.assertEqual(control.authorized, [0])
        self.assertEqual(control.applied, [])
        self.assertLess(took, 1.0 + SLACK, "waited past the old lease for the probe")

    def test_a_quick_check_with_seconds_left_on_the_old_lease_continues(self):
        deadline, renewed, reason, control, _ = self.renew(3.0)
        self.assertEqual(reason, "")
        self.assertGreater(renewed, deadline + 60)
        self.assertEqual(control.authorized, [renewed])
        self.assertEqual(self.probes(), 1)

    def test_a_lapsed_old_lease_is_not_recovered_and_runs_no_probe(self):
        deadline, renewed, reason, control, _ = self.renew(-.5)
        self.assertEqual(reason, "lease_expired")
        self.assertEqual(renewed, deadline)
        self.assertEqual(control.authorized, [0])
        self.assertEqual(self.probes(), 0)

    def test_a_cancel_in_the_renewal_stops_without_a_probe(self):
        self.hang()
        _, _, reason, control, took = self.renew(60.0, {"lease_expires_at": lease_at(90), "desired_action": "cancel"})
        self.assertEqual(reason, "cancelled")
        self.assertEqual(control.authorized, [0])
        self.assertLess(took, SLACK)
        self.assertEqual(self.probes(), 0)


class RenewalLogNoteTest(FakeCliAgent):
    """What a held renewal writes about the login check: fixed categories, exit statuses, exception names and
    seconds; never the tool's output."""

    def held_line(self, agent=None, adapter=None):
        claim = {"job": self.job(), "attempt_id": "a1", "lease_epoch": 1}
        renewed, reason = (agent or self.agent)._renew_running(claim, adapter or self.adapter, time.time() + 60, None)
        self.assertEqual(reason, "")
        held = [line for line in self.logs if "renewal held (billing_unverified)" in line]
        self.assertEqual(len(held), 1, self.logs)
        self.assertNotIn("PLACEHOLDER", held[0])
        self.assertNotIn("\n", held[0])
        return held[0]

    def test_an_auth_method_the_tool_printed_is_not_logged(self):
        self.write_scenario(0, {"loggedIn": True, "authMethod": PLACEHOLDER, "apiProvider": "firstParty",
                                "subscriptionType": "max"})
        self.assertRegex(self.held_line(), r"; billing check auth_method_not_subscription after \d+\.\ds; "
                                           r"renewal attempt \d+\.\ds$")
        self.assertIn(PLACEHOLDER, self.adapter.billing.last().reason, "the verdict itself keeps its detail")

    def test_an_api_provider_the_tool_printed_is_not_logged(self):
        self.write_scenario(0, {"loggedIn": True, "authMethod": "claude.ai", "apiProvider": PLACEHOLDER,
                                "subscriptionType": "max"})
        self.assertRegex(self.held_line(), r"; billing check api_provider_not_first_party after \d+\.\ds; ")

    def test_a_check_that_stopped_before_the_probe_still_names_its_category(self):
        adapter = self.claude_adapter({"ANTHROPIC_API_KEY": "PLACEHOLDER-NOT-A-KEY"})
        line = self.held_line(self.make_agent(adapter), adapter)
        self.assertRegex(line, r"; billing check api_key_fallback_in_env:ANTHROPIC_API_KEY; renewal attempt \d+\.\ds$")
        self.assertEqual(self.probes(), 0)

    def test_no_check_in_this_attempt_is_said_and_an_older_verdict_is_not_reused(self):
        self.adapter.billing.verdict(force=True)
        self.assertTrue(self.adapter.billing.last().verified)
        agent = self.make_agent(zero_spend_verified=lambda adapter, job: False)
        self.assertRegex(self.held_line(agent), r"; billing check not_run; renewal attempt \d+\.\ds$")


class ProbeBudgetTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.settings = os.path.join(self.tmp.name, "settings.json")

    def verify(self, run):
        return billing.verify_claude({"bin": "claude"}, run=run, env={}, settings_path=self.settings, now=1.0)

    def timeout_with(self, left, reserve=15.0):
        with billing.probe_budget(time.time() + left, reserve):
            return billing.status_timeout()

    def test_default_wait_is_the_status_timeout(self):
        self.assertEqual(billing.status_timeout(), billing.STATUS_TIMEOUT_SECONDS)
        with billing.probe_budget(None):
            self.assertEqual(billing.status_timeout(), billing.STATUS_TIMEOUT_SECONDS)

    def test_a_lease_lengthens_the_wait_by_what_it_affords_up_to_the_cap(self):
        self.assertAlmostEqual(self.timeout_with(50.0), 35.0, delta=.5)
        self.assertEqual(self.timeout_with(30.0), billing.STATUS_TIMEOUT_SECONDS)
        self.assertEqual(self.timeout_with(10_000.0), billing.STATUS_TIMEOUT_MAX_SECONDS)
        self.assertEqual(billing.status_timeout(), billing.STATUS_TIMEOUT_SECONDS)

    def test_the_wait_never_goes_past_the_lease(self):
        # A hold margin larger than the lease itself: the probe gets the lease time actually left, no more.
        # Fixed clock and dyadic times, so deadline and time left are exact floats. With the wall clock, `now + .2`
        # near the current epoch rounds by up to half an ulp (~1.2e-7 s) and `left` once read 0.20000004768371582.
        now = 1_790_000_000.0
        for left in (18.0, 2.0, .25):
            with self.subTest(left=left):
                deadline = now + left
                self.assertEqual(deadline - now, left)
                with patch("timetrace.billing.time.time", return_value=now), billing.probe_budget(deadline, 15.0):
                    timeout = billing.status_timeout()
                self.assertLessEqual(timeout, left)
                self.assertEqual(timeout, left)

    def test_no_lease_time_left_starts_no_probe(self):
        for left in (0.0, -5.0):
            with billing.probe_budget(time.time() + left, 15.0):
                claude = self.verify(lambda cmd, timeout: self.fail("must not probe"))
                codex = billing.verify_codex({"bin": "codex"}, run=lambda cmd, timeout: self.fail("must not probe"),
                                             env={}, auth_path=os.path.join(self.tmp.name, "auth.json"), now=1.0)
            for verdict in (claude, codex):
                self.assertFalse(verdict.verified)
                self.assertEqual(verdict.reason, billing.NO_LEASE_TIME)
                self.assertIsNone(verdict.probe_seconds)

    def test_probe_is_given_the_budget_and_its_time_is_recorded(self):
        seen = []

        def run(cmd, timeout):
            seen.append(timeout)
            time.sleep(.05)
            return 0, json.dumps({"loggedIn": True, "authMethod": "claude.ai", "apiProvider": "firstParty",
                                  "subscriptionType": "max"})
        with billing.probe_budget(time.time() + 48.0, 15.0):
            verdict = self.verify(run)
        self.assertEqual(len(seen), 1)
        self.assertAlmostEqual(seen[0], 33.0, delta=.5)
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
        with billing.probe_budget(time.time() + 100.0, 15.0):
            t = threading.Thread(target=lambda: other.append(billing.status_timeout()))
            t.start()
            t.join()
        self.assertEqual(other, [billing.STATUS_TIMEOUT_SECONDS])


class LogSummaryTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.settings = os.path.join(self.tmp.name, "settings.json")

    def claude(self, status, code=0):
        return billing.verify_claude({"bin": "claude"}, run=lambda c, t: (code, json.dumps(status)), env={},
                                     settings_path=self.settings, now=1.0)

    @staticmethod
    def verdict(reason, seconds=None, verified=False):
        return billing.BillingVerdict("claude", verified, reason, PLACEHOLDER, 1.0, seconds)

    def test_verified_with_its_time(self):
        self.assertEqual(billing.log_summary(self.verdict("", 1.24, True)), "verified after 1.2s")

    def test_free_text_from_the_tool_or_a_credential_file_is_left_out(self):
        status = {"loggedIn": True, "authMethod": "claude.ai", "apiProvider": "firstParty", "subscriptionType": "max"}
        cases = [
            (self.claude(dict(status, authMethod=PLACEHOLDER)), "auth_method_not_subscription"),
            (self.claude(dict(status, apiProvider=PLACEHOLDER)), "api_provider_not_first_party"),
            (self.claude({"loggedIn": False, "authMethod": PLACEHOLDER}, code=1), "not_logged_in"),
        ]
        auth = Path(self.tmp.name) / "auth.json"
        auth.write_text(json.dumps({"auth_mode": PLACEHOLDER}))
        cases.append((billing.verify_codex({"bin": "codex"}, run=lambda c, t: self.fail("must not probe"), env={},
                                           auth_path=str(auth), now=1.0), "auth_method_not_subscription"))
        for verdict, category in cases:
            with self.subTest(category=category):
                summary = billing.log_summary(verdict)
                self.assertRegex(summary, r"^%s( after \d+\.\ds)?$" % category)
                self.assertNotIn("PLACEHOLDER", summary)

    def test_fixed_details_numbers_and_exception_names_are_kept(self):
        for reason in ("api_key_fallback_in_env:ANTHROPIC_API_KEY", "api_key_fallback_in_settings:OPENAI_BASE_URL",
                       "auth_status_unavailable:TimeoutExpired", "auth_status_unavailable:exit_1",
                       "auth_status_unavailable:exit_-9", billing.NO_LEASE_TIME, "settings_unreadable"):
            with self.subTest(reason=reason):
                self.assertEqual(billing.log_summary(self.verdict(reason)), reason)

    def test_anything_else_is_reduced_to_a_fixed_category(self):
        for reason, expected in (("auth_status_unavailable:" + PLACEHOLDER, "auth_status_unavailable"),
                                 ("auth_status_unavailable:exit_1\nx", "auth_status_unavailable"),
                                 ("api_key_fallback_in_env:" + PLACEHOLDER, "api_key_fallback_in_env"),
                                 (PLACEHOLDER, "other"), ("", "other"), (None, "other")):
            with self.subTest(reason=reason):
                self.assertEqual(billing.log_summary(self.verdict(reason)), expected)

    def test_only_a_real_duration_is_written(self):
        for seconds in (None, float("nan"), float("inf"), -1.0, True, "1.0"):
            with self.subTest(seconds=seconds):
                self.assertEqual(billing.log_summary(self.verdict("not_logged_in", seconds)), "not_logged_in")
        self.assertEqual(billing.log_summary(None), "not_run")


if __name__ == "__main__":
    unittest.main()
