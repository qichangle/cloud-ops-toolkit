from decimal import Decimal
import unittest

import week_ledger as ledger


class WeekLedgerTest(unittest.TestCase):
    def test_nearby_epoch_applies_only_within_recorded_boundaries(self):
        old = 1_800_000_000
        new = old + 110
        t = old - 100
        readings = [(t - 10, old, 91), (t + 10, new, 1)]
        stamps = [item[0] for item in readings]
        self.assertIsNone(ledger.native_window(t, readings, stamps))
        self.assertEqual(ledger.native_window(t + 10, readings, stamps), new)
        self.assertIsNone(ledger.native_window(old - ledger.WEEK - 1, readings, stamps))
        self.assertEqual(ledger.reset_clusters([old, old + 2, old + 3, new]), [[old, old + 2, old + 3], [new]])

    def test_standard_ultrafast_long_context_and_missing_tier(self):
        rate = {"gpt-6.2-sol": {
            "input_cost_per_token": 0.000002,
            "input_cost_per_token_above_272k_tokens": 0.000004,
            "cache_read_input_token_cost": 0.0000001,
            "cache_read_input_token_cost_above_272k_tokens": 0.0000002,
            "output_cost_per_token": 0.000010,
            "output_cost_per_token_above_272k_tokens": 0.000015,
        }}
        tokens = (1000, 300000, 0, 1000)
        stamp = ledger.epoch("2026-12-01T00:00:00Z")
        self.assertEqual(ledger.cost_at_rates(rate, "gpt-6.2-sol", 0, tokens, 0, stamp), Decimal(".079"))
        self.assertEqual(ledger.cost_at_rates(rate, "gpt-6.2-sol", 2, tokens, 0, stamp), Decimal(".237"))
        self.assertIsNone(ledger.cost_at_rates(rate, "gpt-6.2-sol", 1, tokens, 0, stamp))
        self.assertIsNone(ledger.cost_at_rates(rate, "codex-auto-review", 0, tokens, 0, stamp))

    def test_cache_write_split_and_ledger_semantics(self):
        rates = {"claude-opus-5-5": {
            "input_cost_per_token": 0.000004,
            "cache_read_input_token_cost": 0.0000002,
            "output_cost_per_token": 0.000020,
        }}
        self.assertEqual(ledger.cost_at_rates(rates, "claude-opus-5-5", 0, (100, 100, 100, 100), 90, 0),
                         Decimal(".00319"))
        self.assertEqual(ledger.cc_token_key((120, 8, 100, 10, 1)), (10, 100, 10, 8))
        self.assertIsNone(ledger.cc_token_key((99, 8, 100, 10, 1)))

    def test_observation_keeps_models_and_resets_separate(self):
        t = 1_800_000_000
        row = {
            "id": "week", "product": "codex", "windowStartAt": ledger.utc(t),
            "windowEndAt": ledger.utc(t + ledger.WEEK), "closedAt": ledger.utc(t + 20),
            "observations": [{"at": ledger.utc(t + 10), "usedPercent": 40}],
        }
        events = [(t + 2, t + ledger.WEEK, "gpt-6.2-sol", Decimal("0"), True, "table"),
                  (t + 3, t + ledger.WEEK, "codex-auto-review", None, False, "table"),
                  (t + 4, t + ledger.WEEK + 1, "gpt-6.2-sol", Decimal("10"), False, "table"),
                  (t + 20, t + ledger.WEEK, "gpt-6.2-sol", Decimal("10"), False, "table")]
        ledger.value_observations(row, events, [t + 1, t + 20], t + 10, lambda *parts: str(parts))
        point = row["observations"][-1]
        self.assertEqual((point["valuedUsd"], point["unpricedCount"], row["coveredRequests"],
                          row["ccMatchedRequests"], row["unassignedRequests"]), ("0", 1, 2, 1, 1))

    def test_cross_ledger_match_requires_uniqueness_on_both_sides(self):
        same_cc_key = ("codex", "fixture-session", 30, "gpt-6.2-sol", (1, 2, 0, 3))
        a = ("account-a", 30.01, 100, "gpt-6.2-sol", Decimal(12), same_cc_key, "cc_tier", Decimal(4), "table")
        b = ("account-a", 30.02, 100, "gpt-6.2-sol", Decimal(12), same_cc_key, "cc_tier", Decimal(4), "table")
        c = ("account-b", 31.01, 200, "gpt-6.2-sol", Decimal(12), None, "table", Decimal(12), "table")
        events = ledger.unique_events([a, b, c, None])
        self.assertEqual([item[3:] for item in events["account-a"]],
                         [(Decimal(4), False, "table"), (Decimal(4), False, "table")])
        self.assertEqual(len(events["account-b"]), 1)
        self.assertEqual(ledger.unique_events([a])["account-a"][0][3:], (Decimal(12), True, "cc_tier"))

    def test_trend_preserves_latest_priced_and_paired_points(self):
        points = [{"at": n, "valuedUsd": str(n) if n < 1000 else None, "usedPercent": None}
                  for n in range(1001)]
        points[998]["usedPercent"] = "29"
        points[-1]["usedPercent"] = "30"
        series = ledger.trend_points(points)
        self.assertLessEqual(len(series), ledger.MAX_POINTS)
        self.assertEqual(series[-3:], points[-3:])


if __name__ == "__main__":
    unittest.main()
