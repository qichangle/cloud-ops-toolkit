"""Verify representative public Google Cloud regional list prices."""

from decimal import Decimal
import json
import unittest

from generate_gcp_public_prices import baseline_gaps, page_rows
from gcp_catalog import _public_prices, _row, pricing_metadata
from gcp_plans import ALL_PLANS, E2_PRESETS, E2_ZONES, PLANS, REGIONS, resolve_plan


class PublicPriceTests(unittest.TestCase):
    def price(self, name, cpus, ram, zone="us-central1-a", **overrides):
        machine = dict(name=name, zone=zone, guestCpus=cpus, memoryMb=ram * 1024,
                       architecture="X86_64", isSharedCpu=False)
        machine.update(overrides)
        return _row(machine, zone.rsplit("-", 1)[0], zone)

    def test_regional_default_hourly_examples(self):
        # Official general-purpose and compute-optimized rate sheets, default column.
        examples = [
            ("n2-standard-4", 4, 16, "us-central1-a", 0.194236),
            ("n2d-standard-4", 4, 16, "us-east1-b", 0.168984),
            ("t2d-standard-4", 4, 16, "us-west1-a", 0.168984),
            ("c2-standard-4", 4, 16, "us-central1-a", 0.208808),
            ("c3-standard-4", 4, 16, "us-east1-b", 0.201608),
            ("c4-standard-4", 4, 15, "us-west1-a", 0.19767),
            ("c4-highmem-4", 4, 31, "us-west1-a", 0.260678),
            ("n2-standard-4", 4, 16, "asia-northeast1-a", 0.249176),
            ("n2-standard-4", 4, 16, "asia-east1-a", 0.224904),
            ("n2-standard-4", 4, 16, "asia-southeast1-a", 0.239612),
            ("n2-standard-4", 4, 16, "europe-west2-a", 0.250248),
            ("c4-standard-4", 4, 15, "us-west2-a", 0.23761913),
        ]
        for name, cpus, ram, zone, rate in examples:
            with self.subTest(name=name):
                row = self.price(name, cpus, ram, zone)
                self.assertEqual(row["computeUsdPerHour"], rate)
                plan = resolve_plan(row["id"])
                self.assertEqual(row["scope"], plan.id if plan else None)

    def test_only_exact_hardware_is_quoted(self):
        self.assertIsNone(self.price("c4-standard-4", 4, 16)["computeUsdPerHour"])
        self.assertIsNone(self.price("c4-standard-4", 4, 15, architecture="ARM64")["computeUsdPerHour"])
        self.assertIsNone(self.price("t2a-standard-4", 4, 16, "asia-northeast1-a",
                                     architecture="ARM64")["computeUsdPerHour"])
        self.assertIsNone(self.price("c4-standard-4-lssd", 4, 15)["computeUsdPerHour"])
        self.assertIsNone(self.price("c4-standard-4", 4, 15, accelerators=[
            {"guestAcceleratorType": "nvidia-l4", "guestAcceleratorCount": 1},
        ])["computeUsdPerHour"])
        self.assertEqual(len(PLANS), 12)
        self.assertEqual(pricing_metadata()["model"], "linux-on-demand")

    def test_paid_registry_matches_the_public_price_book(self):
        legacy_ids = set(PLANS) | {f"gcp-{machine}-{zone}" for zone in E2_ZONES
                                  for machine, _, _ in E2_PRESETS}
        self.assertEqual(len(legacy_ids), 121)
        self.assertTrue(legacy_ids <= ALL_PLANS.keys())
        for key in legacy_ids:
            plan = ALL_PLANS[key]
            row = self.price(plan.machine, plan.vcpus, plan.ram_gib, plan.zone,
                             architecture=plan.architecture, isSharedCpu=plan.shared)
            self.assertEqual(row["scope"], key)
            self.assertEqual(row["computeUsdPerHour"], float(plan.usd_hour))
            self.assertEqual(row["diskUsdPerMonth"], float(plan.disk_usd_month))
        paid_ids = {key for key, plan in ALL_PLANS.items() if plan.region in REGIONS} - legacy_ids
        self.assertEqual(len(paid_ids), 210)
        for key in paid_ids:
            with self.subTest(key=key):
                plan = ALL_PLANS[key]
                price = _public_prices()["machines"][plan.machine]
                self.assertEqual([plan.architecture, plan.vcpus, plan.ram_gib * 1024], price[:3])
                self.assertEqual(plan.usd_hour, price[4][plan.region])
                self.assertFalse(plan.free_tier)
                self.assertEqual((plan.disk_type, plan.disk_gib, plan.image_family),
                                 ("pd-standard", 10, "debian-12"))
                self.assertIn("按需计算", plan.cost)
                self.assertEqual(self.price(plan.machine, plan.vcpus, plan.ram_gib, plan.zone)["scope"], key)

    def test_international_n2_catalog_and_launch_prices_agree(self):
        monthly_disk = {"asia-northeast1": "0.52", "asia-east1": "0.40",
                        "asia-southeast1": "0.44", "europe-west2": "0.48"}
        self.assertEqual(set(REGIONS), {"us-west1", "us-central1", "us-east1"})
        expected = {f"gcp-n2-standard-{cpus}-{region}-{zone}" for region in monthly_disk
                    for cpus in (2, 4) for zone in ("a", "b", "c")}
        self.assertEqual({key for key, plan in ALL_PLANS.items() if plan.region not in REGIONS}, expected)
        self.assertTrue(expected.isdisjoint(PLANS))
        for key in expected:
            with self.subTest(key=key):
                plan = ALL_PLANS[key]
                price = _public_prices()["machines"][plan.machine]
                self.assertEqual(plan.usd_hour, price[4][plan.region])
                self.assertEqual(plan.disk_usd_month, Decimal(monthly_disk[plan.region]))
                self.assertEqual((plan.disk_type, plan.disk_gib, plan.image_family),
                                 ("pd-standard", 10, "debian-12"))
                self.assertFalse(plan.free_tier)
                self.assertIn("付费费率", plan.cost)
                row = self.price(plan.machine, plan.vcpus, plan.ram_gib, plan.zone)
                self.assertEqual((row["scope"], row["computeUsdPerHour"], row["diskUsdPerMonth"]),
                                 (key, float(plan.usd_hour), float(plan.disk_usd_month)))
                self.assertIsNone(self.price(plan.machine, plan.vcpus, plan.ram_gib, plan.zone,
                                             architecture="ARM64")["scope"])

    def test_e2_uses_verified_region_and_shared_status(self):
        for region, shared_rate, regular_rate in (
            ("us-central1", 0.008376428, 0.13402284),
            ("asia-northeast1", 0.010745715, 0.17193144),
            ("asia-east1", 0.009698985, 0.15518376),
            ("asia-southeast1", 0.010333268, 0.16533228),
            ("asia-southeast3", None, None),
        ):
            zone = region + "-a"
            shared = self.price("e2-micro", 2, 1, zone, isSharedCpu=True)
            self.assertEqual(shared["computeUsdPerHour"], shared_rate)
            self.assertEqual(self.price("e2-standard-4", 4, 16, zone)["computeUsdPerHour"], regular_rate)
            self.assertIsNone(self.price("e2-micro", 2, 1, zone)["computeUsdPerHour"])
            if region != "us-central1":
                self.assertIsNone(shared["scope"])
                self.assertIsNone(shared["diskUsdPerMonth"])

    def test_gpu_packages_and_fractional_units(self):
        def quote(name, cpu, memory, gpu, count, zone="us-central1-a"):
            return self.price(name, cpu, memory, zone, accelerators=[
                {"guestAcceleratorType": gpu, "guestAcceleratorCount": count},
            ])

        g2 = quote("g2-standard-4", 4, 16, "nvidia-l4", 1, "us-east1-b")
        self.assertEqual(g2["instanceUsdPerHour"], 0.706832276)
        self.assertEqual(g2["priceIncludes"], ["cpu", "ram", "gpu"])
        self.assertIsNone(g2["computeUsdPerHour"])
        g4 = quote("g4-standard-6", 6, 22, "nvidia-rtx-pro-6000", 1, "us-west1-a")
        self.assertEqual(g4["gpuCount"], 0.125)
        self.assertEqual(g4["instanceUsdPerHour"], 0.64688)
        mega = quote("a3-megagpu-8g", 208, 1872, "nvidia-h100-mega-80gb", 8)
        self.assertEqual(mega["instanceUsdPerHour"], 93.400712807)
        self.assertEqual(mega["priceIncludes"], ["cpu", "ram", "gpu", "local-ssd"])
        self.assertIsNone(mega["scope"])
        ultra = quote("a3-ultragpu-8g", 224, 2952, "nvidia-h200-141gb", 8)
        self.assertEqual(ultra["instanceUsdPerHour"], 84.806908493)
        self.assertEqual(ultra["priceIncludes"], ["cpu", "ram", "gpu", "local-ssd"])
        taiwan = quote("g2-standard-4", 4, 16, "nvidia-l4", 1, "asia-east1-a")
        self.assertEqual(taiwan["instanceUsdPerHour"], 0.818441088)
        for row in (
            quote("a3-megagpu-8g", 208, 1872, "nvidia-h100-mega-80gb", 8, "us-west1-a"),
            quote("a3-megagpu-8g", 208, 1872, "nvidia-h100-mega-80gb", 4),
            quote("a3-highgpu-8g", 208, 1872, "nvidia-h100-80gb", 8),
            quote("a3-ultragpu-8g-nolssd", 224, 2952, "nvidia-h200-141gb", 8),
            quote("a3-highgpu-1g", 26, 234, "nvidia-h100-80gb", 1),
        ):
            self.assertIsNone(row["instanceUsdPerHour"])
            self.assertIsNone(row["priceIncludes"])

    def test_regional_coverage_counts_match_book(self):
        book = _public_prices()
        counts = book["coverageByRegion"]
        self.assertGreaterEqual(len(counts), 43)
        for key in ("machines", "instances"):
            self.assertEqual(sum(row[key] for row in counts.values()),
                             sum(len(entry[-1]) for entry in book[key].values()))
        self.assertTrue(all(0 <= row["quotedCatalogRows"] <= row["catalogRows"] for row in counts.values()))


