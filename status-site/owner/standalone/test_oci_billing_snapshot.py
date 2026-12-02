from datetime import datetime, timedelta, timezone
from types import SimpleNamespace as Row
import unittest
from unittest.mock import Mock

import oci_billing_snapshot as billing


class BillingSnapshotTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 12, 1, 18, tzinfo=timezone.utc)
        self.start, self.end = billing.window(self.now)

    def item(self, amount, currency="USD", **extra):
        return Row(**{"computed_amount": amount, "currency": currency, "time_usage_started": self.start,
                      "time_usage_ended": self.end, "is_forecast": False, **extra})

    def read(self, *pages):
        client = Mock()
        client.request_summarized_usages.side_effect = [
            Row(status=200, data=Row(items=items), next_page=str(index + 1) if index + 1 < len(pages) else None)
            for index, items in enumerate(pages)]
        return billing.report(client, object(), self.start, self.end)

    def test_report_net_and_utc_exclusive_window(self):
        status, cost = self.read([self.item(2.5)], [self.item(-1.5), self.item(9, is_forecast=True)])
        self.assertEqual((status, cost["amount"], cost["currency"]), ("ok", 1, "USD"))
        self.assertEqual(cost["start"], "2026-12-01T00:00:00+00:00")
        self.assertEqual(cost["end"], "2026-12-02T00:00:00+00:00")
        self.assertTrue(cost["endExclusive"])

    def test_decimal_cancellation_negative_net_and_outside_rows(self):
        outside = [self.item(90, time_usage_started=self.start - timedelta(days=1), time_usage_ended=self.start),
                   self.item(90, time_usage_started=self.end, time_usage_ended=self.end + timedelta(days=1))]
        self.assertEqual(self.read([*outside, self.item(0.1)], [self.item(0.2), self.item(-0.3)])[1]["amount"], 0)
        self.assertEqual(self.read([self.item(0.25)], [self.item(-1.5)])[1]["amount"], -1.25)
        self.assertEqual(self.read(outside), ("empty_report", None))
        self.assertEqual(self.read([self.item(1, time_usage_started=self.start - timedelta(days=1))]),
                         ("invalid_report", None))

    def test_repeated_page_discards_partial_total(self):
        client = Mock()
        client.request_summarized_usages.return_value = Row(status=200, data=Row(items=[self.item(5)]),
                                                            next_page="same")
        self.assertEqual(billing.report(client, object(), self.start, self.end), ("invalid_report", None))
        self.assertEqual(client.request_summarized_usages.call_count, 2)

    def test_explicit_zero_empty_and_mixed_currency(self):
        self.assertEqual(self.read([self.item(0)])[1]["amount"], 0)
        self.assertEqual(self.read([]), ("empty_report", None))
        self.assertEqual(self.read([self.item(0), self.item(0, "EUR")]), ("mixed_currency", None))
        self.assertEqual(self.read([self.item(float("nan"))]), ("invalid_report", None))

    def test_failed_observation_preserves_old_asof_and_window(self):
        source = billing.project({}, *self.read([self.item(0)]), self.now)
        later = self.now + timedelta(hours=2)
        denied = billing.project(source, "permission_denied", None, later)
        self.assertEqual(denied["monthCost"], source["monthCost"])
        self.assertEqual(denied["checkedAt"], later.isoformat())
        self.assertIsNone(denied["credit"])
        self.assertIsNone(billing.project({}, "permission_denied", None, later)["monthCost"])
        refreshed = billing.project(denied, *self.read([self.item(0.5)]), later)
        self.assertEqual(refreshed["monthCost"]["asOf"], later.isoformat())
        self.assertEqual(billing.project(refreshed, "permission_denied", None, self.now), refreshed)
        next_month = self.now.replace(year=2027, month=1)
        self.assertEqual(billing.project(refreshed, "empty_report", None, next_month)["monthCost"],
                         refreshed["monthCost"])


if __name__ == "__main__":
    unittest.main()
