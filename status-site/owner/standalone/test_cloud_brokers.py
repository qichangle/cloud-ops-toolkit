"""Exercise executor routing and lease ownership against an isolated queue."""

from contextlib import closing
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import jobs


def candidate(plan_id):
    return {"id": plan_id, "label": "Test plan", "detail": "Test", "cost": "Test",
            "status": "ready", "reason": ""}


class CloudBrokers(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.state = {"google": None, "colab": None}
        self.enterprise_socket = root / "oci.sock"
        self.enterContext(patch.object(jobs, "DB", root / "queue.sqlite"))
        self.enterContext(patch.object(jobs, "OCI_WORKER_SOCKET", self.enterprise_socket))
        self.enterContext(patch.object(jobs, "cloud_activation", side_effect=self.state.get))
        socket = Mock()
        socket.is_socket.return_value = True
        self.enterContext(patch.object(jobs, "CLOUD_PATHS",
                                       {key: (root / key, socket) for key in self.state}))
        jobs.initialize()

    def publish(self, executor, state="ready", activation=None):
        return jobs.worker_request(
            {"action": "heartbeat", "authorization": state,
             "activation": self.state[executor] if activation is None else activation},
            executor=executor,
        )

    def enable(self, executor):
        self.state[executor] = str(uuid4())
        self.assertEqual(self.publish(executor), {"ok": True})

    def preview(self, provider, plan_id):
        return self.enqueue(jobs.LAUNCH_PREVIEW, provider=provider, planId=plan_id)

    def enqueue(self, kind, **target):
        return jobs.enqueue({"kind": kind, "requestId": str(uuid4()), **target})[1]["job"]

    def claim(self, executor, target=None):
        result = jobs.poll(executor=executor)
        if target is None:
            self.assertIsNone(result["job"])
        else:
            self.assertEqual(result["job"]["id"], target["id"])
            self.assertEqual(result["job"]["executor"], executor)
        return result

    def report(self, lease, executor, **result):
        return jobs.worker_request({"action": "finish", "id": lease["job"]["id"], "lease": lease["lease"],
                                    "summary": "Provider receipt", "ok": True, "retryable": False, **result},
                                   executor=executor)

    def error(self, code, action, *args, **kwargs):
        with self.assertRaises(jobs.RequestError) as caught:
            action(*args, **kwargs)
        self.assertEqual(caught.exception.code, code)

    def launch_colab(self, executor):
        preview = self.preview("colab", "t4")
        self.report(self.claim(executor, preview), executor, plans=[candidate("t4")])
        launch = self.enqueue(jobs.LAUNCH_CONFIRM, confirmed=True, previewId=preview["id"], planId="t4")
        self.report(self.claim(executor, launch), executor)
        return launch

    def test_gate_requires_admin_and_recent_success(self):
        first = self.preview("gcp", "gcp-e2-micro-us-west1-a")
        self.error("activation_changed", self.publish, "google")
        self.claim("google")
        self.report(self.claim("windows", first), "windows", plans=[candidate(first["planId"])])
        self.state["google"] = "current"
        queued = self.preview("gcp", "gcp-e2-micro-us-west1-b")
        self.claim("windows")
        self.claim("google")
        self.error("activation_changed", self.publish, "google", activation="old")
        self.publish("google", "authorization-required")
        self.claim("google")
        self.publish("google", "ready")
        with closing(jobs.connect()) as db, db:
            db.execute("UPDATE cloud_worker SET authorized_at=?", (int(time.time()) - 121,))
        self.claim("google")
        self.publish("google")
        self.claim("google", queued)

    def test_provider_and_receipt_isolation(self):
        self.enable("google")
        self.enable("colab")
        self.enterprise_socket.touch()
        oci = self.preview("oci", "oci-e2-micro-phx-ad2")
        colab = self.preview("colab", "l4")
        google = self.preview("gcp", "gcp-e2-micro-us-west1-a")
        self.claim("windows")
        google_lease = self.claim("google", google)
        colab_lease = self.claim("colab", colab)
        oci_lease = self.claim("oci", oci)
        self.error("lease_closed", self.report, google_lease, "windows", plans=[candidate(google["planId"])])
        self.error("lease_closed", self.report, colab_lease, "oci", plans=[candidate("l4")])
        self.error("lease_closed", self.report, oci_lease, "colab", plans=[candidate(oci["planId"])])
        self.error("invalid_launch_plans", self.report, google_lease, "google", plans=[candidate("l4")])
        self.error("invalid_launch_plans", self.report, google_lease, "google", plans=[])
        self.assertEqual(self.report(google_lease, "google", plans=[candidate(google["planId"])]), {"ok": True})
        self.assertEqual(self.report(google_lease, "google", plans=[candidate(google["planId"])]), {"ok": True})
        self.error("lease_closed", self.report, google_lease, "colab", plans=[candidate(google["planId"])])
        self.assertEqual(self.report(colab_lease, "colab", ok=False), {"ok": True})
        self.assertEqual(self.report(oci_lease, "oci", ok=False), {"ok": True})

    def test_colab_release_keeps_origin_across_cutovers(self):
        local = self.launch_colab("windows")
        self.enable("colab")
        remote = self.launch_colab("colab")
        stop_local = self.enqueue(jobs.LAUNCH_STOP, confirmed=True, launchId=local["id"])
        self.claim("colab")
        self.report(self.claim("windows", stop_local), "windows")

        self.state["colab"] = None
        stop_remote = self.enqueue(jobs.LAUNCH_STOP, confirmed=True, launchId=remote["id"])
        self.claim("colab")
        self.claim("windows")
        latest = self.preview("colab", "l4")
        self.report(self.claim("windows", latest), "windows", plans=[candidate("l4")])
        self.enable("colab")
        self.error("preview_required", self.enqueue, jobs.LAUNCH_CONFIRM, confirmed=True,
                   previewId=latest["id"], planId="l4")
        self.report(self.claim("colab", stop_remote), "colab")

    def test_pending_retry_cannot_move_and_finish_survives_disable(self):
        self.enable("google")
        queued = self.preview("gcp", "gcp-e2-micro-us-west1-a")
        first = self.claim("google", queued)
        self.state["google"] = None
        self.assertEqual(self.report(first, "google", ok=False, retryable=True), {"ok": True})
        with closing(jobs.connect()) as db, db:
            db.execute("UPDATE jobs SET available=0 WHERE id=?", (queued["id"],))
        self.claim("windows")
        self.enable("google")
        second = self.claim("google", queued)
        self.assertNotEqual(first["lease"], second["lease"])
        self.assertEqual(second["job"]["attempts"], 2)
        self.report(second, "google", ok=False, retryable=True)
        self.claim("google")

    def test_existing_storage_migrates_windows_and_holds_unknown_oci(self):
        launch = self.launch_colab("windows")
        self.enterprise_socket.touch()
        preview = self.preview("oci", "oci-e2-micro-phx-ad2")
        self.claim("oci", preview)
        with closing(jobs.connect()) as db, db:
            db.execute("ALTER TABLE jobs DROP COLUMN executor")
            db.execute("UPDATE jobs SET lease_until=0 WHERE id=?", (preview["id"],))
        jobs.initialize()
        self.enable("colab")
        stop = self.enqueue(jobs.LAUNCH_STOP, confirmed=True, launchId=launch["id"])
        self.claim("oci")
        self.claim("colab")
        self.claim("windows", stop)
        with closing(jobs.connect()) as db:
            actual = db.execute("SELECT status,executor FROM jobs WHERE id=?", (preview["id"],)).fetchone()
            self.assertEqual(tuple(actual), ("failed", "legacy-oci"))
            self.assertEqual(db.execute("PRAGMA quick_check").fetchone()[0], "ok")

    def test_gcp_inspect_and_single_release_stay_with_launch_executor(self):
        self.enable("google")
        plan_id = "gcp-e2-micro-us-west1-a"
        preview = self.preview("gcp", plan_id)
        self.report(self.claim("google", preview), "google", plans=[candidate(plan_id)])
        launch = self.enqueue(jobs.LAUNCH_CONFIRM, confirmed=True, previewId=preview["id"], planId=plan_id)
        self.report(self.claim("google", launch), "google", ok=False)

        inspection = self.enqueue(jobs.RELEASE_PREVIEW, launchId=launch["id"])
        self.claim("windows")
        self.claim("colab")
        lease = self.claim("google", inspection)
        root = {"token": "test-secret-preview-token", "expiresAt": int(time.time()) + 180,
                "details": {"resourceId": "1234567890123456"}}
        self.report(lease, "google", releasePreview=root, releaseState="ready",
                    summary="Available: test-secret-preview-token")
        queue = jobs.view(True)
        self.assertTrue(queue["launchActions"]["gcpRelease"])
        by_id = {job["id"]: job for job in queue["jobs"]}
        self.assertTrue(by_id[launch["id"]]["releaseInspectable"])
        self.assertTrue(by_id[inspection["id"]]["result"]["releaseEligible"])
        self.assertTrue(by_id[inspection["id"]]["leasedAt"])
        self.assertNotIn("test-secret-preview-token", json.dumps(queue))
        self.assertNotIn("1234567890123456", json.dumps(queue))
        self.error("launch_not_available", self.enqueue, jobs.LAUNCH_STOP, launchId=launch["id"], confirmed=True)

        def confirm(_):
            try:
                return self.enqueue(jobs.LAUNCH_STOP, launchId=launch["id"], previewId=inspection["id"],
                                    confirmed=True)
            except jobs.RequestError as error:
                return error.code
        with ThreadPoolExecutor(max_workers=2) as pool:
            race = list(pool.map(confirm, range(2)))
        self.assertIn("release_already_attempted", race)
        release = next(item for item in race if isinstance(item, dict))
        private = self.claim("google", release)
        self.assertEqual(private["job"]["releasePreview"], root)
        self.error("lease_closed", self.report, private, "windows", ok=False)
        self.report(private, "google", ok=False, retryable=True, releaseState="unknown")
        self.claim("google")
        reconcile = self.enqueue(jobs.RELEASE_PREVIEW, launchId=launch["id"])
        self.report(self.claim("google", reconcile), "google", releasePreview=root, releaseState="ready")
        self.error("release_preview_required", self.enqueue, jobs.LAUNCH_STOP, launchId=launch["id"],
                   previewId=reconcile["id"], confirmed=True)

    def test_gcp_guard_denial_expiry_and_colab_separation(self):
        plan_id = "gcp-e2-micro-us-west1-a"
        preview = self.preview("gcp", plan_id)
        self.report(self.claim("windows", preview), "windows", plans=[candidate(plan_id)])
        launch = self.enqueue(jobs.LAUNCH_CONFIRM, confirmed=True, previewId=preview["id"], planId=plan_id)
        self.report(self.claim("windows", launch), "windows")
        local = self.launch_colab("windows")
        self.error("launch_not_available", self.enqueue, jobs.RELEASE_PREVIEW, launchId=local["id"])
        inspect = self.enqueue(jobs.RELEASE_PREVIEW, launchId=launch["id"])
        self.report(self.claim("windows", inspect), "windows", ok=False, releaseState="guard_required")
        result = next(job for job in jobs.view(True)["jobs"] if job["id"] == inspect["id"])["result"]
        self.assertEqual(result["releaseState"], "guard_required")
        self.assertNotIn("releaseEligible", result)
        self.error("release_preview_required", self.enqueue, jobs.LAUNCH_STOP, launchId=launch["id"],
                   previewId=inspect["id"], confirmed=True)
        inspect = self.enqueue(jobs.RELEASE_PREVIEW, launchId=launch["id"])
        self.report(self.claim("windows", inspect), "windows", releaseState="ready",
                    releasePreview={"token": "expired-opaque-token", "expiresAt": int(time.time()) - 10})
        self.error("release_preview_required", self.enqueue, jobs.LAUNCH_STOP, launchId=launch["id"],
                   previewId=inspect["id"], confirmed=True)

    def test_legacy_unowned_receipt_only_for_exact_gcp_preview(self):
        plan_id = "gcp-e2-micro-us-west1-a"
        preview = self.preview("gcp", plan_id)
        lease = self.claim("windows", preview)
        with closing(jobs.connect()) as db, db:
            db.execute("UPDATE jobs SET executor=NULL WHERE id=?", (preview["id"],))
        self.error("lease_closed", self.report, lease, "google", plans=[candidate(plan_id)])
        self.error("invalid_launch_plans", self.report, lease, "windows", plans=[candidate("t4")])
        self.report(lease, "windows", plans=[candidate(plan_id)])
        launch = self.enqueue(jobs.LAUNCH_CONFIRM, confirmed=True, previewId=preview["id"], planId=plan_id)
        lease = self.claim("windows", launch)
        with closing(jobs.connect()) as db, db:
            db.execute("UPDATE jobs SET executor=NULL WHERE id=?", (launch["id"],))
        self.error("lease_closed", self.report, lease, "windows")


if __name__ == "__main__":
    unittest.main()
