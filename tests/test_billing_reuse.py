"""A recent verified answer standing in for a status command that only timed out (billing.reuse_recent_answer).

On 2026-12-11 a runner swapping heavily (swap nearly full, load average ~130 on 10 cores) took 52 s to answer
`claude auth status` during a renewal and then timed out on the next one, stopping a run whose login had been verified
minutes earlier. These tests pin what may stand in for such a timeout and what never may.
"""
import json
import os
import tempfile
import threading
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from timetrace import billing
from timetrace.agent import Agent
from timetrace.remote_control import RunControl

LOGGED_IN = json.dumps({"loggedIn": True, "authMethod": "claude.ai", "apiProvider": "firstParty",
                        "subscriptionType": "max"})


def verdict(now, verified=True, reason="", method="claude.ai/max"):
    return billing.BillingVerdict(provider="claude", verified=verified, reason=reason if not verified else "",
                                  auth_method=method if verified else "", verified_at=now, probe_seconds=.1)


TIMED_OUT = "auth_status_unavailable:TimeoutExpired"


class ScriptedVerifier:
    """A BillingVerifier whose checks answer from a script, on a clock the test moves."""

    def __init__(self, test, reuse_seconds=600.0):
        self.clock = [1_000.0]
        self.answers = []
        self.seen_timeouts = []

        def check(now):
            self.seen_timeouts.append(billing.status_timeout())
            kind = self.answers.pop(0)
            if kind == "ok":
                return verdict(now)
            return verdict(now, verified=False, reason=kind)
        self.verifier = billing.BillingVerifier(check, ttl_seconds=300, clock=lambda: self.clock[0],
                                                reuse_seconds=reuse_seconds)

    def ask(self, kind, at, renewal=True):
        self.clock[0] = at
        self.answers.append(kind)
        if renewal:
            with billing.reuse_recent_answer():
                return self.verifier.verdict(force=True)
        return self.verifier.verdict(force=True)


