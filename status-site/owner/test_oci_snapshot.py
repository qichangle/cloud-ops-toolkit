from types import SimpleNamespace as Row
from time import monotonic
import unittest
from unittest.mock import Mock, patch

import oci_snapshot as provider


class InventoryPaginationTests(unittest.TestCase):
    def test_reads_each_page_without_sdk_wrapper(self):
        operation = Mock(side_effect=[Row(data=[1], next_page="cursor"), Row(data=[2], next_page=None)])
        self.assertEqual(provider.rows(operation, compartment_id="test", deadline=monotonic() + 1), [1, 2])
        self.assertEqual([call.kwargs["page"] for call in operation.call_args_list], [None, "cursor"])
        with self.assertRaises(TimeoutError):
            provider.rows(operation, compartment_id="test", deadline=monotonic() - 1)
        self.assertEqual(operation.call_count, 2)


class ProvisioningDiscoveryTests(unittest.TestCase):
    def setUp(self):
        self.config = {"region": provider.PHOENIX, "tenancy": "root"}
        self.vm = Row(id="instance-id", compartment_id="approved-scope", display_name="a1",
                      availability_domain="test:PHX-AD-2", lifecycle_state="RUNNING",
                      shape="VM.Standard.A1.Flex", shape_config=Row(ocpus=1, memory_in_gbs=6))
        self.boot = Row(id="boot-id", compartment_id="approved-scope", display_name="a1 boot",
                        availability_domain="test:PHX-AD-2", lifecycle_state="AVAILABLE", size_in_gbs=50)
        self.compute, self.block = Mock(), Mock()
        self.compute.list_instances.return_value = []
        self.block.list_boot_volumes.return_value = []
        patches = (
            patch.object(provider, "rows", side_effect=lambda f, deadline, **kw: f(**kw)),
            patch.object(provider, "provisioning_scope", return_value="approved-scope"),
            patch.object(provider.oci.core, "ComputeClient", return_value=self.compute),
            patch.object(provider.oci.core, "BlockstorageClient", return_value=self.block),
        )
        for item in patches:
            item.start()
            self.addCleanup(item.stop)

    def projected(self):
        return provider.project_inventory({
            "vms": [{"id": "existing-a1"}],
            "storage": {"count": 1, "gib": 47, "scope": "root"},
            "provisioningInventory": provider.provisioning_inventory(self.config, monotonic() + 24),
        })

    def test_resource_lifecycle_follows_cloud_without_synthetic_telemetry(self):
        self.assertEqual(len(self.projected()["vms"]), 1)
        self.compute.list_instances.return_value = [self.vm]
        self.block.list_boot_volumes.return_value = [self.boot]
        active = self.projected()
        discovered = active["vms"][1]
        self.assertEqual((discovered["state"], discovered["ocpus"], discovered["memoryGb"]), ("RUNNING", 1, 6))
        self.assertEqual(discovered["displayName"], "a1")
        self.assertNotEqual(discovered["name"], "a1")
        self.assertNotIn("sample", discovered)
        self.assertNotIn("cpuPercent", discovered)
        self.assertEqual((active["storage"]["count"], active["storage"]["gib"]), (2, 97))
        self.vm.lifecycle_state, self.vm.display_name = "STOPPED", "renamed"
        stopped = self.projected()["vms"][1]
        self.assertEqual((stopped["id"], stopped["state"]), (discovered["id"], "STOPPED"))
        self.vm.lifecycle_state = "TERMINATED"
        terminated = self.projected()
        self.assertEqual(len(terminated["vms"]), 1)
        self.assertEqual(terminated["storage"]["count"], 2)
        self.boot.lifecycle_state = "TERMINATED"
        self.assertEqual(self.projected()["storage"]["count"], 1)

    def test_missing_or_wrong_scope_cannot_be_reported_as_zero(self):
        self.vm.compartment_id = "unauthorized"
        self.compute.list_instances.return_value = [self.vm]
        result = self.projected()
        self.assertIsNone(result["vms"])
        self.assertIsNone(result["provisioningInventory"]["vms"])
        self.assertEqual(result["provisioningInventory"]["status"], "partial")
        provider.provisioning_scope.side_effect = ValueError("scope denied")
        scoped = provider.provisioning_inventory(self.config, monotonic() + 24)
        self.assertIsNone(scoped["bootVolumes"])
        self.assertIsNone(scoped["vms"])
        self.assertEqual(scoped["status"], "unverified")


if __name__ == "__main__":
    unittest.main()
