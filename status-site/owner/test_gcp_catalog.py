"""Tests for catalog coverage and the fixed Compute Engine submission boundary."""

from collections import Counter
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from uuid import uuid4

import gcp_catalog
from gcp_plans import ALL_PLANS, PLANS, REGIONS, resolve_plan
import gcp_provision


class CatalogTests(unittest.TestCase):
    def test_phoenix_subnet_proof(self):
        p = gcp_provision
        project = "test-project"
        base = p._project_path(project)
        region = "us-west1"
        region_path = f"{base}/regions/{region}"
        net, subnet = p._network_paths(base, region)
        subnet_data = {"selfLink": subnet, "region": region_path, "network": net, "stackType": "IPV4_ONLY",
                       "purpose": "PRIVATE", "ipCidrRange": "10.0.0.0/24"}
        def inspect(extra):
            return [{"billingEnabled": True, "billingAccountName": "billingAccounts/test"},
                    {"permissions": [*p.PROJECT_PERMISSIONS, *extra]}, {"selfLink": net},
                    {"selfLink": base, "quotas": []}]

        with patch.object(p.sys, "platform", "linux"):
            with patch.object(p, "_read", side_effect=inspect([])), self.assertRaises(p._Check):
                p._common_preflight(None, project, 0)
            for grants, expected in [([p.SUBNET_USE], True), ([p.SUBNET_LIST], False)]:
                with patch.object(p, "_read", side_effect=inspect(grants)):
                    self.assertEqual(p._common_preflight(None, project, 0)[1], expected)
        region_data = {"selfLink": region_path, "status": "UP", "quotas": []}
        with patch.object(p, "_read", side_effect=[region_data, subnet_data]) as query:
            p._region_preflight(None, 0, base, region, project_subnet_grant=True)
            self.assertEqual(query.call_count, 2)
        with patch.object(p, "_read", side_effect=[region_data, {**subnet_data, "network": net + "-other"}]):
            with self.assertRaises(p._Check):
                p._region_preflight(None, 0, base, region, project_subnet_grant=True)
        with patch.object(p, "_read", side_effect=[region_data, subnet_data, {"permissions": []}]):
            with self.assertRaises(p._Check):
                p._region_preflight(None, 0, base, region)

    def test_collect_pages_and_scope(self):
        def get(_session, url, params):
            location = url.split("/")[-1]
            if location in REGIONS:
                zone_suffix = "b" if location == "us-east1" else "a"
                return {"name": location, "zones": [f"https://example.test/zones/{location}-{zone_suffix}"]}
            self.assertEqual(location, "machineTypes")
            zone = url.split("/")[-2]
            if params.get("pageToken"):
                self.assertEqual(params["pageToken"], "second")
                return {"items": [
                    {"name": "e2-standard-16", "zone": zone, "guestCpus": 16, "memoryMb": 65536,
                     "isSharedCpu": False},
                    {"name": "g2-standard-4", "zone": zone, "guestCpus": 4, "memoryMb": 16384,
                     "architecture": "X86_64",
                     "accelerators": [{"guestAcceleratorType": "nvidia-l4", "guestAcceleratorCount": 1}]},
                    {"name": "arch-unknown", "zone": zone, "guestCpus": 4, "memoryMb": 16384},
                ]}
            return {"items": [
                {"name": "e2-highcpu-4", "zone": zone, "guestCpus": 4, "memoryMb": 4096,
                 "isSharedCpu": False},
                {"name": "old-machine", "deprecated": {"state": "DEPRECATED"}},
            ], "nextPageToken": "second"}

        with patch.object(gcp_catalog, "_get", side_effect=get):
            snapshot = gcp_catalog.collect_catalog(None, "private-project")
        self.assertEqual(snapshot["status"], "ok")
        self.assertNotIn("private-project", json.dumps(snapshot))
        rows = snapshot["rows"]
        self.assertEqual(Counter(row["region"] for row in rows), dict.fromkeys(REGIONS, 4))
        by_name = {row["name"]: row for row in rows}
        self.assertEqual(by_name["e2-highcpu-4"]["scope"], "gcp-e2-highcpu-4-us-east1-b")
        self.assertEqual(by_name["e2-highcpu-4"]["diskUsdPerMonth"], 0.4)
        self.assertAlmostEqual(by_name["e2-highcpu-4"]["computeUsdPerHour"], 0.09894048)
        self.assertIsNone(by_name["e2-standard-16"]["scope"])
        self.assertIsNone(by_name["e2-standard-16"]["diskUsdPerMonth"])
        self.assertAlmostEqual(by_name["e2-standard-16"]["computeUsdPerHour"], 0.53609136)
        self.assertEqual(by_name["g2-standard-4"]["gpuCount"], 1)
        self.assertEqual(by_name["g2-standard-4"]["gpu"], "nvidia-l4")
        self.assertIsNone(by_name["g2-standard-4"]["computeUsdPerHour"])
        self.assertIsNone(by_name["arch-unknown"]["architecture"])

    def test_inconsistent_fixed_spec_gets_no_price_or_scope(self):
        row = gcp_catalog._row(
            {"name": "e2-highcpu-4", "zone": "us-west1-a", "guestCpus": 4, "memoryMb": 4096,
             "architecture": "UNDEFINED", "isSharedCpu": False}, "us-west1", "us-west1-a"
        )
        self.assertIsNone(row["architecture"])
        self.assertIsNone(row["computeUsdPerHour"])
        self.assertIsNone(row["scope"])

    def test_failed_refresh_keeps_snapshot_and_old_snapshot_is_stale(self):
        with TemporaryDirectory() as folder:
            path = Path(folder) / "gcp-catalog.json"
            self.assertEqual(gcp_catalog.load_catalog(path)["status"], "unavailable")
            old = {
                "status": "ok", "source": gcp_catalog.SOURCE,
                "queriedAt": (datetime.now(timezone.utc) - timedelta(days=3)).isoformat(),
                "regions": dict.fromkeys(REGIONS, []), "rows": [{"region": "us-west1"}],
            }
            contents = json.dumps(old)
            path.write_text(contents, encoding="utf-8")
            self.assertEqual(gcp_catalog.load_catalog(path)["status"], "stale")
            with (patch("gcp_control._project", return_value="private-project"),
                  patch("gcp_control._session"), patch.object(gcp_catalog.sys, "platform", "linux"),
                  patch.object(gcp_catalog, "collect_catalog", side_effect=gcp_catalog.CatalogError)):
                with self.assertRaises(gcp_catalog.CatalogError):
                    gcp_catalog.refresh_catalog({}, path)
            self.assertEqual(path.read_text(encoding="utf-8"), contents)

    def test_repeated_page_token_rejected(self):
        with patch.object(gcp_catalog, "_get", return_value={"nextPageToken": "again"}):
            with self.assertRaisesRegex(gcp_catalog.CatalogError, "Invalid page token"):
                gcp_catalog._zone_rows(None, "https://example.test", "us-west1", "us-west1-a")


