"""Validate the projection and independent expiry of queue inventory sources."""

from datetime import datetime, timedelta, timezone
from contextlib import closing
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import jobs
import phoenix_cloud


class PhoenixCloud(unittest.TestCase):
    def setUp(self):
        path = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.inputs = {name: path / f"{name}.json" for name in ("gcp", "colab")}
        self.publish = path / "phoenix-cloud.json"
        self.enterContext(patch.object(jobs, "PHOENIX_CLOUD", self.publish))
        self.now = datetime.now(timezone.utc).replace(microsecond=0)
        self.enterContext(patch.object(jobs.time, "time", return_value=self.now.timestamp()))
        self.vm = {"id": "1234567890123456789", "name": "a1-observed", "state": "RUNNING",
                   "location": "us-west1-a", "spec": "e2-micro", "privateIP": "10.0.0.9"}
        self.windows = {"updated": self.now.isoformat(), "targets": [
            {"account": "gcp-main", "name": "windows-observed", "zone": "us-west1-a",
             "expectedId": "123", "state": "RUNNING"}],
             "domains": [{"domain": "example.invalid", "account": "registrar"}]}

    def sources(self, gcp="ok", colab="ok", age=0, *, rows=None):
        at = (self.now - timedelta(seconds=age)).isoformat()
        inventory = {"vms": [self.vm] if rows is None else rows, "storage": {"count": 1, "gib": 10},
                     "billingEnabled": True, "project": "private-project"}
        metrics = {"at": at, "status": "ok", "balance": 81.25, "rate": 0, "active": 0,
                   "devices": [], "eligibleGpus": ["T4"], "eligibleTpus": None,
                   "account": "personal-account"}
        for name, status, fields in (
                ("gcp", gcp, {"inventory": inventory,
                              "allowance": {"billing": {"currency": "USD", "accountOpen": True,
                                                        "billingAccount": "secret-account"},
                                            "actualSpend": {"value": 9}}}),
                ("colab", colab, {"metrics": metrics})):
            self.inputs[name].write_text(json.dumps({"schemaVersion": 1, "status": status,
                                                    "updatedAt": at, "lastSuccessAt": at, **fields}))
        result = phoenix_cloud.project(self.inputs, self.now)
        self.publish.write_text(json.dumps(result))
        return result

    def test_fresh_phoenix_with_expired_windows_domains(self):
        self.windows["updated"] = (self.now - timedelta(hours=1)).isoformat()
        projected = self.sources()
        self.assertEqual(projected["colab"]["metrics"]["balance"], 81.25)
        self.assertEqual(projected["gcp"]["cloud"]["billing"], {"currency": "USD", "accountOpen": True})
        self.assertNotIn("10.0.0.9", self.publish.read_text())
        self.assertNotIn('"account"', self.publish.read_text())
        with patch.object(jobs.manage, "bridge", return_value=self.windows) as bridge:
            inventory = jobs.inventory_view("gcp-stop")
            bridge.assert_not_called()
            self.assertEqual(inventory["targets"][0]["expectedId"], self.vm["id"])
            self.assertEqual(jobs.inventory_view()["domains"], {})
            self.assertIsNone(jobs.inventory_view(jobs.DNS_PREVIEW))

    def test_authorization_required_and_expiry_do_not_overwrite_windows(self):
        for expected, settings in (
                ("authorization-required", {"gcp": "authorization-required", "colab": "authorization-required"}),
                ("stale", {"age": 181})):
            with self.subTest(expected=expected):
                result = self.sources(**settings)
                self.assertEqual(result["gcp"]["status"], expected)
                self.assertEqual(result["colab"]["status"], expected)
                self.assertIsNone(result["gcp"]["cloud"])
                self.assertIsNone(result["colab"]["metrics"])
                with patch.object(jobs.manage, "bridge", return_value=self.windows):
                    view = jobs.inventory_view()
                    self.assertEqual(view["targets"], self.windows["targets"])
                    self.assertEqual(view["domains"], {"example.invalid": "registrar"})

    def test_a1_is_independent_of_bridge_failure_and_validates_empty_partial(self):
        self.sources(gcp="partial", rows=[])
        with patch.object(jobs.manage, "bridge", side_effect=jobs.RequestError(503, "unavailable")) as bridge:
            self.assertEqual(jobs.inventory_view("gcp-stop")["targets"], [])
            bridge.assert_not_called()
        self.sources(gcp="partial", rows=[self.vm, self.vm])
        with patch.object(jobs.manage, "bridge", return_value=self.windows):
            self.assertEqual(jobs.inventory_view("gcp-stop")["targets"], self.windows["targets"])

    def test_projection_stall_expires_in_jobs_consumer(self):
        self.sources()
        later = self.now.timestamp() + 181
        with (patch.object(jobs.time, "time", return_value=later),
              patch.object(jobs.manage, "bridge", return_value=self.windows)):
            self.assertEqual(jobs.inventory_view("gcp-stop")["targets"], self.windows["targets"])
            self.windows["updated"] = (self.now - timedelta(hours=1)).isoformat()
            self.assertIsNone(jobs.inventory_view("gcp-stop"))
            self.assertIsNone(jobs.inventory_view())

    def test_power_rechecks_immutable_identity_at_claim(self):
        from uuid import uuid4

        with (patch.object(jobs, "DB", self.publish.parent / "jobs.db"),
              patch.object(jobs.manage, "bridge", side_effect=jobs.RequestError(503, "unavailable")) as bridge):
            jobs.initialize()
            self.sources()
            request = {"kind": "gcp-stop", "confirmed": True, "requestId": str(uuid4()),
                       "account": "gcp-main", "name": self.vm["name"], "zone": self.vm["location"],
                       "expectedId": "999"}
            with self.assertRaises(jobs.RequestError) as caught:
                jobs.enqueue(request)
            self.assertEqual(caught.exception.code, "target_changed")
            request["expectedId"] = self.vm["id"]
            self.assertEqual(jobs.enqueue(request)[0], 202)
            self.vm["id"] = "1234"
            self.sources()
            self.assertIsNone(jobs.poll()["job"])
            with closing(jobs.connect()) as db:
                row = db.execute("SELECT status, attempts FROM jobs WHERE id=?", (request["requestId"],)).fetchone()
                self.assertEqual(tuple(row), ("failed", 0))
            bridge.assert_not_called()


if __name__ == "__main__":
    unittest.main()
