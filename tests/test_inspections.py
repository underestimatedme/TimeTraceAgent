import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

from timetrace.inspections import Journal

P, K, SHA, T, F = "a"*32, "1"*64, "b"*40, "c"*32, "f"*32
OBS = dict(fingerprint=K, title="保存", evidence="响应丢失，出现两条", source_commit=SHA)
BATCH = dict(project_id=P, after=None, through=SHA, findings=[OBS])
REPORT = dict(project_id=P, status="open", task_id="", finding_id=F, idempotency_key="finding:"+K)


class Inspections(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name)
        with self.open() as db:
            db.ingest(BATCH)

    def open(self):
        return Journal(self.path, P)

    def test_atomic_cursor_and_no_stale_or_modified_replays(self):
        with self.open() as db:
            self.assertEqual(db.cursor, SHA)
            with self.assertRaises(ValueError):
                db.ingest(dict(BATCH, after=SHA, through="e"*40,
                               findings=[dict(OBS, fingerprint="2"*64),dict(OBS, title="覆盖")]))
            with self.assertRaises(ValueError):
                db.ingest(dict(BATCH, through="0"*40))
            with self.assertRaises(ValueError):
                db.ingest(dict(BATCH, project_id=T))
            with self.assertRaises(BlockingIOError):
                with self.open():
                    self.fail("a second writer must not own the same queue")
        with self.open() as db:
            self.assertEqual(db.cursor, SHA)
            self.assertEqual(list(db.rows), [K])
            self.assertEqual(db.rows[K]["report"]["evidence"], OBS["evidence"])

    def test_report_only_and_lost_creation_reply(self):
        client = Mock(side_effect=[REPORT, REPORT, TimeoutError(), dict(REPORT,status="adopted",task_id=T)])
        with self.open() as db:
            db.sync(client)
            self.assertEqual(client.call_count, 1)
            db.sync(client, K, create=True)
            self.assertEqual(db.rows[K]["state"],"unknown")
            self.assertEqual(db.cursor,SHA)
        with self.open() as db:
            db.sync(client, K, create=True)
            self.assertEqual(db.rows[K]["task_id"],T)
        creates = [c.args[1] for c in client.call_args_list if c.args[0]=="create_task"]
        self.assertEqual(len(creates),1)
        self.assertEqual(creates[0]["idempotency_key"],REPORT["idempotency_key"])

    def test_exact_approval_only_and_resume_after_restart(self):
        client=Mock(side_effect=[REPORT,dict(status="approval_pending",approval_id="q",executed=False),
                                 dict(id="q",tool="create_task",status="pending"),
                                 dict(id="q",tool="create_task",status="approved"),dict(task_id=T,project_id=P)])
        for expected in ["approval_pending","approval_pending","linked"]:
            with self.open() as db:
                db.sync(client,K,create=True)
                self.assertEqual(db.rows[K]["state"],expected)
        original=client.call_args_list[1].args[1]
        self.assertNotIn("approval_id",original)
        self.assertEqual(client.call_args.args,("create_task",dict(original,approval_id="q")))

    def test_dismissal_and_denial_do_not_trigger_creation(self):
        for answer in [[{"text":"当前连接没有中风险权限"}],dict(REPORT,status="dismissed")]:
            client=Mock(return_value=answer)
            with self.open() as db:
                db.sync(client,K,create=True)
                self.assertNotIn("task_id",db.rows[K])
            self.assertEqual(client.call_count,1)

    def test_review_requires_exact_artifact_and_current_server_plan(self):
        detail=dict(id=T, project={"id":P}, truncated=False, artifacts=[dict(kind="commit",ref=SHA)],
                    plans=[dict(status="awaiting_review")])
        with self.open() as db:
            db.sync(Mock(return_value=dict(REPORT,status="adopted",task_id=T)),K)
            for changed in [dict(truncated=True),dict(artifacts=[]),dict(project={"id":T}),
                            dict(plans=[dict(status="ready")])]:
                self.assertFalse(db.verify(Mock(return_value=dict(detail,**changed)), K, SHA))
            self.assertTrue(db.verify(Mock(return_value=detail),K,SHA))
        with self.open() as db:
            self.assertEqual(db.rows[K]["state"],"awaiting_review")
            self.assertEqual(db.rows[K]["commit"],SHA)

    def test_retry_failed_verification_clears_prior_proof(self):
        detail = dict(id=T, project={"id":P}, truncated=False, artifacts=[dict(kind="commit",ref=SHA)],
                      plans=[dict(status="awaiting_review")])
        with self.open() as db:
            db.sync(Mock(return_value=dict(REPORT,status="adopted",task_id=T)),K)
            self.assertTrue(db.verify(Mock(return_value=detail),K,SHA))
            self.assertFalse(db.verify(Mock(return_value=dict(detail,truncated=True)),K,SHA))
            self.assertNotIn("verified_at",db.rows[K])

    def test_bulk_does_not_silently_retry_or_hide_permission_block(self):
        denied = Mock(return_value=[{"text":"连接没有低风险权限"}])
        with self.open() as db:
            self.assertFalse(db.sync(denied))
            self.assertFalse(db.sync(denied))
            self.assertEqual(denied.call_count,1)
            self.assertEqual(db.rows[K]["state"],"denied")
