"""Cancellation shares the queue transaction with claims and keeps receipts."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

import device
import jobs


class CancelPending(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(jobs, "DB", root / "queue.db"))
        self.enterContext(patch.object(jobs, "QUEUE_PAUSE", root / "pause"))
        self.enterContext(patch.object(jobs, "OCI_WORKER_SOCKET", root / "oci.sock"))
        self.enterContext(patch.object(jobs, "cloud_activation", return_value=None))
        self.enterContext(patch.object(jobs, "inventory_view", return_value=None))
        jobs.initialize()

    def enqueue(self, kind, **fields):
        return jobs.enqueue({"kind": kind, "requestId": str(uuid4()), **fields})[1]["job"]

    def cancel(self, job, request=None, confirmed=True):
        return jobs.enqueue({"kind": jobs.CANCEL_PENDING, "jobId": job["id"], "confirmed": confirmed,
                             "requestId": request or str(uuid4())})

    def rejects(self, code, call, *args, **kwargs):
        with self.assertRaises(jobs.RequestError) as context:
            call(*args, **kwargs)
        self.assertEqual(context.exception.code, code)

    def test_owner_flag_and_idempotent_audit(self):
        item = self.enqueue(jobs.LAUNCH_PREVIEW, provider="gcp")
        other = self.enqueue(jobs.LAUNCH_PREVIEW, provider="oci")
        self.assertFalse(any(job["canCancelPending"] for job in jobs.view(False)["jobs"]))
        self.assertTrue(all(job["canCancelPending"] for job in jobs.view(True)["jobs"]))
        self.rejects("invalid_job", self.cancel, item, confirmed=False)
        key = str(uuid4())
        first = self.cancel(item, key)
        self.assertEqual(first, self.cancel(item, key))
        self.assertEqual(first, self.cancel(item))
        self.assertEqual(first[0], 200)
        self.assertTrue(first[1]["ok"])
        self.assertEqual(first[1]["job"]["status"], "cancelled")
        self.assertFalse(first[1]["job"]["canCancelPending"])
        self.rejects("request_id_conflict", self.cancel, other, key)
        self.rejects("request_id_conflict", self.cancel, other, item["id"])
        self.rejects("request_id_conflict", jobs.enqueue,
                     {"kind": jobs.LAUNCH_PREVIEW, "provider": "colab", "requestId": key})
        with closing(jobs.connect()) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM job_events WHERE event='cancelled'").fetchone()[0], 1)
        self.rejects("preview_required", self.enqueue, jobs.LAUNCH_CONFIRM, confirmed=True,
                     previewId=item["id"], planId="gcp-e2-micro-us-west1-a")

    def test_cancel_only_unattempted_and_confirm_remains_consumed(self):
        preview = self.enqueue(jobs.LAUNCH_PREVIEW, provider="colab", planId="t4")
        lease = jobs.poll()
        self.rejects("job_already_claimed", self.cancel, preview)
        jobs.worker_request({"action": "finish", "id": preview["id"], "lease": lease["lease"],
                             "ok": True, "summary": "test", "retryable": False, "plans": [
                                 {"id": "t4", "label": "T4", "detail": "Test", "cost": "Test", "status": "ready",
                                  "reason": ""}]})
        target = {"confirmed": True, "previewId": preview["id"], "planId": "t4"}
        submit = self.enqueue(jobs.LAUNCH_CONFIRM, **target)
        self.cancel(submit)
        self.rejects("preview_consumed", self.enqueue, jobs.LAUNCH_CONFIRM, **target)
        self.assertIsNone(jobs.poll()["job"])
        refresh = jobs.enqueue({"kind": jobs.REFRESH_COLAB})[1]["job"]
        self.rejects("job_not_cancellable", self.cancel, refresh)
        retry = self.enqueue(jobs.LAUNCH_PREVIEW, provider="gcp")
        with closing(jobs.connect()) as db, db:
            db.execute("UPDATE jobs SET attempts=1 WHERE id=?", (retry["id"],))
        self.rejects("job_already_claimed", self.cancel, retry)
        expired = self.enqueue(jobs.LAUNCH_PREVIEW, provider="oci")
        with closing(jobs.connect()) as db, db:
            db.execute("UPDATE jobs SET expires=? WHERE id=?", (int(time.time()) - 1, expired["id"]))
        self.rejects("job_not_cancellable", self.cancel, expired)

    def test_claim_and_cancellation_have_one_winner(self):
        item = self.enqueue(jobs.LAUNCH_PREVIEW, provider="gcp")
        barrier = threading.Barrier(2)

        def race_cancel():
            barrier.wait()
            try:
                return self.cancel(item)[1]["job"]["status"]
            except jobs.RequestError as error:
                return error.code

        def race_claim():
            barrier.wait()
            return jobs.poll()["job"]

        with ThreadPoolExecutor(max_workers=2) as pool:
            claimant = pool.submit(race_claim)
            cancellation = pool.submit(race_cancel)
            claimed, outcome = claimant.result(), cancellation.result()
        if claimed is None:
            self.assertEqual(outcome, "cancelled")
        else:
            self.assertEqual(claimed["id"], item["id"])
            self.assertEqual(outcome, "job_already_claimed")

    def test_real_owner_handler_requires_paired_same_origin(self):
        item = self.enqueue(jobs.LAUNCH_PREVIEW, provider="colab")
        payload = {"kind": jobs.CANCEL_PENDING, "jobId": item["id"], "confirmed": True, "requestId": str(uuid4())}
        handler = object.__new__(device.Handler)
        handler.headers = Mock()
        handler.headers.get_all.return_value = [device.ORIGIN]
        handler.paired_writer = Mock(return_value=False)
        handler.device_grants = Mock(return_value=None)
        handler.manage_body = Mock(return_value=payload)
        self.rejects("paired_same_origin_required", handler.manage_post, "jobs")
        handler.manage_body.assert_not_called()
        handler.paired_writer.return_value = True
        handler.headers.get_all.return_value = ["https://example.invalid"]
        self.rejects("paired_same_origin_required", handler.manage_post, "jobs")
        handler.headers.get_all.return_value = [device.ORIGIN]
        with patch.object(device.manage, "allow_request"):
            self.assertEqual(handler.manage_post("jobs")[1]["job"]["status"], "cancelled")


if __name__ == "__main__":
    unittest.main()
