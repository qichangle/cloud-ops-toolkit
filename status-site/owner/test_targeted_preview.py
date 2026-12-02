"""Regression tests for accepting a specific public preset through the owner queue."""
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from uuid import uuid4

import jobs
import launch_catalog
from gcp_plans import resolve_plan
from gcp_provision import _job, _option


class TargetedPreviews(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        override = patch.multiple(jobs, DB=root / "jobs.db", QUEUE_PAUSE=root / "paused",
                                  CLOUD_PATHS={provider: (root / f"{provider}.enabled", root / f"{provider}.socket")
                                               for provider in jobs.CLOUD_PATHS})
        override.start()
        self.addCleanup(override.stop)
        jobs.initialize()

    def enqueue(self, plan=None, uid=None):
        payload = {"kind": "launch-preview", "provider": "gcp", "requestId": uid or str(uuid4())}
        if plan:
            payload["planId"] = plan
        return jobs.enqueue(payload)

    def test_dedup_by_provider_and_plan(self):
        a, b = "gcp-e2-micro-us-west1-a", "gcp-e2-micro-us-west1-b"
        uid = str(uuid4())
        first = self.enqueue(a, uid)[1]["job"]
        self.assertEqual(self.enqueue(a)[1]["job"]["id"], first["id"])
        self.assertNotEqual(self.enqueue(b)[1]["job"]["id"], first["id"])
        self.assertNotEqual(self.enqueue()[1]["job"]["id"], first["id"])
        with self.assertRaises(jobs.RequestError):
            self.enqueue(None, uid)
        with self.assertRaises(jobs.RequestError):
            self.enqueue("oci-e2-micro-phx-ad2")

    def test_confirm_uses_returned_exact_configuration(self):
        self.check_exact_configuration("gcp-n2d-highmem-8-us-central1-b")

    def test_international_plan_uses_targeted_preview_and_confirm(self):
        self.check_exact_configuration("gcp-n2-standard-4-asia-east1-c")

    def check_exact_configuration(self, key):
        profile = resolve_plan(key)
        self.assertTrue(launch_catalog.supports("gcp", key))
        self.assertNotIn(key, launch_catalog.presentation("gcp")["plans"])
        queued = self.enqueue(key)[1]["job"]
        lease = jobs.poll()
        self.assertEqual(lease["job"]["planId"], key)
        item = _option(profile, "ready")
        report = {"action": "finish", "id": queued["id"], "lease": lease["lease"], "ok": True,
                  "summary": "Checked", "retryable": False, "plans": [dict(item, id="gcp-e2-micro-us-east1-b")]}
        with self.assertRaises(jobs.RequestError):
            jobs.worker_request(report)
        report["plans"] = [item]
        self.assertEqual(jobs.worker_request(report), {"ok": True})
        args = {"kind": "launch-confirm", "requestId": str(uuid4()), "confirmed": True,
                "previewId": queued["id"], "planId": "gcp-e2-micro-us-east1-b"}
        with self.assertRaises(jobs.RequestError):
            jobs.enqueue(args)
        args["planId"] = key
        status, result = jobs.enqueue(args)
        self.assertEqual(status, 202)
        self.assertEqual(result["job"]["planId"], key)
        confirmed = jobs.poll()["job"]
        self.assertEqual(confirmed["plan"], item)
        self.assertEqual(_job(confirmed["plan"], confirmed["id"])[0], profile)


if __name__ == "__main__":
    unittest.main()
