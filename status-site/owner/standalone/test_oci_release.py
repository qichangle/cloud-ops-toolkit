"""Isolated owner queue and lifecycle tests. All OCI writes are fakes."""

from datetime import datetime, timezone
from pathlib import Path
import tempfile
import time
from types import SimpleNamespace as Item
from contextlib import closing
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

import jobs
import oci_lifecycle as lifecycle
import oci_release as release


PLAN = "oci-e2-micro-phx-ad2"
DOMAIN = "AbcD:PHX-AD-2"
BINDING = {"instanceId": "ocid1.instance.oc1.phx.testinstance",
           "bootVolumeId": "ocid1.bootvolume.oc1.phx.testvolume",
           "bootAttachmentId": "ocid1.bootvolumeattachment.oc1.phx.testattachment",
           "compartmentId": "ocid1.compartment.oc1..testcompartment",
           "imageId": "ocid1.image.oc1.phx.testimage", "availabilityDomain": DOMAIN}


class Queue(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        socket = root / "oci.sock"
        socket.touch()
        overrides = patch.multiple(jobs, DB=root / "jobs.db", QUEUE_PAUSE=root / "paused",
                                   OCI_WORKER_SOCKET=socket)
        overrides.start()
        self.addCleanup(overrides.stop)
        jobs.initialize()
        preview = jobs.enqueue({"kind": "launch-preview", "requestId": self.uid(),
                                "provider": "oci", "planId": PLAN})[1]["job"]
        self.finish(self.claim(preview), plans=[{"id": PLAN, "status": "ready", "label": "E2",
                                                 "detail": "PHX", "reason": "Ready", "cost": "OCI"}])
        launch = jobs.enqueue({"kind": "launch-confirm", "requestId": self.uid(), "confirmed": True,
                               "planId": PLAN, "previewId": preview["id"]})[1]["job"]
        self.finish(self.claim(launch), ociLaunchReceipt=BINDING)
        self.launch = launch["id"]

    def uid(self):
        return str(uuid4())

    def claim(self, job):
        self.assertIsNone(jobs.poll()["job"])
        claim = jobs.poll(executor="oci")
        self.assertEqual(claim["job"]["id"], job["id"])
        return claim

    def finish(self, claim, **fields):
        return jobs.worker_request({"action": "finish", "id": claim["job"]["id"], "lease": claim["lease"],
                                    "ok": True, "retryable": False, "summary": "OCI", **fields}, executor="oci")

    def preview(self, mode="delete-boot", **fields):
        return jobs.enqueue({"kind": "release-preview", "requestId": self.uid(), "releaseMode": mode,
                             "launchId": self.launch, **fields})[1]["job"]

    def confirmed_fields(self, preview, mode):
        return {"kind": "launch-stop", "confirmed": True, "requestId": self.uid(),
                "launchId": self.launch, "previewId": preview["id"], "releaseMode": mode}

    def ready(self, preview):
        claim = self.claim(preview)
        self.assertEqual(claim["job"]["ociLaunchReceipt"], BINDING)
        self.finish(claim, releaseState="ready", releaseTarget={"notPublic": BINDING},
                    releasePreview={"token": "secret-token", "expiresAt": int(time.time()) + 120})
        with closing(jobs.connect()) as db, db:
            row = db.execute("SELECT * FROM jobs WHERE id=?", (preview["id"],)).fetchone()
            public = jobs.public_job(row, int(time.time()))["result"]
        self.assertTrue(public["releaseEligible"])
        self.assertEqual(public["releaseMode"], preview["releaseMode"])
        self.assertNotIn("testvolume", str(public))
        self.assertNotIn("secret-token", str(public))
        self.assertEqual(public["releaseTarget"]["availabilityDomain"], "PHX-AD-2")

    def test_one_preview_one_mode_one_attempt_with_read_only_reconciliation(self):
        preview = self.preview()
        other = self.preview("retain-boot")
        self.assertNotEqual(other["id"], preview["id"])
        self.ready(preview)
        self.ready(other)
        with self.assertRaises(jobs.RequestError):
            jobs.enqueue(self.confirmed_fields(preview, "retain-boot"))
        fields = self.confirmed_fields(preview, "delete-boot")
        status, accepted = jobs.enqueue(fields)
        self.assertEqual(status, 202)
        self.assertEqual(jobs.enqueue(fields)[1]["job"]["id"], accepted["job"]["id"])
        with self.assertRaises(jobs.RequestError):
            jobs.enqueue(self.confirmed_fields(other, "retain-boot"))
        claim = self.claim(accepted["job"])
        self.assertEqual(claim["job"]["releasePreview"]["token"], "secret-token")
        with self.assertRaises(jobs.RequestError):
            self.preview(reconcile=True)
        with closing(jobs.connect()) as db, db:
            db.execute("UPDATE jobs SET lease_until=0 WHERE id=?", (accepted["job"]["id"],))
        self.assertIsNone(jobs.poll(executor="oci")["job"])
        with self.assertRaises(jobs.RequestError):
            self.preview()
        with self.assertRaises(jobs.RequestError):
            self.preview("retain-boot", reconcile=True)
        check = self.claim(self.preview(reconcile=True))
        self.assertTrue(check["job"]["reconcile"])
        self.assertNotIn("releasePreview", check["job"])
        with self.assertRaises(jobs.RequestError):
            self.finish(check, releaseState="ready",
                        releasePreview={"token": "invalid", "expiresAt": int(time.time()) + 120})
        self.finish(check, releaseState="verify_required", instanceState="TERMINATING", bootVolumeState="AVAILABLE")

    def test_expired_or_missing_provenance(self):
        preview = self.preview()
        self.ready(preview)
        with closing(jobs.connect()) as db, db:
            db.execute("UPDATE release_previews SET expires=0 WHERE preview_id=?", (preview["id"],))
        with self.assertRaises(jobs.RequestError):
            jobs.enqueue(self.confirmed_fields(preview, "delete-boot"))
        with closing(jobs.connect()) as db, db:
            db.execute("DELETE FROM oci_lifecycle_receipts WHERE job_id=?", (self.launch,))
        check = self.claim(self.preview())
        self.assertNotIn("ociLaunchReceipt", check["job"])
        with self.assertRaises(jobs.RequestError):
            self.finish(check, releaseState="ready",
                        releasePreview={"token": "invalid", "expiresAt": int(time.time()) + 120})

    def test_project_origin_never_becomes_owner_release_target(self):
        with closing(jobs.connect()) as db, db:
            db.execute("CREATE TABLE project_api_v1_jobs (job_id TEXT)")
            db.execute("INSERT INTO project_api_v1_jobs VALUES (?)", (self.launch,))
        with self.assertRaises(jobs.RequestError):
            self.preview()


class OCIExecution(unittest.TestCase):
    def setUp(self):
        self.compute, self.network, self.block = Mock(), Mock(), Mock()
        self.writer = ({}, BINDING["compartmentId"], "subnet", {PLAN: BINDING["imageId"]}, "key")
        self.job = {"kind": "release-preview", "id": str(uuid4()), "launchId": str(uuid4()), "executor": "oci",
                    "planId": PLAN, "releaseMode": "delete-boot", "ociLaunchReceipt": BINDING}
        self.checked = {"etag": "instance-etag", "bootEtag": "disk-etag"}
        for name, value in [("ComputeClient", self.compute), ("BlockstorageClient", self.block),
                            ("VirtualNetworkClient", self.network)]:
            override = patch.object(release.oci.core, name, return_value=value)
            override.start()
            self.addCleanup(override.stop)
        override = patch.object(release, "manifest", return_value=self.checked)
        self.manifest = override.start()
        self.addCleanup(override.stop)

    def run_job(self, modes=release.MODES):
        return release.execute(self.job, self.writer, modes, time.time() + 240)

    def accept_preview(self):
        preview = self.run_job()
        self.assertEqual(preview["releaseState"], "ready")
        self.job.update(kind="launch-stop", previewId=self.job["id"], id=str(uuid4()),
                        confirmed=True, releasePreview=preview["releasePreview"])

    def test_launch_receipt_requires_fresh_original_image_volume(self):
        now = datetime.now(timezone.utc)
        instance = Item(id=BINDING["instanceId"], availability_domain=DOMAIN,
                        compartment_id=BINDING["compartmentId"], time_created=now)
        attachment = Item(id=BINDING["bootAttachmentId"], instance_id=instance.id, availability_domain=DOMAIN,
                          boot_volume_id=BINDING["bootVolumeId"], compartment_id=instance.compartment_id,
                          lifecycle_state="ATTACHED", time_created=now)
        disk = Item(id=attachment.boot_volume_id, compartment_id=instance.compartment_id,
                    availability_domain=DOMAIN, image_id=BINDING["imageId"], source_details=None,
                    size_in_gbs=release.provider.BOOT_GB, lifecycle_state="AVAILABLE", time_created=now)
        self.block.get_boot_volume.return_value = Item(data=disk)
        with patch.object(release, "boot_attachments", return_value=[attachment]):
            self.assertEqual(release.capture_launch(self.compute, instance, disk.image_id,
                                                  self.block, time.time() + 60), BINDING)
            disk.source_details = Item(type="bootVolume")
            self.assertIsNone(release.capture_launch(self.compute, instance, disk.image_id,
                                                     self.block, time.time() + 60))

    def test_two_modes_are_bound_and_foreign_ad_is_blocked(self):
        self.accept_preview()
        self.job["releaseMode"] = "retain-boot"
        with self.assertRaisesRegex(lifecycle.EvidenceError, "confirmation_required"):
            self.run_job()
        self.job["ociLaunchReceipt"] = dict(BINDING, availabilityDomain="AbcD:PHX-AD-1")
        with self.assertRaisesRegex(lifecycle.EvidenceError, "no_evidence"):
            self.run_job()
        self.compute.terminate_instance.assert_not_called()
        self.block.delete_boot_volume.assert_not_called()

    def test_disabled_and_no_launch_evidence(self):
        with self.assertRaisesRegex(lifecycle.EvidenceError, "permission"):
            self.run_job(modes=set())
        self.job.pop("ociLaunchReceipt")
        with self.assertRaisesRegex(lifecycle.EvidenceError, "no_evidence"):
            self.run_job()
        self.assertFalse(self.compute.mock_calls)

    def test_replaced_or_reattached_disk_refused(self):
        attached = Item(id="replacement", instance_id=BINDING["instanceId"], availability_domain=DOMAIN,
                        boot_volume_id=BINDING["bootVolumeId"], compartment_id=BINDING["compartmentId"],
                        lifecycle_state="DETACHED")
        with patch.object(release, "boot_attachments", return_value=[attached]):
            with self.assertRaisesRegex(lifecycle.EvidenceError, "unsafe"):
                release.verify_attachments(self.compute, BINDING, attached=False)
        with patch.object(release, "boot_attachments", return_value=[]), patch.object(
                lifecycle, "list_all", return_value=(Item(data=[Item()]), "ok")):
            with self.assertRaisesRegex(lifecycle.EvidenceError, "unsafe"):
                release.verify_attachments(self.compute, BINDING, attached=False)

    def test_retain_dispatched_with_both_preservation_flags(self):
        self.job["releaseMode"] = "retain-boot"
        self.accept_preview()
        self.compute.terminate_instance.return_value = Item(status=204)
        with patch.object(release, "observe", return_value=("TERMINATED", "AVAILABLE", None)):
            result = self.run_job()
        args, kwargs = self.compute.terminate_instance.call_args
        self.assertEqual(args, (BINDING["instanceId"],))
        self.assertEqual(kwargs["if_match"], "instance-etag")
        self.assertTrue(kwargs["preserve_boot_volume"] and kwargs["preserve_data_volumes_created_at_launch"])
        self.assertEqual(result["releaseState"], "retained")
        self.block.delete_boot_volume.assert_not_called()

    def test_delete_only_bound_volume_after_instance_readback(self):
        self.accept_preview()
        self.compute.terminate_instance.return_value = Item(status=204)
        self.block.delete_boot_volume.return_value = Item(status=204)
        disk = Item(headers={"etag": "disk-etag"})
        with patch.object(release, "observe", side_effect=[("TERMINATED", "AVAILABLE", disk),
                                                           ("TERMINATED", "TERMINATED", None)]), patch.object(
                release, "verify_attachments") as verify, patch.object(release.time, "sleep"):
            result = self.run_job()
        verify.assert_called_once_with(self.compute, BINDING, attached=False)
        self.block.delete_boot_volume.assert_called_once()
        args, kwargs = self.block.delete_boot_volume.call_args
        self.assertEqual(args, (BINDING["bootVolumeId"],))
        self.assertEqual(kwargs["if_match"], "disk-etag")
        self.assertEqual((result["releaseState"], result["instanceState"], result["bootVolumeState"]),
                         ("deleted", "TERMINATED", "TERMINATED"))

    def test_changed_disk_stays_retained_and_uncertain_termination_does_not_delete(self):
        self.accept_preview()
        self.compute.terminate_instance.return_value = Item(status=204)
        disk = Item(headers={"etag": "changed-disk"})
        with patch.object(release, "observe", return_value=("TERMINATED", "AVAILABLE", disk)), patch.object(
                release, "verify_attachments"):
            self.assertEqual(self.run_job()["releaseState"], "disk_remaining")
            self.compute.terminate_instance.side_effect = OSError("network")
            self.assertEqual(self.run_job()["releaseState"], "disk_remaining")
        self.block.delete_boot_volume.assert_not_called()
        self.job["reconcile"] = True
        with patch.object(release, "observe", return_value=("TERMINATED", "AVAILABLE", disk)):
            self.assertEqual(self.run_job(modes=set())["releaseState"], "disk_remaining")
        self.assertEqual(self.compute.terminate_instance.call_count, 2)
        self.block.delete_boot_volume.assert_not_called()


if __name__ == "__main__":
    unittest.main()
