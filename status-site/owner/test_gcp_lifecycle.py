"""Exercise Google lifecycle routes with an isolated receipt DB and fake HTTP."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, nullcontext
from copy import deepcopy
from datetime import datetime
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch
from uuid import uuid4

import gcp_lifecycle as lifecycle
import gcp_provision as provision
from gcp_plans import PLANS


DISPATCH_STARTED = datetime.fromisoformat("2026-12-01T21:51:13.813744+00:00")


class Cloud:
    project = "private-test-project"
    instance_id = "8765432109876543210"
    disk_id = "2345678901234567890"
    profile = PLANS["gcp-e2-micro-us-west1-a"]
    image = f"{provision.IMAGE_ROOT}/debian-12-bookworm-v20261101"

    def __init__(self, launch_id):
        self.launch_id = launch_id
        self.base = provision._project_path(self.project)
        self.zone = f"{self.base}/zones/{self.profile.zone}"
        self.name = f"owner-{launch_id.replace('-', '')}"
        self.vm_name = f"{self.zone}/instances/{self.name}"
        self.disk_name = f"{self.zone}/disks/{self.name}"
        self.vm_path = f"{self.zone}/instances/{self.instance_id}"
        self.disk_path = f"{self.zone}/disks/{self.disk_id}"
        body = provision._instance_body(self.base, self.zone, self.image, self.name, launch_id, self.profile)
        self.vm = {**body, "id": self.instance_id, "zone": self.zone, "selfLink": self.vm_name,
                   "creationTimestamp": "2026-12-01T21:51:14.289Z",
                   "status": "RUNNING", "disks": [{"source": self.disk_name, "boot": True, "autoDelete": True,
                                                  "mode": "READ_WRITE", "type": "PERSISTENT"}]}
        self.vm["networkInterfaces"][0]["networkIP"] = "10.20.30.40"
        self.disk = {"id": self.disk_id, "zone": self.zone, "selfLink": self.disk_name, "name": self.name,
                     "description": f"owner-job:{launch_id}", "status": "READY", "users": [self.vm_name],
                     "type": f"{self.zone}/diskTypes/pd-standard", "sourceImage": self.image, "sizeGb": "10",
                     "creationTimestamp": "2026-12-01T13:51:14.298-08:00",
                     "lastAttachTimestamp": "2026-12-01T21:51:14.977Z"}
        self.instance = deepcopy(self.vm)
        self.boot = deepcopy(self.disk)
        self.replacement = None
        self.insert = self.operation("insert", launch_id) if self.instance else None
        self.delete = None
        self.granted = True
        self.delete_mode = "success"
        self.insert_mode = "success"
        self.requests = []

    def operation(self, kind, request_id):
        return {"name": f"operation-{kind}", "operationType": kind, "clientOperationId": request_id,
                "targetId": self.instance_id, "targetLink": self.vm_name, "status": "DONE", "zone": self.zone,
                "insertTime": "2026-12-01T21:51:14.341Z", "endTime": "2026-12-01T21:51:19.000Z"}

    def request(self, session, method, url, deadline, *, params=None, json=None, **kwargs):
        path = url.removeprefix(provision.COMPUTE)
        self.requests.append((method, path, params))
        if method == "POST" and path == f"{self.zone}/instances":
            if self.insert_mode == "unobserved":
                raise provision._ApiError()
            self.instance, self.boot = deepcopy(self.vm), deepcopy(self.disk)
            self.insert = self.operation("insert", params["requestId"])
            if self.insert_mode in {"timeout", "delayed"}:
                raise provision._ApiError()
            return self.insert
        if method == "POST" and path == f"{self.vm_name}/testIamPermissions":
            return {"permissions": json["permissions"] if self.granted else []}
        if method == "DELETE" and path == self.vm_path:
            if self.delete_mode == "denied":
                raise provision._ApiError(403)
            self.instance = None
            if self.delete_mode != "disk_left":
                self.boot = None
            self.delete = self.operation("delete", params["requestId"])
            if self.delete_mode == "timeout":
                self.delete = None
                raise provision._ApiError()
            if self.delete_mode == "wrong_operation":
                self.delete["targetId"] = "4321"
            if self.delete_mode == "pending":
                return {**self.delete, "status": "RUNNING"}
            return self.delete
        if method == "GET" and path in {self.vm_name, self.vm_path, self.disk_name, self.disk_path}:
            if path in {self.vm_name, self.vm_path}:
                resource = self.instance if path == self.vm_path else (self.instance or self.replacement)
            else:
                resource = self.boot
            if resource is None:
                raise provision._ApiError(404)
            if resource == "denied":
                raise provision._ApiError(403)
            return deepcopy(resource)
        if method == "GET" and path == f"{self.zone}/operations":
            return {"items": [op for op in (self.insert, self.delete) if op and
                              not (op is self.insert and self.insert_mode == "delayed") and
                              params["filter"] == f"clientOperationId = {op['clientOperationId']}"]}
        if method == "GET" and self.delete and path == f"{self.zone}/operations/{self.delete['name']}":
            return deepcopy(self.delete)
        raise AssertionError((method, path, params))

    @property
    def deletes(self):
        return [row for row in self.requests if row[0] == "DELETE"]

    @property
    def inserts(self):
        return [row for row in self.requests if row[:2] == ("POST", f"{self.zone}/instances")]


class LifecycleTest(unittest.TestCase):
    def setUp(self):
        self.launch_id = str(uuid4())
        self.cloud = Cloud(self.launch_id)
        self.plan = provision._option(self.cloud.profile, "ready")
        self.release_id = str(uuid4())
        temp = self.enterContext(tempfile.TemporaryDirectory())
        self.state = Path(temp) / "lifecycle.sqlite3"
        self.enterContext(patch.object(lifecycle, "_state_path", return_value=self.state))
        self.enterContext(patch.object(provision, "_session", return_value=nullcontext(object())))
        self.enterContext(patch.object(provision, "_local_project", return_value=self.cloud.project))
        self.enterContext(patch.object(provision, "_request", side_effect=self.cloud.request))
        self.enterContext(patch.object(lifecycle, "RELEASE_TIMEOUT", 0))
        clock = self.enterContext(patch.object(lifecycle, "datetime"))
        clock.now.return_value = DISPATCH_STARTED

    def receipt(self):
        c = self.cloud
        lifecycle.save_evidence(self.launch_id, c.project, c.profile.id, c.instance_id, c.disk_id, "operation-insert")

    def inspect(self, guard=True):
        return provision.inspect(self.plan, self.launch_id, {}, attachments_frozen=guard)

    def stop(self, preview, guard=True, release_id=None):
        return provision.stop(self.plan, self.launch_id, {}, preview=preview,
                              release_job_id=release_id or self.release_id, attachments_frozen=guard)

    def dispatch(self, launch_id=None):
        c = self.cloud
        return lifecycle.claim_insert(launch_id or self.launch_id, c.project, c.profile.id, c.image)

    def launch_without_preflight(self):
        c = self.cloud
        with (patch.object(provision, "_preflight", return_value={c.profile.id: (c.zone, c.image, {}, {})}),
              patch.object(provision, "_plan_quota")):
            return provision.launch(self.plan, self.launch_id, {})

    def legacy_claim(self):
        c = self.cloud
        with closing(sqlite3.connect(self.state)) as db, db:
            db.executescript("""
                CREATE TABLE launches (
                    launch_id TEXT PRIMARY KEY, project TEXT NOT NULL, plan_id TEXT NOT NULL,
                    instance_id TEXT NOT NULL, disk_id TEXT NOT NULL, operation TEXT NOT NULL
                );
                CREATE TABLE inserts (launch_id TEXT PRIMARY KEY, project TEXT NOT NULL, plan_id TEXT NOT NULL);
            """)
            db.execute("INSERT INTO inserts VALUES (?, ?, ?)", (self.launch_id, c.project, c.profile.id))

    def test_requires_private_original_evidence_and_it_cannot_be_rebound(self):
        self.assertEqual(self.inspect()["status"], "no_evidence")
        self.assertFalse(self.state.exists())
        self.receipt()
        self.receipt()
        with self.assertRaises(lifecycle.EvidenceError):
            lifecycle.save_evidence(self.launch_id, self.cloud.project, self.cloud.profile.id,
                                    "111", self.cloud.disk_id, "operation-insert")
        with patch.object(provision, "_local_project", return_value="changed-project"):
            self.assertEqual(self.inspect()["status"], "unsafe")
        self.assertEqual(self.cloud.requests, [])

    def test_live_permission_and_topology_guard_have_distinct_statuses(self):
        self.receipt()
        self.assertEqual(self.inspect(guard=False)["status"], "guard_required")
        self.cloud.granted = False
        self.assertEqual(self.inspect()["status"], "permission")
        self.assertEqual(self.cloud.deletes, [])

    def test_release_requires_bound_current_preview_and_distinct_confirmation(self):
        self.receipt()
        preview = self.inspect()["releasePreview"]
        self.assertEqual(self.stop(None)["status"], "confirmation_required")
        self.assertEqual(self.stop({**preview, "token": "a" * 64})["status"], "confirmation_required")
        self.assertEqual(self.stop(preview, release_id=self.launch_id)["status"], "confirmation_required")
        with patch.object(lifecycle, "time", return_value=preview["expiresAt"]):
            self.assertEqual(self.stop(preview)["status"], "confirmation_required")
        self.assertEqual(self.stop(preview, guard=False)["status"], "guard_required")
        self.assertEqual(self.cloud.deletes, [])

    def test_one_numeric_delete_and_both_numeric_reads_after_it(self):
        self.receipt()
        preview = self.inspect()["releasePreview"]
        result = self.stop(preview)
        self.assertEqual((result["status"], result["instance"], result["bootDisk"], result["operation"]),
                         ("deleted", "absent", "absent", "done"))
        self.assertNotIn(self.cloud.project, str(result))
        self.assertNotIn(self.cloud.instance_id, str(result))
        mutation, = self.cloud.deletes
        self.assertEqual(mutation, ("DELETE", self.cloud.vm_path,
                                    {"requestId": self.release_id, "fields": provision.OP_FIELDS}))
        self.assertEqual([row[1] for row in self.cloud.requests[self.cloud.requests.index(mutation) + 1:]],
                         [self.cloud.vm_path, self.cloud.disk_path])
        self.assertEqual(self.stop(preview, release_id=str(uuid4()))["status"], "deleted")
        self.assertEqual(len(self.cloud.deletes), 1)

    def test_replacement_or_attachment_changes_after_preview_block_release(self):
        self.receipt()
        preview = self.inspect()["releasePreview"]
        self.cloud.instance["disks"].append({"source": "other-disk", "autoDelete": True})
        self.assertEqual(self.stop(preview)["status"], "unsafe")
        self.cloud.instance = deepcopy(self.cloud.vm)
        self.cloud.boot["users"].append("/instances/other-user")
        self.assertEqual(self.stop(preview)["status"], "unsafe")
        self.cloud.boot = deepcopy(self.cloud.disk)
        self.cloud.boot["id"] = "4444"
        self.assertEqual(self.stop(preview)["status"], "unsafe")
        self.cloud.boot = deepcopy(self.cloud.disk)
        self.cloud.boot["lastDetachTimestamp"] = "2026-12-01T21:52:00Z"
        self.assertEqual(self.stop(preview)["status"], "unsafe")
        self.cloud.boot = deepcopy(self.cloud.disk)
        self.cloud.instance = None
        self.cloud.replacement = {**self.cloud.vm, "id": "5555"}
        self.assertEqual(self.stop(preview)["status"], "not_observed")
        self.assertEqual(self.cloud.deletes, [])

    def test_timeout_reads_both_ids_without_claiming_operation_success(self):
        self.receipt()
        self.cloud.delete_mode = "timeout"
        result = self.stop(self.inspect()["releasePreview"])
        self.assertEqual(result["status"], "deleted")
        self.assertEqual(result["operation"], "unknown")
        self.assertEqual(len(self.cloud.deletes), 1)

    def test_running_delete_operation_is_reconciled_by_read(self):
        self.receipt()
        self.cloud.delete_mode = "pending"
        result = self.stop(self.inspect()["releasePreview"])
        self.assertEqual((result["status"], result["operation"]), ("deleted", "done"))
        self.assertIn(("GET", f"{self.cloud.zone}/operations/operation-delete", {"fields": provision.OP_FIELDS}),
                      self.cloud.requests)
        self.assertEqual(len(self.cloud.deletes), 1)

    def test_delete_rejection_retains_single_dispatch_and_reports_live_resources(self):
        self.receipt()
        self.cloud.delete_mode = "denied"
        preview = self.inspect()["releasePreview"]
        result = self.stop(preview)
        self.assertEqual((result["status"], result["instance"], result["bootDisk"]),
                         ("rejected", "present", "present"))
        self.assertFalse(self.stop(preview)["ok"])
        self.assertEqual(len(self.cloud.deletes), 1)

    def test_concurrent_dispatch_claim_is_unique_per_original_launch(self):
        self.receipt()
        requests = [str(uuid4()) for _ in range(8)]
        with ThreadPoolExecutor(max_workers=4) as workers:
            claims = list(workers.map(lambda request: lifecycle._claim_release(self.launch_id, request), requests))
        self.assertEqual(sum(claims), 1)
        self.assertEqual(lifecycle._release_request(self.launch_id), requests[claims.index(True)])

    def test_residual_disk_is_never_touched_and_operation_mismatch_blocks_success(self):
        self.receipt()
        self.cloud.delete_mode = "disk_left"
        result = self.stop(self.inspect()["releasePreview"])
        self.assertEqual((result["status"], result["bootDisk"]), ("disk_remaining", "present"))
        self.assertEqual(self.inspect()["status"], "disk_remaining")
        self.cloud.boot = "denied"
        self.assertEqual(self.inspect()["bootDisk"], "unknown")
        self.cloud.delete["targetId"] = "1234"
        self.assertEqual(self.inspect()["status"], "verify_required")
        self.assertEqual(len(self.cloud.deletes), 1)

    def test_launch_accepts_boot_disk_created_43_ms_before_insert_time(self):
        c = self.cloud
        c.instance = c.boot = c.insert = None
        outcome = self.launch_without_preflight()
        self.assertTrue(outcome["ok"], outcome)
        self.assertNotIn(c.project, str(outcome))
        evidence = lifecycle.load_evidence(self.launch_id)
        self.assertEqual((evidence.instance_id, evidence.disk_id), (c.instance_id, c.disk_id))
        self.assertEqual(len(c.inserts), 1)

    def test_launch_timeout_reconciles_and_commits_original_ids_once(self):
        c = self.cloud
        c.instance = c.boot = c.insert = None
        c.insert_mode = "timeout"
        outcome = self.launch_without_preflight()
        self.assertTrue(outcome["ok"], outcome)
        self.assertNotIn(c.project, str(outcome))
        evidence = lifecycle.load_evidence(self.launch_id)
        self.assertEqual((evidence.instance_id, evidence.disk_id), (c.instance_id, c.disk_id))
        self.assertTrue(provision.launch(self.plan, self.launch_id, {})["ok"])
        self.assertEqual(len(c.inserts), 1)

    def test_delayed_operation_uses_original_dispatch_in_read_only_reconciliation(self):
        c = self.cloud
        c.instance = c.boot = c.insert = None
        c.insert_mode = "delayed"
        self.assertFalse(self.launch_without_preflight()["ok"])
        self.assertIsNone(lifecycle.load_evidence(self.launch_id))
        binding = lifecycle.insert_binding(self.launch_id)
        self.assertEqual((binding.dispatch_started_at, binding.image_path), (DISPATCH_STARTED.isoformat(), c.image))
        c.insert_mode = "success"
        with patch.object(lifecycle.datetime, "now", side_effect=AssertionError("must use original dispatch")):
            self.assertEqual(lifecycle.launch_status(self.plan, self.launch_id, {})["status"], "running")
        evidence = lifecycle.load_evidence(self.launch_id)
        self.assertEqual((evidence.instance_id, evidence.disk_id, evidence.insert_operation),
                         (c.instance_id, c.disk_id, "operation-insert"))
        self.assertEqual(len(c.inserts), 1)

    def test_unready_instance_or_unmarked_disk_never_adopted(self):
        self.dispatch()
        self.cloud.instance["status"] = "TERMINATED"
        self.assertEqual(lifecycle.launch_status(self.plan, self.launch_id, {})["status"], "unknown")
        self.cloud.instance["status"] = "RUNNING"
        self.cloud.boot["description"] = "existing unrelated disk"
        self.assertEqual(lifecycle.launch_status(self.plan, self.launch_id, {})["status"], "unknown")
        self.cloud.boot = {**self.cloud.disk, "creationTimestamp": "2026-12-02T15:30:01.000-08:00"}
        self.assertEqual(lifecycle.launch_status(self.plan, self.launch_id, {})["status"], "unknown")
        self.assertIsNone(lifecycle.load_evidence(self.launch_id))
        self.assertTrue(all(row[0] == "GET" for row in self.cloud.requests))

    def test_reconciliation_rejects_older_replaced_or_detached_disks(self):
        c = self.cloud
        self.dispatch()
        cases = (
            {"creationTimestamp": "2026-12-01T21:51:13.813700Z"},
            {"id": "4444", "lastAttachTimestamp": "2026-12-01T21:51:19.001Z"},
            {"lastDetachTimestamp": "2026-12-01T21:51:15Z"},
            {"lastAttachTimestamp": None},
            {"lastAttachTimestamp": "2026-12-01T21:51:14.297Z"},
            {"sourceImage": f"{provision.IMAGE_ROOT}/debian-12-bookworm-v20261102"},
            {"users": []},
        )
        for change in cases:
            with self.subTest(change=change):
                c.boot = {**c.disk, **change}
                self.assertEqual(lifecycle.launch_status(self.plan, self.launch_id, {})["status"], "unknown")
                self.assertIsNone(lifecycle.load_evidence(self.launch_id))
        self.assertTrue(all(row[0] == "GET" for row in c.requests))

    def test_reconciliation_rejects_replacement_instance_and_wrong_insert_identity(self):
        c = self.cloud
        self.dispatch()
        c.instance["id"] = "5555"
        self.assertEqual(lifecycle.launch_status(self.plan, self.launch_id, {})["status"], "unknown")
        c.instance = deepcopy(c.vm)
        c.insert["operationType"] = "attachDisk"
        self.assertEqual(lifecycle.launch_status(self.plan, self.launch_id, {})["status"], "unknown")
        c.insert["clientOperationId"] = str(uuid4())
        self.assertEqual(lifecycle.launch_status(self.plan, self.launch_id, {})["status"], "not_observed")
        self.assertIsNone(lifecycle.load_evidence(self.launch_id))
        self.assertTrue(all(row[0] == "GET" for row in c.requests))

    def test_legacy_claim_cannot_adopt_disk_or_reopen_insert(self):
        self.legacy_claim()
        self.assertEqual(lifecycle.launch_status(self.plan, self.launch_id, {})["status"], "no_evidence")
        self.assertFalse(provision.launch(self.plan, self.launch_id, {})["ok"])
        self.assertEqual(self.cloud.requests, [])
        self.assertIsNone(lifecycle.load_evidence(self.launch_id))
        with closing(sqlite3.connect(self.state)) as db:
            self.assertIsNone(db.execute("SELECT name FROM sqlite_master WHERE name='insert_dispatches'").fetchone())

    def test_concurrent_schema_upgrade_preserves_legacy_claim_and_one_new_dispatch(self):
        self.legacy_claim()
        new_id = str(uuid4())
        attempts = [new_id, self.launch_id] * 6
        with ThreadPoolExecutor(max_workers=8) as workers:
            claims = list(workers.map(self.dispatch, attempts))
        winner, = (claim for claim in claims if claim is not None)
        self.assertEqual(winner, lifecycle.insert_binding(new_id))
        self.assertEqual(winner.dispatch_started_at, DISPATCH_STARTED.isoformat())
        self.assertIsNone(lifecycle.insert_binding(self.launch_id).dispatch_started_at)
        with closing(sqlite3.connect(self.state)) as db:
            self.assertEqual(db.execute("SELECT launch_id FROM insert_dispatches").fetchall(), [(new_id,)])

    def test_unobserved_insert_can_be_checked_again_without_resubmission(self):
        c = self.cloud
        c.instance = c.boot = c.insert = None
        c.insert_mode = "unobserved"
        checks = {c.profile.id: (c.zone, c.image, {}, {})}
        with (patch.object(provision, "_preflight", return_value=checks),
              patch.object(provision, "_plan_quota")):
            self.assertFalse(provision.launch(self.plan, self.launch_id, {})["ok"])
            self.assertFalse(provision.launch(self.plan, self.launch_id, {})["ok"])
        self.assertEqual(lifecycle.launch_status(self.plan, self.launch_id, {})["status"], "not_observed")
        self.assertEqual(len([row for row in c.requests if row[:2] == ("POST", f"{c.zone}/instances")]), 1)

    def test_preexisting_named_disk_blocks_insert(self):
        c = self.cloud
        c.instance = c.insert = None
        checks = {c.profile.id: (c.zone, c.image, {}, {})}
        with patch.object(provision, "_preflight", return_value=checks):
            self.assertFalse(provision.launch(self.plan, self.launch_id, {})["ok"])
        self.assertTrue(all(row[0] == "GET" for row in c.requests))
        self.assertIsNone(lifecycle.load_evidence(self.launch_id))

    def test_connection_requires_running_original_private_nic(self):
        self.receipt()
        result = lifecycle.private_connection(self.plan, self.launch_id, {})
        self.assertEqual((result["status"], result["internalIp"]), ("prerequisites_required", "10.20.30.40"))
        self.cloud.instance["networkInterfaces"][0]["accessConfigs"] = [{}]
        self.assertEqual(lifecycle.private_connection(self.plan, self.launch_id, {})["status"], "unavailable")


if __name__ == "__main__":
    unittest.main()