class ReuseRecentAnswerTest(unittest.TestCase):
    def setUp(self):
        self.s = ScriptedVerifier(self)

    def test_a_timeout_in_a_renewal_reuses_a_recent_verified_answer(self):
        self.s.ask("ok", 1_000.0)
        reused = self.s.ask(TIMED_OUT, 1_100.0)
        self.assertTrue(reused.verified)
        self.assertEqual(reused.reason, "")
        self.assertEqual(reused.reused_from, 1_000.0)
        self.assertEqual(reused.auth_method, "claude.ai/max")
        self.assertEqual(reused.verified_at, 1_100.0, "it is this attempt's verdict, so its log line names it")
        self.assertIs(self.s.verifier.last(), reused, "logs name what this attempt was told")

    def test_a_reused_verdict_is_never_cached_for_anyone_else(self):
        # Codex review 2026-12-11: a reused success in the shared cache let a concurrent pre-spawn gate pass.
        self.s.ask("ok", 1_000.0)
        self.assertTrue(self.s.ask(TIMED_OUT, 1_100.0).verified)
        cached = self.s.verifier.verdict()  # what capabilities(), other gates and the spawn check read
        self.assertFalse(cached.verified)
        self.assertEqual(cached.reason, TIMED_OUT)
        self.assertIsNone(cached.reused_from)

    def test_no_reuse_outside_a_renewal_so_every_spawn_needs_its_own_answer(self):
        self.s.ask("ok", 1_000.0)
        before_spawn = self.s.ask(TIMED_OUT, 1_010.0, renewal=False)
        self.assertFalse(before_spawn.verified)
        self.assertEqual(before_spawn.reason, TIMED_OUT)
        self.assertIsNone(before_spawn.reused_from)

    def test_no_reuse_without_an_earlier_answer(self):
        first = self.s.ask(TIMED_OUT, 1_000.0)
        self.assertFalse(first.verified)

    def test_an_answer_older_than_the_window_is_not_reused(self):
        self.s.ask("ok", 1_000.0)
        self.assertTrue(self.s.ask(TIMED_OUT, 1_599.0).verified)
        late = self.s.ask(TIMED_OUT, 1_600.0)
        self.assertFalse(late.verified)
        self.assertEqual(late.reason, TIMED_OUT)

    def test_a_reused_verdict_never_extends_the_window(self):
        self.s.ask("ok", 1_000.0)
        self.assertTrue(self.s.ask(TIMED_OUT, 1_500.0).verified)
        # 650 s after the only real answer: the reuse at 1500 does not count as an answer.
        self.assertFalse(self.s.ask(TIMED_OUT, 1_650.0).verified)

    def test_a_new_answer_restarts_the_window(self):
        self.s.ask("ok", 1_000.0)
        self.s.ask("ok", 1_500.0)
        reused = self.s.ask(TIMED_OUT, 2_000.0)
        self.assertTrue(reused.verified)
        self.assertEqual(reused.reused_from, 1_500.0)

    def test_a_definite_answer_always_decides_and_ends_reuse(self):
        for definite in ("not_logged_in", "auth_method_not_subscription:api_key",
                         "api_key_fallback_in_env:ANTHROPIC_API_KEY", "api_key_helper_configured",
                         "settings_unreadable", "auth_status_unavailable:exit_2", "auth_status_unparseable"):
            with self.subTest(definite=definite):
                s = ScriptedVerifier(self)
                s.ask("ok", 1_000.0)
                refused = s.ask(definite, 1_010.0)
                self.assertFalse(refused.verified)
                self.assertEqual(refused.reason, definite)
                # A timeout right after it finds nothing to reuse: the earlier answer is gone.
                self.assertFalse(s.ask(TIMED_OUT, 1_020.0).verified)

    def test_a_lease_that_cannot_afford_the_probe_reuses_the_answer_too(self):
        self.s.ask("ok", 1_000.0)
        reused = self.s.ask(billing.NO_LEASE_TIME, 1_030.0)
        self.assertTrue(reused.verified)
        self.assertEqual(reused.reused_from, 1_000.0)

    def test_reuse_can_be_turned_off(self):
        s = ScriptedVerifier(self, reuse_seconds=0)
        s.ask("ok", 1_000.0)
        self.assertFalse(s.ask(TIMED_OUT, 1_000.0).verified)

    def test_a_definite_answer_that_lands_while_a_check_waits_ends_reuse_for_that_check(self):
        # Codex review 2026-12-11: a check that read the stored answer before another thread learned "signed out"
        # must not publish a reuse afterwards.
        self.s.ask("ok", 1_000.0)
        verifier = self.s.verifier
        concurrent = []

        def check(now):
            if not concurrent:
                concurrent.append(True)
                with billing.reuse_recent_answer():
                    signed_out = verifier.verdict(force=True)  # "another thread", while this one waits
                self.assertEqual(signed_out.reason, "not_logged_in")
                return verdict(now, verified=False, reason=TIMED_OUT)
            return verdict(now, verified=False, reason="not_logged_in")
        verifier._check = check
        self.s.clock[0] = 1_010.0
        with billing.reuse_recent_answer():
            late = verifier.verdict(force=True)
        self.assertFalse(late.verified)
        self.assertEqual(late.reason, TIMED_OUT)
        self.assertFalse(verifier.verdict().verified)


