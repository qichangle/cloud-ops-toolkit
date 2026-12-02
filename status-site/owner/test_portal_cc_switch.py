from datetime import datetime, timezone
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

import portal_cc_switch as cc


class CCSwitchPortalTest(unittest.TestCase):
    def setUp(self):
        work = TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.path = Path(work.name) / "current.json"
        self.now = datetime(2026, 12, 1, 5, tzinfo=timezone.utc)
        self.snapshot = {
            "schemaVersion": 1, "source": "cc_switch", "coverage": "local_cc_switch_ledger",
            "collectedAt": "2026-12-01T04:52:00Z", "rangeStartAt": "2026-11-24T04:50:00Z",
            "rangeEndAt": "2026-12-01T04:50:00Z", "lastEventAt": "2026-11-29T18:10:00Z",
            "pricingSource": "cc_switch_recorded_api_equivalent", "pricingAsOf": None,
        }
        self.product = {"id": "codex", "provider": "gpt", "product": "codex", "pricedUsd": "0",
                        "successfulRequests": 25, "unpricedCount": 20, "firstEventAt": "2026-11-25T22:10:00Z",
                        "lastEventAt": "2026-11-29T18:10:00Z"}

    def project(self, products, **fields):
        self.path.write_text(json.dumps({**self.snapshot, **fields, "products": products}), encoding="utf-8")
        return cc.read(self.path, self.now)

    def test_priced_zero_and_duplicates(self):
        result = self.project([self.product, self.product])
        self.assertEqual(result["status"], "available")
        self.assertEqual(len(result["products"]), 1)
        self.assertEqual(result["products"][0]["pricedUsd"], "0")
        self.assertEqual(result["lastEventAt"], "2026-11-29T18:10:00+00:00")
        self.assertTrue(any("不可相加" in note for note in result["notes"]))

    def test_missing_pricing_and_age_are_separate(self):
        missing = self.project([{**self.product, "unpricedCount": 25}], collectedAt="2026-12-01T04:30:00Z",
                               rangeStartAt="2026-11-24T04:28:00Z", rangeEndAt="2026-12-01T04:28:00Z")
        self.assertEqual(missing["status"], "stale")
        self.assertEqual(missing["products"][0]["pricedUsd"], "")
        self.assertEqual(self.project([self.product], pricingSource=None)["products"][0]["pricedUsd"], "")

    def test_rejects_out_of_range_and_unverified_scope(self):
        self.assertEqual(cc.read(self.path, self.now)["status"], "unavailable")
        mismatch = {**self.product, "provider": "claude"}
        boundary = {**self.product, "lastEventAt": self.snapshot["rangeEndAt"]}
        self.assertEqual(self.project([mismatch, boundary])["products"], [])
        self.assertEqual(self.project([self.product], source="t3")["status"], "unavailable")


if __name__ == "__main__":
    unittest.main()