class ProvisionTests(unittest.TestCase):
    def test_quick_list_and_single_id_behavior(self):
        plan_id = "gcp-e2-highmem-4-us-east1-d"
        self.assertEqual(len(PLANS), 12)
        self.assertIn("gcp-c4a-standard-1-us-central1-a", PLANS)
        self.assertNotIn(plan_id, PLANS)
        self.assertIn(plan_id, ALL_PLANS)
        self.assertIsNone(resolve_plan("gcp-e2-highmem-4-us-east1-a"))
        self.assertIsNone(resolve_plan("gcp-e2-custom-4-16384-us-east1-d"))
        with (patch.object(gcp_provision, "_local_project", return_value="private-project") as project,
              patch.object(gcp_provision, "_session"),
              patch.object(gcp_provision, "_preflight") as preflight):
            preflight.side_effect = lambda _http, _project, _deadline, profiles: {
                plan.id: gcp_provision._Check("unknown", "missing quota") for plan in profiles
            }
            self.assertEqual([row["id"] for row in gcp_provision.options({})], list(PLANS))
            result = gcp_provision.options({}, plan_id=plan_id)
            self.assertEqual([(row["id"], row["status"]) for row in result], [(plan_id, "unknown")])
            project.reset_mock()
            self.assertEqual(gcp_provision.options({}, plan_id="unknown"), [])
            project.assert_not_called()

    def test_job_accepts_only_resolved_plan(self):
        plan = resolve_plan("gcp-e2-highmem-4-us-east1-d")
        request_id = uuid4()
        dto = gcp_provision._option(plan, "ready")
        self.assertEqual(gcp_provision._job(dto, request_id),
                         (plan, str(request_id), f"owner-{request_id.hex}"))
        dto["id"] = "gcp-a3-highgpu-8g-us-central1-a"
        with self.assertRaises(gcp_provision._Check):
            gcp_provision._job(dto, request_id)

    def test_missing_e2_regional_quota_blocks_selected_plan(self):
        plan = resolve_plan("gcp-e2-highmem-4-us-east1-d")
        usage = {"limit": 20, "usage": 0}
        result = ("zone", "image", {"CPUS_ALL_REGIONS": usage}, {"INSTANCES": usage})
        with (patch.object(gcp_provision, "_local_project", return_value="private-project"),
              patch.object(gcp_provision, "_session"),
              patch.object(gcp_provision, "_preflight", return_value={plan.id: result})):
            row, = gcp_provision.options({}, plan_id=plan.id)
        self.assertEqual(row["status"], "unknown")
        self.assertIn("区域 vCPU", row["reason"])

    def test_paid_profiles_require_their_own_regional_and_global_quota(self):
        available = {"limit": 8, "usage": 0}
        exhausted = {"limit": 8, "usage": 1}
        disk = {"limit": 10, "usage": 0}
        for series, metric in (("n2", "N2_CPUS"), ("n2d", "N2D_CPUS"), ("t2d", "T2D_CPUS")):
            plan = resolve_plan(f"gcp-{series}-standard-8-us-west1-b")
            global_quota = {"CPUS_ALL_REGIONS": available}
            regional = {"CPUS": {"limit": 100, "usage": 0}, "INSTANCES": available, "DISKS_TOTAL_GB": disk}
            with self.subTest(series=series):
                with self.assertRaises(gcp_provision._Check) as missing:
                    gcp_provision._plan_quota(plan, global_quota, regional)
                self.assertEqual(missing.exception.status, "unknown")
                self.assertIn(series.upper(), str(missing.exception))
                with self.assertRaises(gcp_provision._Check) as insufficient:
                    gcp_provision._plan_quota(plan, global_quota, {**regional, metric: exhausted})
                self.assertEqual(insufficient.exception.status, "unavailable")
                regional[metric] = available
                with self.assertRaises(gcp_provision._Check) as global_insufficient:
                    gcp_provision._plan_quota(plan, {"CPUS_ALL_REGIONS": exhausted}, regional)
                self.assertEqual(global_insufficient.exception.status, "unavailable")
                self.assertIn("全局", str(global_insufficient.exception))
                gcp_provision._plan_quota(plan, global_quota, regional)

    def test_paid_profiles_check_reported_architecture_and_boot_disk(self):
        p = gcp_provision
        base = p._project_path("test-project")
        zone = f"{base}/zones/us-west1-b"
        zones = {"us-west1-b": {"selfLink": zone, "status": "UP", "region": f"{base}/regions/us-west1"}}
        for series in ("n2", "n2d", "t2d"):
            plan = resolve_plan(f"gcp-{series}-standard-2-us-west1-b")
            machine = {"selfLink": f"{zone}/machineTypes/{plan.machine}", "zone": zone,
                       "guestCpus": 2, "memoryMb": 8192, "isSharedCpu": False}
            if series == "t2d":
                machine["architecture"] = "X86_64"
            disk = {"selfLink": f"{zone}/diskTypes/pd-standard", "zone": zone, "validDiskSize": "10GB-65536GB"}
            with self.subTest(series=series):
                self.assertEqual(p._zone_preflight(base, plan, zones, ({plan.machine: machine},
                                                                      {"pd-standard": disk})), zone)
                with self.assertRaises(p._Check):
                    p._zone_preflight(base, plan, zones, ({plan.machine: {**machine, "architecture": "ARM64"}},
                                                         {"pd-standard": disk}))
                with self.assertRaises(p._Check):
                    p._zone_preflight(base, plan, zones, ({plan.machine: machine}, {}))


if __name__ == "__main__":
    unittest.main()
