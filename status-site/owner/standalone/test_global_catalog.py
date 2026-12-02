import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from gcp_catalog import CatalogError, _row
from global_catalog import collect, publish


class Response:
    def __init__(self, payload, status=200):
        self.payload = payload
        self.status_code = status

    def __enter__(self):
        return self

    def __exit__(self, *_):
        pass

    def json(self):
        return self.payload


class Google:
    zones = ("europe-test1-b", "europe-test1-c", "us-west1-a")

    def __init__(self, missing=(), bad_token=False):
        self.missing = missing
        self.bad_token = bad_token
        self.calls = []

    def get(self, url, *, params, timeout, allow_redirects):
        assert not allow_redirects and timeout <= 8
        page = params.get("pageToken")
        path = url.split("/projects/test-project/")[1]
        self.calls.append((path, page))
        if path == "zones":
            names = self.zones[1:] if page else self.zones[:1]
            items = [{"name": zone, "region": "https://example/regions/" + zone[:-2]} for zone in names]
            result = {"items": items}
            if not page or self.bad_token:
                result["nextPageToken"] = "zone-page"
            return Response(result)
        _, zone, resource = path.split("/")
        assert resource == "machineTypes"
        if zone in self.missing:
            return Response({}, status=403)
        name, memory, shared = ("e2-standard-2", 8192, False) if page else ("e2-micro", 1024, True)
        item = {"name": name, "zone": zone, "guestCpus": 2, "memoryMb": memory, "isSharedCpu": shared}
        result = {"items": [item]}
        if not page:
            result["nextPageToken"] = "machine-page"
        return Response(result)


class GlobalCatalogTests(unittest.TestCase):
    def test_pages_deduplication_and_price_scope(self):
        session = Google()
        index, shards = collect(session, "test-project")
        self.assertEqual(len(session.calls), 8)
        self.assertEqual((index["regionCount"], index["zoneCount"], index["queriedZoneCount"]), (2, 3, 3))
        self.assertEqual((index["rowCount"], index["distinctMachines"]), (6, 2))
        eu, us = index["regions"]
        self.assertEqual((index["presetCount"], eu["presetCount"], us["presetCount"]), (2, 0, 2))
        self.assertEqual(index["presetHref"], "/owner/gcp-regions/presets.json")
        self.assertEqual((eu["rowCount"], eu["distinctMachines"], eu["href"]),
                         (4, 2, "/owner/gcp-regions/europe-test1.json"))
        foreign = shards[eu["region"]]["rows"][0]
        verified = shards[us["region"]]["rows"][0]
        self.assertIsNone(foreign["computeUsdPerHour"])
        self.assertIsNone(foreign["instanceUsdPerHour"])
        self.assertIsNone(foreign["diskUsdPerMonth"])
        self.assertIsNone(foreign["planId"])
        self.assertEqual(verified["computeUsdPerHour"], 0.008376428)
        self.assertEqual(verified["diskUsdPerMonth"], 0.4)
        self.assertEqual(verified["planId"], "gcp-e2-micro-us-west1-a")

    def test_partial_coverage_includes_regions_without_rows(self):
        partial, shards = collect(Google(missing=("europe-test1-b", "europe-test1-c")), "test-project")
        self.assertEqual((partial["status"], partial["zoneCount"], partial["queriedZoneCount"]), ("partial", 3, 1))
        self.assertEqual(shards["europe-test1"]["rows"], [])

    @unittest.skipUnless(os.name == "posix", "Production publishes with POSIX directory symlinks")
    def test_retention_and_atomic_switch(self):
        partial, shards = collect(Google(missing=("europe-test1-b", "europe-test1-c")), "test-project")
        with TemporaryDirectory() as directory:
            state = Path(directory)
            publish(state, partial, shards)
            complete, all_shards = collect(Google(), "test-project")
            publish(state, complete, all_shards)
            current = state / "current"
            target = current.readlink()
            preset_file = current / "regions" / "presets.json"
            preset_doc = preset_file.read_text(encoding="utf-8")
            self.assertEqual(json.loads(preset_doc), {
                "schemaVersion": 1, "provider": "gcp", "scope": "presets", "asOf": complete["asOf"],
                "rowCount": 2, "rows": all_shards["us-west1"]["rows"],
            })
            with self.assertRaisesRegex(CatalogError, "coverage shrank"):
                publish(state, partial, shards)
            self.assertEqual(current.readlink(), target)
            self.assertEqual(json.loads((current / "index.json").read_text(encoding="utf-8")), complete)

            with patch("global_catalog.write_json", side_effect=OSError("disk full")):
                with self.assertRaises(OSError):
                    publish(state, complete, all_shards)
            self.assertEqual(current.readlink(), target)
            self.assertEqual(preset_file.read_text(encoding="utf-8"), preset_doc)
            self.assertEqual(len(list(state.glob("snapshot-*"))), 2)
            publish(state, complete, all_shards)
            self.assertEqual(len(list(state.glob("snapshot-*"))), 2)

    def test_zone_page_cycle_aborts_discovery(self):
        with self.assertRaises(CatalogError):
            collect(Google(bad_token=True), "test-project")

    def test_outside_us_e2_uses_only_exact_regional_quotes(self):
        prices = {"machines": {
            "e2-micro": ["X86_64", 2, 1024, "general", {"us-west1": 9.0, "europe-test1": 0.016}],
            "e2-standard-2": ["X86_64", 2, 8192, "general", {"europe-test1": 0.082}],
        }, "instances": {}}

        def quote(name, memory, shared, region="europe-test1", architecture="X86_64", cpus=2):
            zone = f"{region}-a"
            machine = dict(name=name, zone=zone, guestCpus=cpus, memoryMb=memory,
                           isSharedCpu=shared, architecture=architecture)
            return _row(machine, region, zone)["computeUsdPerHour"]

        with patch("gcp_catalog._public_prices", return_value=prices):
            for name, memory, shared, rate in (("e2-micro", 1024, True, 0.016),
                                                ("e2-standard-2", 8192, False, 0.082)):
                with self.subTest(name=name):
                    self.assertEqual(quote(name, memory, shared), rate)
                    self.assertIsNone(quote(name, memory, shared, region="europe-test2"))
                    self.assertIsNone(quote(name, memory, not shared))
                    self.assertIsNone(quote(name, memory, None))
                    self.assertIsNone(quote(name, memory + 1024, shared))
                    self.assertIsNone(quote(name, memory, shared, cpus=4))
                    self.assertIsNone(quote(name, memory, shared, architecture="ARM64"))
            self.assertEqual(quote("e2-micro", 1024, True, region="us-west1"), 0.008376428)


if __name__ == "__main__":
    unittest.main()
