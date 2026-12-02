import json
from contextlib import closing
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from types import SimpleNamespace as NS
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

import oci_lifecycle as lifecycle


class LifecycleTests(unittest.TestCase):
    def setUp(self):
        uid = uuid4()
        self.job = dict(id=str(uid), plan="oci-e5-2ocpu-16gb-phx-ad2",
                        outcome="unconfirmed", name=f"owner-vm-{uid.hex}")
        self.image = "fixed-image"
        self.item = NS(id="instance-a", display_name=self.job["name"], compartment_id="scope",
                       image_id=self.image, availability_domain="test:PHX-AD-2", shape="VM.Standard.E5.Flex",
                       shape_config=NS(ocpus=2, memory_in_gbs=16), lifecycle_state="RUNNING",
                       freeform_tags={"owner-job": self.job["id"], "owner-plan": self.job["plan"]})
        self.compute, self.network = Mock(), Mock()
        self.compute.list_instances.return_value = NS(data=[self.item])
        self.compute.get_instance.return_value = NS(data=self.item, headers={"etag": "version-1"})
        self.compute.list_volume_attachments.return_value = NS(data=[])
        self.compute.list_boot_volume_attachments.return_value = NS(data=[
            NS(id="boot-attachment", instance_id=self.item.id, boot_volume_id="boot-a", lifecycle_state="ATTACHED")])
        self.compute.list_vnic_attachments.return_value = NS(data=[
            NS(id="nic-attachment", instance_id=self.item.id, vnic_id="nic-a", lifecycle_state="ATTACHED")])
        self.network.get_vnic.return_value = NS(data=NS(id="nic-a", is_primary=True, private_ip="10.0.0.2", public_ip=None))
        pager = patch.object(lifecycle.oci.pagination, "list_call_get_all_results", side_effect=lambda f, *a, **k: f(*a, **k))
        pager.start()
        self.addCleanup(pager.stop)

    def reconcile(self):
        return lifecycle.reconcile(self.compute, self.network, self.job, "scope", {self.job["plan"]: self.image})

    def test_unique_reconciliation_and_observed_connection(self):
        result = self.reconcile()
        self.assertEqual((result["status"], result["state"]), ("matched", "RUNNING"))
        self.assertEqual(result["bootVolumes"]["items"][0]["id"], "boot-a")
        self.assertEqual(result["vnics"]["items"][0]["privateIp"], "10.0.0.2")
        self.compute.terminate_instance.assert_not_called()

    def test_renamed_duplicate_tag_blocks_reclamation(self):
        self.compute.list_instances.return_value.data.append(
            NS(id="instance-b", display_name="renamed", freeform_tags={"owner-job": self.job["id"]}))
        evidence = self.reconcile()
        self.assertEqual(evidence["status"], "ambiguous")
        with self.assertRaises(lifecycle.EvidenceError):
            lifecycle.prepare(evidence, self.item.id, 1000)
        self.compute.get_instance.assert_not_called()

    def test_scope_or_tag_mismatch_and_unreadable_disk_fail_closed(self):
        self.item.compartment_id = "other"
        self.assertEqual(self.reconcile()["status"], "binding_mismatch")
        self.item.compartment_id = "scope"
        self.compute.list_boot_volume_attachments.side_effect = OSError("fixture")
        evidence = self.reconcile()
        self.assertEqual(evidence["bootVolumes"]["status"], "unconfirmed")
        with self.assertRaises(lifecycle.EvidenceError):
            lifecycle.prepare(evidence, self.item.id, 1000)

    def test_confirmation_binds_resources_and_sends_one_conditional_request(self):
        evidence = self.reconcile()
        token, _ = lifecycle.prepare(evidence, self.item.id, 1000)
        for changed, now in ((dict(evidence, etag="different"), 1001), (evidence, 1300)):
            with self.assertRaises(lifecycle.EvidenceError):
                lifecycle.reclaim(self.compute, changed, self.item.id, token, now)
        self.compute.terminate_instance.assert_not_called()
        self.compute.terminate_instance.return_value = NS(status=204)
        self.assertEqual(lifecycle.reclaim(self.compute, evidence, self.item.id, token, 1001)["status"],
                         "termination_accepted")
        self.compute.terminate_instance.assert_called_once()
        options = self.compute.terminate_instance.call_args.kwargs
        self.assertEqual(options["if_match"], "version-1")
        self.assertTrue(options["preserve_boot_volume"])
        self.assertTrue(options["preserve_data_volumes_created_at_launch"])

    def test_only_attempted_panel_jobs_from_readonly_ledger(self):
        preview = str(uuid4())
        payload = json.dumps(dict(provider="oci", planId=self.job["plan"], previewId=preview,
                                  plan={"id": self.job["plan"], "status": "ready"}))
        with TemporaryDirectory() as directory:
            path = Path(directory) / "jobs.db"
            with closing(sqlite3.connect(path)) as db, db:
                db.execute("CREATE TABLE jobs (id, kind, attempts, status, payload, result, preview_id, created, updated)")
                db.execute("INSERT INTO jobs VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                           (self.job["id"], "launch-confirm", 1, "failed", payload,
                            json.dumps({"ok": False, "summary": lifecycle.provider.UNKNOWN}), preview, 99, 100))
            self.assertEqual(lifecycle.load_job(path, self.job["id"])["outcome"], "unconfirmed")
            with closing(sqlite3.connect(path)) as db, db:
                db.execute("UPDATE jobs SET status='succeeded', result=?", (json.dumps({"ok": True}),))
            self.assertEqual(lifecycle.load_job(path, self.job["id"])["outcome"], "accepted")
            with closing(sqlite3.connect(path)) as db, db:
                db.execute("UPDATE jobs SET attempts=0")
            with self.assertRaises(lifecycle.EvidenceError):
                lifecycle.load_job(path, self.job["id"])


if __name__ == "__main__":
    unittest.main()