class ShortProbeTest(unittest.TestCase):
    """With an answer to stand in, a hung command may use the lease up to the cap but never the renewal's reserve."""

    def test_with_an_answer_to_reuse_the_probe_keeps_the_renewal_reserve(self):
        s = ScriptedVerifier(self)
        s.ask("ok", 1_000.0)
        with billing.probe_budget(time.time() + 25.0, 15.0):
            s.ask(TIMED_OUT, 1_050.0)
            s.ask(TIMED_OUT, 1_060.0, renewal=False)
        reuse_wait, spawn_wait = s.seen_timeouts[1], s.seen_timeouts[2]
        self.assertAlmostEqual(reuse_wait, 10.0, delta=.5, msg="25 s left less the 15 s reserve")
        self.assertAlmostEqual(spawn_wait, billing.STATUS_TIMEOUT_SECONDS, delta=.5,
                               msg="a gate before a spawn keeps its unchanged wait, reserve or not")

    def test_a_long_lease_still_caps_the_wait(self):
        s = ScriptedVerifier(self)
        s.ask("ok", 1_000.0)
        with billing.probe_budget(time.time() + 10_000.0, 15.0):
            s.ask(TIMED_OUT, 1_050.0)
        self.assertEqual(s.seen_timeouts[1], billing.STATUS_TIMEOUT_MAX_SECONDS)

    def test_a_short_lease_leaves_its_reserve_and_starts_no_probe_when_nothing_is_left(self):
        now = 1_790_000_000.0
        s = ScriptedVerifier(self)
        s.ask("ok", 1_000.0)
        for left, expected in ((25.0, 10.0), (15.0, 0.0), (10.0, -5.0)):
            with self.subTest(left=left), patch("timetrace.billing.time.time", return_value=now), \
                    billing.probe_budget(now + left, 15.0):
                s.ask(TIMED_OUT, 1_010.0)
                self.assertEqual(s.seen_timeouts[-1], expected)

    def test_without_an_answer_the_wait_is_unchanged(self):
        s = ScriptedVerifier(self)
        with billing.probe_budget(time.time() + 75.0, 15.0):
            s.ask(TIMED_OUT, 1_000.0)
        self.assertAlmostEqual(s.seen_timeouts[0], 60.0, delta=.5)

    def test_real_verify_claude_starts_no_probe_when_only_the_reserve_is_left(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        settings = os.path.join(tmp.name, "settings.json")
        probes = []

        def run(cmd, timeout):
            probes.append(timeout)
            return 0, LOGGED_IN
        verifier = billing.BillingVerifier(
            lambda now: billing.verify_claude({"bin": "claude"}, run=run, env={}, settings_path=settings, now=now))
        self.assertTrue(verifier.verdict(force=True).verified)
        with billing.probe_budget(time.time() + 10.0, 15.0), billing.reuse_recent_answer():
            reused = verifier.verdict(force=True)
        self.assertEqual(len(probes), 1, "no second probe: the lease left only the renewal's reserve")
        self.assertTrue(reused.verified)
        self.assertIsNotNone(reused.reused_from)


class AgentScopeTest(unittest.TestCase):
    """Where the agent lets an answer be reused: the renewal gate and the gate closing a finished run, nothing else."""

    def adapter(self):
        s = ScriptedVerifier(self)

        class Adapter:
            name = "claude"
            billing = s.verifier

            def capabilities(self):
                return {"can_dispatch": True, "can_interact": True,
                        "can_enforce_zero_spend": self.billing.verdict().verified}
        return s, Adapter()

    def test_a_gate_outside_a_renewal_never_passes_on_another_gates_reuse(self):
        from timetrace.agent import _capability_zero_spend
        s, adapter = self.adapter()
        s.ask("ok", 1_000.0)
        s.clock[0] = 1_100.0
        s.answers.append(TIMED_OUT)
        with billing.reuse_recent_answer():
            self.assertTrue(_capability_zero_spend(adapter, {}), "the renewal gate's own reused verdict")
        s.answers.append(TIMED_OUT)
        self.assertFalse(_capability_zero_spend(adapter, {}), "a pre-spawn gate needs its own answer")

    def test_only_the_renewal_gate_runs_inside_the_reuse_context(self):
        # Codex review 2026-12-11: the renewed lease releases queued provider input (control.apply_lease), whose own
        # gate must not inherit the reuse permission.
        from timetrace.agent import Agent
        agent = Agent.__new__(Agent)
        seen = {}

        def gate(adapter, job, at):
            seen["in_gate"] = billing._reuse_recent.get() is not None
            return ""

        def renew(claim, adapter, deadline, gate_fn, control, hold_input=None):
            seen["in_renew"] = billing._reuse_recent.get() is not None
            self.assertEqual(gate_fn(deadline), "")
            seen["after_gate"] = billing._reuse_recent.get() is not None  # where _renew calls apply_lease
            return deadline + 90, ""
        agent._gate, agent._renew, agent.log = gate, renew, lambda line: None
        renewed, reason = agent._renew_running({"job": {"id": "j1"}}, object(), time.time() + 60, None)
        self.assertEqual(reason, "")
        self.assertEqual(seen, {"in_renew": False, "in_gate": True, "after_gate": False})


class HeldInputTest(unittest.TestCase):
    """Codex review 2026-12-11: in a task run, instructions appended from the phone reach the tool right after the
    renewal's gate (control.apply_lease). After a gate that stood on a reused answer they wait for the next lease."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.control = RunControl("j1", Path(tmp.name) / "tt", threading.Event())
        self.sent = []
        self.control.attach(lambda text: self.sent.append(text) or True)

    def renewal(self, reused):
        agent = Agent.__new__(Agent)
        expires = datetime.fromtimestamp(time.time() + 90, timezone.utc).isoformat()

        class Cloud:
            def renew(self, token, attempt_id, epoch):
                return {"lease_expires_at": expires, "controls": [{"id": "c1", "action": "append", "text": "next"},
                                                                    {"id": "c2", "action": "interrupt"}]}

        def gate(adapter, job, at):
            if reused:
                billing._reuse_recent.get().used = True  # what BillingVerifier does when it hands out a reuse
            return ""
        agent.cloud, agent.access_token, agent.log, agent._gate = Cloud(), lambda: "token", lambda line: None, gate
        claim = {"job": {"id": "j1"}, "attempt_id": "a1", "lease_epoch": 1}
        return agent._renew_running(claim, object(), time.time() + 60, self.control)

    def test_an_append_waits_while_the_renewal_stood_on_a_reused_answer_and_goes_with_the_next_fresh_one(self):
        renewed, reason = self.renewal(reused=True)
        self.assertEqual(reason, "")
        self.assertGreater(renewed, time.time() + 60)
        self.assertEqual(self.sent, [])
        self.assertTrue(self.control.interrupted, "an interrupt only stops the run, so it is never held")
        self.assertFalse([e for e in self.control.take_events() if e.get("control_id") == "c1"],
                         "unacknowledged, so the next lease brings it again")
        self.renewal(reused=False)
        self.assertEqual(self.sent, ["next"])

    def test_a_renewal_on_its_own_answer_delivers_at_once(self):
        self.renewal(reused=False)
        self.assertEqual(self.sent, ["next"])


class ReuseLogTest(unittest.TestCase):
    def test_a_reused_verdict_says_so_with_fixed_text_only(self):
        reused = billing.BillingVerdict("claude", True, "", "claude.ai/max", 1_100.0, probe_seconds=20.0,
                                        reused_from=1_000.0)
        self.assertEqual(billing.log_summary(reused),
                         "verified by reusing the answer from 100s earlier (status timed out after 20.0s)")
        self.assertNotIn("claude.ai", billing.log_summary(reused))
        no_probe = billing.BillingVerdict("claude", True, "", "claude.ai/max", 1_100.0, reused_from=1_070.0)
        self.assertEqual(billing.log_summary(no_probe), "verified by reusing the answer from 30s earlier (status timed out)")

    def test_an_answered_verdict_logs_as_before(self):
        self.assertEqual(billing.log_summary(verdict(5.0)), "verified after 0.1s")


if __name__ == "__main__":
    unittest.main()