class PriceGeneratorTests(unittest.TestCase):
    def test_only_selectable_regional_hourly_default_prices(self):
        def cells(*values):
            return [[1, 1, None, [None, [None, text]]] for text in values]

        header = [[cells("Machine type", "vCPU", "Memory", "Default<sup>*</sup> (USD)",
                         "Compute Flexible CUD - 1 Year (USD)")]]
        selectable = "Tokyo (asia-northeast1)"
        rows = [
            [cells("n2-standard-4", "4", "16 GiB", "$0.249176 / 1 hour", "$0.179 / 1 hour")],
            [cells("n2-highmem-4", "4", "32 GiB", "N/A", "$0.19 / 1 hour")],
            [cells("n2-highcpu-4", "4", "4 GiB", "$78 / 1 month", "$0.09 / 1 hour")],
        ]
        tables = [[header, rows, selectable, [3]], [header, rows, selectable, [2]],
                  [header, rows, "Taiwan (asia-east1)", [3]]]
        payload = [[1, 2, 3], [selectable], [], tables]
        html = "AF_initDataCallback({key: 'ds:0', hash: '1', data:" + json.dumps(payload) + "});"
        self.assertEqual([(r, n, p) for r, n, _, p in page_rows(html.encode())],
                         [("asia-northeast1", "n2-standard-4", "0.249176")])

    def test_baseline_guard_detects_changed_and_mismatched_quotes(self):
        name = "n2-standard-4"
        spec = ["X86_64", 4, 16384, "general-purpose"]
        old = {"machines": {name: [*spec, {"us-east1": "0.194236", "us-central1": "0.194236"}]},
               "instances": {}}
        new = {"machines": {name: [*spec, {"us-east1": "0.1942360", "us-central1": "0.2"}]},
               "instances": {}}
        self.assertEqual(list(baseline_gaps(new, old)),
                         [("machines", name, "us-central1", "0.194236", "0.2")])
        new["machines"][name][2] = 32768
        self.assertEqual(len(list(baseline_gaps(new, old))), 2)


if __name__ == "__main__":
    unittest.main()
