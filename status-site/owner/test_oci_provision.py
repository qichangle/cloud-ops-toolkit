"""Local OCI preflight and launch contract tests with no network calls."""

from types import SimpleNamespace
from unittest import TestCase, main
from unittest.mock import Mock, patch
from uuid import uuid4

import oci

import oci_provision as provider
from jobs import valid_provision_plans
from standalone import oci_worker
from oci_shapes import all_preset_details, preset_details, supports


LEGACY = "oci-a1-flex-phx-ad2"
PAID = "oci-e5-2ocpu-16gb-phx-ad2"
OPTIMIZED = "oci-optimized3-4ocpu-32gb-phx-ad2"
DOMAIN = "test:PHX-AD-2"
READER = {"tenancy": "test-tenancy"}


class OraclePreflightTests(TestCase):
    def test_exact_matrix_preserves_six_fast_options(self):
        self.assertEqual(len(preset_details()), 6)
        self.assertEqual(len(all_preset_details()), 323)
        self.assertEqual(supports("VM.Standard.E5.Flex", "PHX-AD-2", 2, 16), PAID)
        self.assertEqual(supports("VM.Standard.E5.Flex", "PHX-AD-3", 4, 32), "oci-e5-4ocpu-32gb-phx-ad3")
        self.assertIsNone(supports("VM.Standard.E5.Flex", "PHX-AD-3", 4, 64))
        rows = [provider._row(key, "ready", "") for key in preset_details()]
        self.assertTrue(valid_provision_plans(rows))

    def test_new_paid_families_bind_exact_shapes_limits_and_prices(self):
        presets = all_preset_details()
        profiles = (
            (("e6", "VM.Standard.E6.Flex", "standard-e6"), ("B111129", "B111130", 0.184)),
            (("standard3", "VM.Standard3.Flex", "standard3"), ("B94176", "B94177", 0.208)),
            (("optimized3", "VM.Optimized3.Flex", "optimized3"), ("B93311", "B93312", 0.264)),
        )
        sizes = {(1, 4), (1, 8), (2, 8), (2, 16), (2, 32),
                 (4, 16), (4, 32), (4, 64), (8, 32), (8, 64)}
        for (slug, shape, quota), (cpu_sku, ram_sku, hourly) in profiles:
            for ad in (1, 2, 3):
                domain = f"PHX-AD-{ad}"
                with self.subTest(shape=shape, domain=domain):
                    matching = [row for row in presets.values()
                                if row["shape"] == shape and row["availabilityDomain"] == domain
                                and row["ocpus"] <= 8 and row["memoryGb"] <= 64]
                    self.assertEqual(len(matching), len(sizes))
                    self.assertEqual({(row["ocpus"], row["memoryGb"]) for row in matching}, sizes)
                    for row in matching:
                        cpu, ram = row["ocpus"], row["memoryGb"]
                        key = f"oci-{slug}-{cpu}ocpu-{ram}gb-phx-ad{ad}"
                        self.assertEqual(supports(shape, domain, cpu, ram), key)
                        self.assertEqual(row["id"], key)
                        self.assertEqual(row["architecture"], "x86_64")
                        self.assertTrue(row["confirmationRequired"])
                        self.assertFalse(row["freeTierEligible"])
                        self.assertEqual(row["supports"], {
                            "exactPreview": True, "fastOption": False, "requiresLiveChecks": True,
                        })
                        self.assertTrue(valid_provision_plans([provider._row(key, "ready", "")]))
                    key = supports(shape, domain, 4, 32)
                    self.assertEqual(provider._PLANS[key].limits, (
                        ("compute", quota + "-core-count", 4), ("compute", quota + "-memory-count", 32),
                    ))
                    rates = presets[key]["computePricing"]
                    self.assertEqual((rates["ocpuSku"], rates["memorySku"], rates["hour"], rates["basis"]),
                                     (cpu_sku, ram_sku, hourly, "payg_list"))
                    self.assertIsNone(supports(shape, domain, 8, 96))
        self.assertIsNone(supports("VM.Standard.E3.Flex", "PHX-AD-2", 1, 8))
        self.assertIsNone(supports("BM.Standard.E6", "PHX-AD-2", 126, 1536))

    def test_large_paid_presets_respect_family_bounds_and_keep_exact_confirmation(self):
        presets = all_preset_details()
        for ad in (1, 2, 3):
            domain = f"PHX-AD-{ad}"
            for shape, maximum in (("VM.Standard.E4.Flex", (64, 512)),
                                   ("VM.Standard.E5.Flex", (80, 1024)),
                                   ("VM.Standard.E6.Flex", (64, 512)),
                                   ("VM.Standard3.Flex", (32, 512)),
                                   ("VM.Optimized3.Flex", (16, 256))):
                with self.subTest(shape=shape, domain=domain):
                    key = supports(shape, domain, *maximum)
                    self.assertFalse(presets[key]["freeTierEligible"])
                    self.assertFalse(presets[key]["supports"]["fastOption"])
                    self.assertEqual(presets[key]["computePricing"]["basis"], "payg_list")
                    preview = provider._row(key, "ready", "simulated")
                    self.assertTrue(valid_provision_plans([preview]))
                    self.assertEqual(provider._launch_arguments(preview, str(uuid4()))[0], key)
            self.assertIsNone(supports("VM.Standard3.Flex", domain, 64, 512))
            self.assertIsNone(supports("VM.Optimized3.Flex", domain, 32, 256))
            self.assertIsNone(supports("VM.Standard.A1.Flex", domain, 16, 128))

        plan = presets["oci-e5-32ocpu-256gb-phx-ad2"]
        self.assertEqual(plan["computePricing"]["hour"], 1.472)

    def test_ad1_outcome_never_matches_ad2(self):
        key = "oci-e5-4ocpu-32gb-phx-ad1"
        plan = provider._PLANS[key]
        instance = SimpleNamespace(
            id="instance", display_name="name", shape=plan.shape, shape_config=SimpleNamespace(ocpus=4, memory_in_gbs=32),
            compartment_id="scope", availability_domain="test:PHX-AD-1", image_id="image",
            freeform_tags={}, lifecycle_state="RUNNING",
        )
        self.assertTrue(provider._same_instance(instance, "name", {}, plan, "scope", "image"))
        instance.availability_domain = DOMAIN
        self.assertFalse(provider._same_instance(instance, "name", {}, plan, "scope", "image"))

    def test_worker_selects_one_preset_and_passes_full_confirmation(self):
        job_id, preview_id = str(uuid4()), str(uuid4())
        writer = (READER, "scope", "private-subnet", {}, "key")
        row = provider._row(PAID, "ready", "simulated")
        job = {"provider": "oci", "id": job_id, "planId": PAID, "kind": "launch-preview"}
        with patch.object(provider, "_sdk_options", return_value=[row]) as preview:
            self.assertEqual(oci_worker.execute(job, writer)["plans"], [row])
            self.assertFalse(oci_worker.execute(dict(job, planId="unknown"), writer)["ok"])
            preview.assert_called_once_with(oci, READER, writer=writer, plan_id=PAID)
        with patch.object(provider, "_sdk_launch", return_value={"ok": True}) as launch:
            confirm = dict(job, kind="launch-confirm", confirmed=True, previewId=preview_id, plan=row)
            self.assertTrue(oci_worker.execute(confirm, writer)["ok"])
            self.assertFalse(oci_worker.execute(dict(confirm, confirmed=False), writer)["ok"])
            launch.assert_called_once_with(oci, READER, row, job_id, writer=writer)

    def test_new_paid_plan_requires_the_confirmed_preview(self):
        job = str(uuid4())
        preview = provider._row(OPTIMIZED, "ready", "test")
        self.assertEqual(provider._launch_arguments(preview, job)[0], OPTIMIZED)
        self.assertEqual(provider._launch_arguments(LEGACY, job)[0], LEGACY)
        for bad in (OPTIMIZED, dict(preview, label="different"), dict(preview, detail="2 OCPU"),
                    dict(preview, cost="USD 0"), dict(preview, status="permission"), dict(preview, ocpus=2)):
            with self.subTest(bad=bad):
                self.assertFalse(provider._sdk_launch(oci, READER, bad, job)["ok"])

    def test_capacity_and_quota_stay_distinct_with_unbound_plans(self):
        plan = provider._PLANS[PAID]
        shape = oci.core.models.Shape(
            shape=plan.shape, is_flexible=True,
            ocpu_options=oci.core.models.ShapeOcpuOptions(min=1, max=16),
            memory_options=oci.core.models.ShapeMemoryOptions(
                min_in_g_bs=1, max_in_g_bs=128, min_per_ocpu_in_gbs=1, max_per_ocpu_in_gbs=64),
        )
        capacity_failure = provider._Check("unavailable", "测试无容量")
        with (patch.object(provider, "_availability_domains", return_value={provider.DOMAIN: DOMAIN}),
              patch.object(oci.core, "ComputeClient"),
              patch.object(provider, "_list_shapes", return_value=[shape]),
              patch.object(provider, "_capacity", side_effect=capacity_failure),
              patch.object(provider, "_quota", return_value=100)):
            rows = provider._sdk_options(oci, READER, writer=(READER, "scope", "subnet", {}, "key"))
        self.assertTrue(valid_provision_plans(rows))
        row = next(row for row in rows if row["id"] == PAID)
        self.assertEqual(row["status"], "permission")
        for phrase in ("测试无容量", "配额：本轮满足", "尚未登记该固定镜像"):
            self.assertIn(phrase, row["reason"])

    def test_capacity_response_must_match_cpu_and_memory(self):
        plan = provider._PLANS[PAID]
        capacity = oci.core.models.CapacityReportShapeAvailability(
            instance_shape=plan.shape, available_count=1, availability_status="AVAILABLE",
            instance_shape_config=oci.core.models.CapacityReportInstanceShapeConfig(ocpus=1, memory_in_gbs=8),
        )
        client = Mock()
        client.create_compute_capacity_report.return_value = SimpleNamespace(
            data=SimpleNamespace(shape_availabilities=[capacity]))
        with self.assertRaises(provider._Check) as error:
            provider._capacity(oci, client, "scope", DOMAIN, plan)
        self.assertEqual(error.exception.status, "unknown")
        report = client.create_compute_capacity_report.call_args.args[0]
        config = report.shape_availabilities[0].instance_shape_config
        self.assertEqual((config.ocpus, config.memory_in_gbs), (2, 16))

    def test_confirmed_launch_builds_a_single_exact_private_instance(self):
        job = uuid4()
        plan = provider._PLANS[OPTIMIZED]
        preview = provider._row(OPTIMIZED, "ready", "simulated")
        client = Mock()
        response = SimpleNamespace(
            id="simulated-instance", display_name=f"owner-vm-{job.hex}", shape=plan.shape,
            image_id="fixed-image",
            availability_domain=DOMAIN, compartment_id="scope", lifecycle_state="PROVISIONING",
            shape_config=SimpleNamespace(ocpus=4, memory_in_gbs=32),
            freeform_tags={"owner-job": str(job), "owner-plan": OPTIMIZED},
        )
        client.launch_instance.return_value = SimpleNamespace(status=202, data=response)
        writer = (READER, "scope", "private-subnet", {OPTIMIZED: "fixed-image"}, "key")
        with (patch.object(oci.core, "ComputeClient", return_value=client),
              patch.object(provider, "_read", return_value=[]),
              patch.object(provider, "_probe", return_value=(DOMAIN, {OPTIMIZED: ("ready", "")})),
              patch.object(provider, "_network"),
              patch.object(provider, "_image", return_value="fixed-image")):
            outcome = provider._sdk_launch(oci, READER, preview, str(job), writer=writer)
        self.assertTrue(outcome["ok"])
        client.launch_instance.assert_called_once()
        call = client.launch_instance.call_args
        detail = call.args[0]
        self.assertEqual((detail.compartment_id, detail.shape, detail.availability_domain), ("scope", plan.shape, DOMAIN))
        self.assertEqual((detail.shape_config.ocpus, detail.shape_config.memory_in_gbs), (4, 32))
        self.assertEqual((detail.source_details.boot_volume_size_in_gbs, detail.source_details.boot_volume_vpus_per_gb),
                         (50, 10))
        self.assertEqual(detail.create_vnic_details.subnet_id, "private-subnet")
        self.assertFalse(detail.create_vnic_details.assign_public_ip)
        self.assertFalse(detail.create_vnic_details.assign_ipv6_ip)
        self.assertEqual(call.kwargs["opc_retry_token"], str(job))


if __name__ == "__main__":
    main()
