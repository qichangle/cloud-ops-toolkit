"""Dismissals are shared by paired clients and leave queue records intact."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
import json
from pathlib import Path
import sqlite3
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from uuid import uuid4

import device
import jobs


class JobAlertDismissals(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(jobs, "DB", root / "jobs.db"))
        self.enterContext(patch.object(jobs, "QUEUE_PAUSE", root / "pause"))
        self.enterContext(patch.object(jobs, "OCI_WORKER_SOCKET", root / "oci.sock"))
        self.enterContext(patch.object(jobs, "cloud_activation", return_value=None))
        self.enterContext(patch.object(jobs, "inventory_view", return_value=None))
        jobs.initialize()

    def enqueue(self):
        return jobs.enqueue({"kind": jobs.LAUNCH_PREVIEW, "provider": "colab", "requestId": str(uuid4())})[1]["job"]["id"]

    def fail_job(self):
        job_id = self.enqueue()
        lease = jobs.poll()
        self.assertEqual(lease["job"]["id"], job_id)
        jobs.finish({"id": job_id, "lease": lease["lease"], "ok": False, "retryable": False,
                     "summary": "Failure requires provider state verification"})
        return job_id

    def views(self, can_manage=True):
        return {job["id"]: job for job in jobs.view(can_manage)["jobs"]}

    def dismiss(self, *job_ids):
        return jobs.enqueue({"kind": jobs.DISMISS_ALERTS, "jobIds": list(job_ids)})

    def rejects(self, code, *job_ids):
        with self.assertRaises(jobs.RequestError) as result:
            self.dismiss(*job_ids)
        self.assertEqual(result.exception.code, code)

    def queue_snapshot(self):
        with closing(jobs.connect()) as db:
            return [list(map(tuple, db.execute(query))) for query in (
                "SELECT * FROM jobs ORDER BY rowid", "SELECT * FROM job_events ORDER BY seq",
                "SELECT * FROM release_previews ORDER BY rowid", "SELECT * FROM job_cancellations ORDER BY rowid")]

    def test_persistence_idempotency_and_independent_new_failure(self):
        old = self.fail_job()
        # Initialize an earlier database containing job history but no dismissals table.
        with jobs.write_transaction() as db:
            db.execute("DROP TABLE job_alert_dismissals")
        jobs.initialize()
        before = self.queue_snapshot()
        with ThreadPoolExecutor(max_workers=2) as pool:
            first, second = list(pool.map(self.dismiss, [old, old]))
        self.assertEqual(first, second)
        self.assertEqual(first[0], 200)
        self.assertEqual(self.queue_snapshot(), before)
        jobs.initialize()
        new = self.fail_job()
        view = self.views()
        self.assertEqual(view[old]["status"], "failed")
        self.assertEqual(view[old]["result"]["summary"], "Failure requires provider state verification")
        self.assertFalse(view[old]["canDismissAlert"])
        self.assertEqual(view[old]["alertDismissedAt"], first[1]["dismissed"][0]["alertDismissedAt"])
        self.assertTrue(view[new]["canDismissAlert"])
        self.assertIsNone(view[new]["alertDismissedAt"])

    def test_explicit_batch_is_atomic_and_uses_persisted_status(self):
        first, second, other = [self.fail_job() for _ in range(3)]
        overdue = self.enqueue()
        with jobs.write_transaction() as db:
            db.execute("UPDATE jobs SET expires=? WHERE id=?", (int(time.time()) - 1, overdue))
        self.assertEqual(self.views()[overdue]["status"], "expired")
        self.assertFalse(self.views()[overdue]["canDismissAlert"])
        self.rejects("job_alert_not_dismissible", first, overdue)
        self.rejects("job_not_found", first, str(uuid4()))
        self.rejects("invalid_job", first, first.upper())
        self.rejects("invalid_job", first[:8])
        self.rejects("invalid_job")
        self.assertIsNone(self.views()[first]["alertDismissedAt"])
        self.assertIsNone(jobs.poll()["job"])
        self.assertTrue(self.views()[overdue]["canDismissAlert"])
        before = self.queue_snapshot()
        status, receipt = self.dismiss(first, second, overdue)
        self.assertEqual(status, 200)
        self.assertEqual([job["id"] for job in receipt["dismissed"]], [first, second, overdue])
        self.assertEqual(self.queue_snapshot(), before)
        self.assertTrue(self.views()[other]["canDismissAlert"])

    def test_http_permissions_and_visibility_across_pairings(self):
        job_id = self.fail_job()
        self.enterContext(patch.object(device, "DB", Path(jobs.DB).with_name("sessions.db")))
        self.enterContext(patch.object(device.manage, "allow_request"))
        device.initialize_sessions()
        with closing(sqlite3.connect(device.DB)) as db, db:
            desktop = device.issue(db, "session", 60)
            phone = device.issue(db, "phone", 60)
        server = self.enterContext(ThreadingHTTPServer(("127.0.0.1", 0), device.Handler))
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        payload = json.dumps({"kind": jobs.DISMISS_ALERTS, "jobIds": [job_id]})

        def request(method="GET", token=None, origin=device.ORIGIN):
            headers = {"X-CloudOps-Viewer": "1", "Origin": origin, "Content-Type": "application/json"}
            if token:
                headers["Cookie"] = f"{device.COOKIE}={token}"
            with closing(HTTPConnection(*server.server_address, timeout=5)) as connection:
                connection.request(method, "/owner/manage/jobs", payload if method == "POST" else None, headers)
                response = connection.getresponse()
                return response.status, json.loads(response.read())

        self.assertFalse(request()[1]["jobs"][0]["canDismissAlert"])
        self.assertTrue(request(token=phone)[1]["jobs"][0]["canDismissAlert"])
        self.assertEqual(request("POST")[0], 403)
        self.assertEqual(request("POST", desktop, "https://example.invalid")[0], 403)
        self.assertIsNone(request()[1]["jobs"][0]["alertDismissedAt"])
        status, receipt = request("POST", desktop)
        self.assertEqual(status, 200)
        self.assertEqual(request("POST", phone), (status, receipt))
        for token in (None, phone, desktop):
            job = request(token=token)[1]["jobs"][0]
            self.assertEqual(job["status"], "failed")
            self.assertEqual(job["alertDismissedAt"], receipt["dismissed"][0]["alertDismissedAt"])
            self.assertFalse(job["canDismissAlert"])


if __name__ == "__main__":
    unittest.main()
