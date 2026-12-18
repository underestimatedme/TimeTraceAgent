"""A planning job re-claimed at a higher epoch (new attempt) retires only the old attempt's lone opening progress.

The old attempt's `running/started` event can never be accepted once its lease expired (409), so retrying it for ever
helps nobody. It is set aside with the existing abandoned_at marker: never marked sent, never deleted, retry record
kept. Anything that is more than that lone event, and every other kind of job, is left exactly as it was.
"""
import tempfile
import unittest
from pathlib import Path

from timetrace.db import Database

JOB = "job-1"


def claim(attempt, epoch, kind="planning", job=JOB):
    return {"attempt_id": attempt, "lease_epoch": epoch, "job": {"id": job, "kind": kind}}


class SupersededPlanningProgressTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db = Database(Path(self.tmp.name) / "t.db")
        self.addCleanup(self.db.close)

    def start(self, kind="planning", events=None):
        self.db.save_remote_claim(claim("a1", 1, kind))
        for event in events if events is not None else [
                {"seq": 1, "type": "running", "message": "started", "observed_at": "2026-01-01T00:00:00Z"}]:
            self.db.queue_remote_event(JOB, "a1", 1, event)
        self.db._defer(JOB, "a1", 1, 409, 10.0, 20.0)

    def rows(self):
        return [dict(r) for r in self.db.conn.execute("SELECT * FROM remote_outbox ORDER BY id")]

    def assert_untouched(self):
        self.assertTrue(all(r["abandoned_at"] is None and r["sent_at"] is None for r in self.rows()))
        self.assertTrue(self.db.pending_remote_events())

    def test_lone_started_event_is_retired_by_a_newer_planning_claim(self):
        self.start()
        self.db.save_remote_claim(claim("a2", 2))
        rows = self.rows()
        self.assertEqual(len(rows), 1, "the record stays")
        self.assertIsNotNone(rows[0]["abandoned_at"])
        self.assertIsNone(rows[0]["sent_at"], "never faked as delivered")
        self.assertEqual(self.db.pending_remote_events(), [])
        self.assertEqual(self.db.sendable_remote_events(), [])
        self.assertIsNotNone(self.db.remote_event_retry(JOB, "a1", 1), "retry record kept for audit")
        self.assertEqual(self.db.get_remote_claim(JOB)["attempt_id"], "a2")

    def test_paused_hold_is_released_too(self):
        self.start()
        for i in range(10):
            self.db.refuse_remote_events(JOB, "a1", 1, 100.0 + 1000 * i, 100.0 + 1000 * i)
        self.assertTrue(self.db.paused_remote_batches())
        self.db.save_remote_claim(claim("a2", 2))
        self.assertEqual(self.db.paused_remote_batches(), [])

    def test_new_attempts_own_events_are_untouched(self):
        self.start()
        self.db.save_remote_claim(claim("a2", 2))
        self.db.queue_remote_event(JOB, "a2", 2, {"seq": 1, "type": "running", "message": "started"})
        self.assertEqual([e["attempt_id"] for e in self.db.pending_remote_events()], ["a2"])

    def test_not_retired_when_epoch_not_higher_or_attempt_same(self):
        self.start()
        self.db.save_remote_claim(claim("a2", 1))
        self.assert_untouched()
        self.db.save_remote_claim(claim("a1", 5))
        self.assert_untouched()

    def test_not_retired_for_a_non_planning_claim(self):
        self.start()
        self.db.save_remote_claim(claim("a2", 2, kind="task"))
        self.assert_untouched()

    def test_not_retired_for_another_job(self):
        self.start()
        self.db.save_remote_claim(claim("b1", 2, job="job-2"))
        self.assert_untouched()

    def test_not_retired_when_the_batch_holds_more_than_the_opening_event(self):
        opening = {"seq": 1, "type": "running", "message": "started"}
        cases = {
            "extra event": [opening, {"seq": 2, "type": "running", "message": "started"}],
            "result": [{"seq": 1, "type": "result", "message": "started"}],
            "approval": [{"seq": 1, "type": "approval", "message": "started"}],
            "failed": [{"seq": 1, "type": "failed", "message": "started"}],
            "extra field": [dict(opening, summary="x")],
            "other message": [dict(opening, message="working")],
            "not seq 1": [dict(opening, seq=2)],
        }
        for name, events in cases.items():
            with self.subTest(name):
                self.tearDown_db()
                self.start(events=events)
                self.db.save_remote_claim(claim("a2", 2))
                self.assert_untouched()

    def test_not_retired_when_the_event_was_already_acknowledged(self):
        self.start()
        self.db.mark_remote_event_sent(self.rows()[0]["id"])
        sent_at = self.rows()[0]["sent_at"]
        self.db.save_remote_claim(claim("a2", 2))
        self.assertEqual(self.rows()[0]["sent_at"], sent_at)
        self.assertIsNone(self.rows()[0]["abandoned_at"])

    def test_not_retired_when_the_payload_is_not_json(self):
        self.start()
        self.db.conn.execute("UPDATE remote_outbox SET payload=?", ("not json",))

        def raw(sql):
            return [tuple(r) for r in self.db.conn.execute(sql)]

        outbox = "SELECT id, payload, sent_at, abandoned_at FROM remote_outbox ORDER BY id"
        retry = "SELECT * FROM remote_outbox_retry ORDER BY job_id, attempt_id, lease_epoch"
        hold = "SELECT * FROM remote_outbox_hold ORDER BY job_id, attempt_id, lease_epoch"
        before = (raw(outbox), raw(retry), raw(hold))
        self.assertEqual(len(before[0]), 1)
        self.assertEqual(before[0][0][1], "not json")
        self.assertEqual(len(before[1]), 1, "the retry record exists to be compared")

        self.db.save_remote_claim(claim("a2", 2))

        after = (raw(outbox), raw(retry), raw(hold))
        self.assertEqual(after[0][0][1], "not json", "payload unchanged")
        self.assertIsNone(after[0][0][2], "sent_at still NULL")
        self.assertIsNone(after[0][0][3], "abandoned_at still NULL")
        self.assertEqual(after, before, "outbox, retry and hold rows all unchanged")
        self.assertEqual(self.db.get_remote_claim(JOB)["attempt_id"], "a2")

    def tearDown_db(self):
        for table in ("remote_outbox", "remote_outbox_retry", "remote_outbox_hold", "remote_claim"):
            self.db.conn.execute("DELETE FROM " + table)


if __name__ == "__main__":
    unittest.main()
