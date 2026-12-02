import concurrent.futures
from contextlib import closing
from io import BytesIO
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch
from uuid import uuid4


HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "owner"))
import api
import client
import jobs
import server
from gcp_plans import PLANS as GCP_PLANS


def plan(plan_id, status="ready"):
    return {"id": plan_id, "status": status, "label": "test selection", "reason": "" if status == "ready" else "quota",
            "detail": "other account activity", "cost": "test rate"}


class ProjectQueueTest(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.db = Path(directory) / "jobs.db"
        self.enterContext(patch.object(jobs, "DB", self.db))
        self.enterContext(patch.object(jobs, "OCI_WORKER_SOCKET", Path(directory) / "oci-worker.sock"))
        jobs.initialize()
        api.initialize()
        self.grants = set(api.MUTATIONS)

    def call(self, op, *, project="alpha", grants=None, **args):
        request = {"version": "v1", "operation": op, "arguments": args}
        return server.response(api, BytesIO(json.dumps(request).encode() + b"\n"), project,
                               self.grants if grants is None else grants)

    def finish(self, job_id, *, success=True, plans=None, oci=False, **result):
        lease = jobs.poll(oci_worker=oci)
        self.assertIsNotNone(lease["job"])
        self.assertEqual(lease["job"]["id"], job_id)
        report = {"action": "finish", "id": job_id, "lease": lease["lease"], "ok": success,
                  "summary": "simulated provider receipt", "retryable": False, **result}
        if plans is not None:
            report["plans"] = plans
        self.assertTrue(jobs.worker_request(report, oci_worker=oci)["ok"])

    def preview(self, provider, *plans, oci=False):
        preview = str(uuid4())
        self.assertEqual(self.call("preview", requestId=preview, provider=provider)["job"]["id"], preview)
        self.finish(preview, plans=list(plans), oci=oci)
        return preview

    def launch(self, provider, plan_id, *, success=True):
        oci = provider == "oci"
        if oci:
            jobs.OCI_WORKER_SOCKET.touch()
        preview = self.preview(provider, plan(plan_id), oci=oci)
        launch = str(uuid4())
        self.assertEqual(self.call("apply", requestId=launch, previewId=preview, planId=plan_id,
                                   confirmed=True)["job"]["id"], launch)
        self.finish(launch, success=success, oci=oci)
        return launch

    def test_catalog_and_grants_are_read_only(self):
        before = self.db.read_bytes()
        catalog = self.call("catalog", grants=set())
        self.assertEqual(set(catalog["providers"]), jobs.PROVIDERS)
        self.assertEqual(catalog["grants"], [])
        self.assertEqual(self.call("applications", grants=set())["applications"], [])
        self.assertEqual(self.call("preview", grants=set(), requestId=str(uuid4()), provider="colab")["status"], 403)
        self.assertEqual(self.call("catalog", projectId="beta")["status"], 400)
        self.assertEqual(self.db.read_bytes(), before)

    def test_owner_cancellation_preserves_project_read_scope(self):
        request_id = str(uuid4())
        job = self.call("preview", requestId=request_id, provider="colab")["job"]
        cancel = {"kind": jobs.CANCEL_PENDING, "jobId": job["id"], "confirmed": True,
                  "requestId": str(uuid4())}
        self.assertEqual(self.call("cancel-pending", project="panel-demo", grants=set(),
                                   jobId=job["id"], confirmed=True, requestId=cancel["requestId"])["status"], 400)
        self.assertEqual(jobs.enqueue(cancel)[1]["job"]["status"], "cancelled")
        self.assertEqual(self.call("job", id=job["id"], grants=set())["job"]["status"], "cancelled")
        self.assertEqual(self.call("job", id=job["id"], project="beta", grants=set())["status"], 404)

    def test_colab_request_worker_use_and_release(self):
        launch = self.launch("colab", "t4")
        result = self.call("handoff", launchId=launch)
        self.assertEqual(result["expectedIdentity"]["sessionName"], "cloudops-" + launch.replace("-", ""))
        self.assertEqual(result["use"]["status"], "operator_verification_required")
        self.assertNotIn("sessionName", result["use"])
        with self.assertRaisesRegex(api.RequestError, "verified_colab_session_required"):
            api.verify_use("alpha", launch, None)
        alias = result["expectedIdentity"]["sessionName"]
        with self.assertRaisesRegex(api.RequestError, "not_found"):
            api.verify_use("beta", launch, None, alias)
        api.verify_use("alpha", launch, None, alias)
        use = self.call("handoff", launchId=launch)["use"]
        self.assertEqual(use["status"], "operator_verified")
        self.assertEqual((use["sessionName"], use["executor"]), (alias, "windows"))
        with patch.object(api.time, "time", return_value=time.time() + api.VERIFICATION_TTL + 1):
            self.assertEqual(self.call("handoff", launchId=launch)["use"]["status"], "verification_expired")
        stop = str(uuid4())
        self.assertEqual(self.call("release", requestId=stop, launchId=launch, confirmed=False)["status"], 400)
        receipt = self.call("release", requestId=stop, launchId=launch, confirmed=True)["job"]
        self.assertEqual(receipt["launchId"], launch)
        self.assertEqual(self.call("handoff", launchId=launch)["use"]["status"], "release_pending")
        self.finish(stop)
        self.assertEqual(self.call("release", requestId=stop, launchId=launch, confirmed=True)["job"]["id"], stop)
        state = self.call("handoff", launchId=launch)["release"]["state"]
        self.assertEqual(state, "released_at_readback")
        self.assertEqual(self.call("release", requestId=str(uuid4()), launchId=launch, confirmed=True)["error"], state)

    def test_oci_worker_and_manual_reclaim(self):
        launch = self.launch("oci", "oci-e2-micro-phx-ad2")
        self.assertEqual(self.call("handoff", launchId=launch)["expectedIdentity"]["ownerJob"], launch)
        self.assertEqual(self.call("release", requestId=str(uuid4()), launchId=launch, confirmed=True)["error"],
                         "manual_release_required")
        api.verify_use("alpha", launch, "alpha-oci")
        self.assertEqual(self.call("handoff", launchId=launch)["use"]["sshAlias"], "alpha-oci")
        api.record_reclaimed("alpha", launch)
        result = self.call("handoff", launchId=launch)
        self.assertEqual(result["release"]["state"], "operator_verified_reclaimed")
        self.assertNotIn("sshAlias", result["use"])

    def test_gcp_failure_requires_reconciliation(self):
        profile = next(iter(GCP_PLANS.values()))
        launch = self.launch("gcp", profile.id, success=False)
        result = self.call("handoff", launchId=launch)
        self.assertEqual(result["launch"]["status"], "failed")
        self.assertEqual(result["expectedIdentity"]["zone"], profile.zone)
        self.assertEqual(result["use"]["status"], "reconcile_required")

    def test_gcp_extended_plan_discovery_and_targeted_preview(self):
        plan_id = "gcp-e2-highmem-8-us-central1-f"
        catalog = self.call("catalog", grants=set(), planId=plan_id)
        self.assertEqual(list(catalog["providers"]["gcp"]["catalog"]["plans"]), [plan_id])
        self.assertTrue(catalog["launchActions"]["gcpRelease"])
        self.assertEqual(self.call("catalog", planId="invalid")["error"], "plan_not_found")
        request_id = str(uuid4())
        self.call("preview", requestId=request_id, provider="gcp", planId=plan_id)
        self.finish(request_id, plans=[plan(plan_id)])
        self.assertEqual(self.call("job", id=request_id)["job"]["result"]["plans"][0]["id"], plan_id)

    def test_oci_extended_plan_catalog_uses_owner_registry(self):
        plan_id = "oci-a1-1ocpu-6gb-phx-ad3"
        lookup = self.call("catalog", grants=set(), provider="oci", planId=plan_id)
        self.assertEqual(set(lookup["providers"]), {"oci"})
        expected = api.launch_catalog.presentation("oci", [{"id": plan_id, "status": "ready"}])
        self.assertEqual(lookup["providers"]["oci"]["catalog"], expected)
        self.assertEqual(list(expected["plans"]), [plan_id])
        self.assertEqual(lookup, self.call("catalog", grants=set(), planId=plan_id))
        self.assertEqual(self.call("catalog", provider="gcp", planId=plan_id)["error"], "plan_not_found")

    def test_gcp_private_release_preview_is_scoped_expiring_and_single_use(self):
        launch = self.launch("gcp", "gcp-e2-micro-us-west1-a", success=False)
        inspect_id = str(uuid4())
        args = {"requestId": inspect_id, "launchId": launch}
        self.assertEqual(self.call("release-preview", grants=set(), **args)["status"], 403)
        self.assertEqual(self.call("release-preview", project="beta", **args)["status"], 404)
        self.assertTrue(self.call("release-preview", **args)["ok"])
        private = {"token": "simulated-private-token", "expiresAt": int(time.time()) + 180,
                   "details": {"resourceId": "1234567890123456"}}
        self.finish(inspect_id, releasePreview=private, releaseState="ready")
        shown = self.call("job", id=inspect_id)
        self.assertTrue(shown["job"]["result"]["releaseEligible"])
        self.assertEqual(shown["job"]["result"]["releaseState"], "ready")
        self.assertNotIn(private["token"], json.dumps(shown))
        self.assertNotIn(private["details"]["resourceId"], json.dumps(shown))
        self.assertEqual(self.call("job", id=inspect_id, project="beta")["status"], 404)
        stop = dict(requestId=str(uuid4()), launchId=launch, previewId=inspect_id, confirmed=True)
        self.assertEqual(self.call("release", **stop)["error"], "release_preview_and_double_confirmation_required")
        with patch.object(api.time, "time", return_value=private["expiresAt"] + 1):
            self.assertFalse(self.call("job", id=inspect_id)["job"]["result"]["releaseEligible"])
            self.assertEqual(self.call("release", **stop, confirmedDeletion=True)["error"], "release_preview_required")
        # Even an owner's valid inspection is outside the project's scope.
        foreign = str(uuid4())
        jobs.enqueue({"kind": jobs.RELEASE_PREVIEW, "requestId": foreign, "launchId": launch})
        self.finish(foreign, releasePreview=private, releaseState="ready")
        self.assertEqual(self.call("release", **{**stop, "previewId": foreign}, confirmedDeletion=True)["status"], 404)
        applied = self.call("release", **stop, confirmedDeletion=True)
        self.assertEqual(applied["job"]["previewId"], inspect_id)
        self.assertEqual(self.call("release", **stop, confirmedDeletion=True)["job"]["id"], stop["requestId"])
        self.assertFalse(self.call("job", id=inspect_id)["job"]["result"]["releaseEligible"])
        self.assertEqual(self.call("release", **{**stop, "requestId": str(uuid4())}, confirmedDeletion=True)["error"],
                         "release_already_attempted")
        self.finish(stop["requestId"], releaseState="deleted")
        self.assertEqual(self.call("job", id=stop["requestId"])["job"]["result"]["releaseState"], "deleted")
        self.assertEqual(self.call("handoff", launchId=launch)["release"]["state"], "released_at_readback")

    def test_project_isolation_and_unbound_owner_jobs(self):
        preview = self.preview("colab", plan("t4"))
        isolated = self.call("apply", project="beta", requestId=str(uuid4()), previewId=preview,
                             planId="t4", confirmed=True)
        self.assertEqual(isolated["status"], 404)
        self.assertEqual(self.call("job", id=preview, project="beta")["status"], 404)
        self.assertEqual(self.call("preview", project="beta", requestId=preview, provider="gcp")["error"],
                         "request_id_conflict")
        owner_launch = str(uuid4())
        jobs.enqueue({"kind": api.APPLY, "requestId": owner_launch, "previewId": preview, "planId": "t4",
                      "confirmed": True})
        self.assertEqual(self.call("apply", requestId=str(uuid4()), previewId=preview, planId="t4",
                                   confirmed=True)["error"], "request_or_preview_conflict")
        self.finish(owner_launch)
        self.assertEqual(self.call("handoff", launchId=owner_launch)["status"], 404)
        api.bind_existing("alpha", owner_launch)
        with self.assertRaisesRegex(api.RequestError, "ownership_conflict"):
            api.bind_existing("beta", owner_launch)
        self.assertEqual(self.call("applications", project="beta")["applications"], [])
        self.assertEqual(self.call("handoff", project="beta", launchId=owner_launch)["status"], 404)
        self.assertEqual(self.call("release", project="beta", requestId=str(uuid4()), launchId=owner_launch,
                                   confirmed=True)["status"], 404)

    def test_expired_unready_confirmation_and_result_projection(self):
        preview = self.preview("colab", plan("l4", "unavailable"), plan("t4"))
        result = self.call("job", id=preview)["job"]
        self.assertEqual(result["result"]["plans"][0]["status"], "unavailable")
        self.assertNotIn("detail", result["result"]["plans"][0])
        self.assertNotIn("lease", result)
        args = {"requestId": str(uuid4()), "previewId": preview, "planId": "l4", "confirmed": True}
        self.assertEqual(self.call("apply", **args)["error"], "plan_unavailable")
        with patch.object(api.time, "time", return_value=time.time() + jobs.PREVIEW_VALIDITY + 1):
            self.assertEqual(self.call("apply", **{**args, "planId": "t4"})["error"], "preview_expired")

    def test_concurrent_confirm_uses_one_original_queue_job(self):
        preview = self.preview("colab", plan("t4"))

        def submit(_):
            return self.call("apply", requestId=str(uuid4()), previewId=preview, planId="t4", confirmed=True)

        with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
            receipts = list(pool.map(submit, range(12)))
        ids = {receipt["job"]["id"] for receipt in receipts}
        self.assertEqual(len(ids), 1)
        with closing(jobs.connect()) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM jobs WHERE kind=?", (api.APPLY,)).fetchone()[0], 1)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM project_api_v1_jobs").fetchone()[0], 2)

    def test_legacy_release_updates_handoff_without_leaking_job_id(self):
        launch = self.launch("colab", "l4")
        legacy_stop = str(uuid4())
        jobs.enqueue({"kind": api.RELEASE, "requestId": legacy_stop, "launchId": launch, "confirmed": True})
        self.assertEqual(self.call("handoff", launchId=launch)["release"]["state"], "release_pending")
        self.finish(legacy_stop, success=False)
        self.assertEqual(self.call("handoff", launchId=launch)["use"]["status"], "reconcile_required")
        self.assertEqual(self.call("job", id=legacy_stop)["status"], 404)

    def test_busy_preview_and_atomic_insert(self):
        request_id = str(uuid4())
        args = {"requestId": request_id, "provider": "colab"}
        with patch.object(api, "bind", side_effect=api.sqlite3.OperationalError()):
            self.assertEqual(self.call("preview", **args)["status"], 503)
        self.assertEqual(self.call("preview", **args)["job"]["id"], request_id)
        self.assertEqual(self.call("preview", project="beta", provider="colab", requestId=str(uuid4()))["error"],
                         "provider_preview_busy")

    def test_subprocess_stdio_and_bad_frames(self):
        command = [sys.executable, "-B", str(HERE / "server.py"), "--db", str(self.db), "serve", "--project", "alpha"]
        for frame, expected in (
            (b'{"version":"v1","operation":"applications","arguments":{}}\n', None),
            (b'{"version":"v2","operation":"catalog","arguments":{}}\n', "unsupported_version"),
            (b'{"version":"v1","version":"v1","operation":"catalog","arguments":{}}\n', "invalid_request"),
            (b" " * 4096 + b"\n", "invalid_request"),
        ):
            process = subprocess.run(command, input=frame, capture_output=True, check=True)
            self.assertEqual(json.loads(process.stdout).get("error"), expected)

    def test_client_uses_no_remote_command_and_checks_project(self):
        with patch.object(client.subprocess, "run") as run:
            run.return_value.stdout = b'{"version":"v1","project":"alpha","ok":true}\n'
            client.exchange("ssh_config", "project-api", "alpha", "catalog", {})
            self.assertEqual(run.call_args.args[0][-1], "project-api")
            frame = json.loads(run.call_args.kwargs["input"])
            self.assertEqual(set(frame), {"version", "operation", "arguments"})
            with self.assertRaises(ValueError):
                client.exchange("ssh_config", "project-api", "beta", "catalog", {})
            with self.assertRaises(ValueError):
                client.exchange("ssh_config", "-oProxyCommand", "alpha", "catalog", {})


if __name__ == "__main__":
    unittest.main()
