from datetime import datetime, timezone
import unittest

import portal_week_value as value


class WeeklyValueTest(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 12, 3, 5, tzinfo=timezone.utc)
        self.window = {
            "id": "fixture-1", "provider": "gpt", "product": "codex", "accountAlias": "Test A",
            "poolId": "weekly", "rangeKind": "provider_week", "windowStartAt": "2026-12-01T00:00Z",
            "windowEndAt": "2026-12-08T00:00Z", "valuedFromAt": "2026-12-02T00:00Z",
            "coverage": "t3_only", "windowSource": "Fixture provider", "pricingSource": "Fixture API rates",
            "pricingAsOf": "2026-11-25",
        }
        self.a = self.sample("1", "2026-12-02T10:00Z", "20", "8")
        self.b = self.sample("2", "2026-12-03T04:00Z", "40", "20")

    @staticmethod
    def sample(identifier, at, used, usd, **changes):
        return {"id": identifier, "at": at, "valuedUsd": usd, "usedPercent": used,
                "unpricedCount": 0, "resetEpoch": "scope-a", **changes}

    def evaluate(self, observations, **fields):
        return value.value_row({**self.window, **fields, "observations": observations}, self.now)

    def test_partial_window_paired_delta(self):
        result = self.evaluate([self.a, self.b])
        self.assertEqual((result["valuedUsd"], result["estimateUsd"], result["remainingEstimateUsd"]),
                         ("20", "60.00", "36.00"))
        self.assertEqual(result["estimateMethod"], "paired_delta")
        self.assertEqual((result["estimateDeltaUsd"], result["estimateDeltaPercent"]), ("12", "20"))
        self.assertEqual(result["valuedFromAt"], "2026-12-02T00:00:00+00:00")

    def test_full_window_requires_verified_coverage(self):
        fields = {"valuedFromAt": self.window["windowStartAt"]}
        self.assertEqual(self.evaluate([self.b], coverage="all_clients", **fields)["estimateUsd"], "50.00")
        self.assertEqual(self.evaluate([self.b], coverage="t3_only", **fields)["estimateUsd"], "")
        self.assertEqual(self.evaluate([self.a, self.b], coverage="unknown")["reasonCode"], "coverage_unknown")

    def test_usage_reset_or_restore_restarts_segment(self):
        reset = self.sample("3", "2026-12-03T04:05Z", "5", "20", breakBefore=True)
        result = self.evaluate([self.a, self.b, reset])
        self.assertEqual((result["estimateUsd"], result["valuedUsd"], result["reasonCode"]),
                         ("", "20", "reset_boundary"))
        after = self.sample("4", "2026-12-03T04:45Z", "15", "26")
        result = self.evaluate([self.a, self.b, reset, after])
        self.assertEqual((result["estimateUsd"], result["estimateFromAt"]), ("60.00", "2026-12-03T04:05:00+00:00"))
        self.assertFalse(self.evaluate([self.a, self.b, {**reset, "breakBefore": False}])["estimateUsd"])
        self.assertFalse(self.evaluate([self.a, {**self.b, "resetEpoch": "scope-b"}])["estimateUsd"])
        without_cost = self.evaluate([self.a, self.b, {**reset, "valuedUsd": None}])
        self.assertEqual((without_cost["valuedUsd"], without_cost["estimateUsd"], without_cost["reasonCode"]),
                         ("20", "", "reset_boundary"))

    def test_missing_price_and_zero_delta_keep_the_known_part(self):
        failed = self.evaluate([self.a, {**self.b, "unpricedCount": 1}])
        self.assertEqual((failed["valuedUsd"], failed["estimateUsd"], failed["reasonCode"]),
                         ("20", "", "pricing_missing"))
        equal = self.evaluate([self.a, {**self.b, "usedPercent": "20"}])
        self.assertEqual((equal["valuedUsd"], equal["estimateUsd"], equal["reasonCode"]),
                         ("20", "", "usage_unchanged"))
        no_price = self.evaluate([self.a, self.b], pricingSource="")
        self.assertEqual((no_price["valuedUsd"], no_price["estimateUsd"], no_price["reasonCode"]),
                         ("", "", "pricing_missing"))

    def test_repeats_and_incompatible_points_are_not_summed(self):
        self.assertEqual(self.evaluate([self.a, self.a, self.b, self.b])["valuedUsd"], "20")
        self.assertEqual(self.evaluate([self.a, {**self.a, "valuedUsd": "100"}, self.b])["estimateUsd"], "")
        switched = {**self.window, "id": "new", "accountAlias": "Test B", "observations": [self.b]}
        a = {**self.window, "observations": [self.a]}
        result = value.values({"schemaVersion": 1, "valueSeries": [a, a, switched]}, self.now)
        self.assertEqual(len(result), 2)
        self.assertTrue(all(not row["estimateUsd"] for row in result))

    def test_prior_week_and_recent_cost_cannot_seed_current_week(self):
        after = self.sample("next", "2026-12-09T12:00Z", "60", "30")
        result = self.evaluate([self.a, self.b, after])
        self.assertEqual(result["valuedUsd"], "20")
        recent = self.evaluate([self.a, self.b], rangeKind="recent_7d", provider="unattributed", product="t3_code")
        self.assertEqual((recent["valuedUsd"], recent["estimateUsd"], recent["reasonCode"]),
                         ("20", "", "recent_range"))
        no_window = self.evaluate([self.a, self.b], windowStartAt="", windowEndAt="")
        self.assertEqual((no_window["valuedUsd"], no_window["reasonCode"]), ("20", "window_missing"))

    def test_recent_complete_boundary_and_week_without_account_prices(self):
        aggregate = self.sample("end", "2026-12-03T00:00Z", None, 23.101203928472563, unpricedCount=2)
        recent = self.evaluate([aggregate], rangeKind="recent_7d", windowEndAt="2026-12-03T00:00Z")
        self.assertEqual((recent["valuedUsd"], recent["estimateUsd"], recent["unpricedCount"]),
                         ("23.101203928473", "", 2))
        weekly = self.evaluate([{**self.a, "valuedUsd": None}], pricingSource="",
                               evidenceGap="usage_records_not_bound_to_account_and_pool")
        self.assertEqual((weekly["usedPercent"], weekly["valuedUsd"], weekly["reasonCode"]),
                         ("20", "", "account_pool_unmapped"))

    def test_local_estimate_rounding_and_real_cost_only_point(self):
        cost_only = self.sample("3", "2026-12-03T04:30Z", None, "22")
        result = self.evaluate([self.a, self.b, cost_only], coverage="local_bound", coveredRequests=3)
        self.assertEqual((result["valuedUsd"], result["estimateUsd"], result["estimateLowerUsd"],
                          result["estimateUpperUsd"]), ("22", "60.00", "54.55", "66.67"))
        self.assertIsNone(result["points"][-1]["usedPercent"])
        self.assertEqual(result["coveredRequests"], 3)

    def test_early_reset_keeps_original_window_and_freezes_it(self):
        result = self.evaluate([self.a, self.b], coverage="local_bound",
                               closedAt="2026-12-03T00:00Z", linkedPoolId="parent")
        self.assertFalse(result["active"])
        self.assertEqual(result["windowEndAt"], "2026-12-08T00:00:00+00:00")
        self.assertEqual((result["valuedUsd"], result["remainingEstimateUsd"], result["linkedPoolId"]),
                         ("8", "", "parent"))

    def test_local_zero_stays_zero_with_missing_denominator(self):
        result = self.evaluate([{**self.a, "valuedUsd": "0", "usedPercent": 0}], coverage="local_bound")
        self.assertEqual((result["valuedUsd"], result["usedPercent"], result["estimateUsd"]), ("0", "0", ""))


if __name__ == "__main__":
    unittest.main()
