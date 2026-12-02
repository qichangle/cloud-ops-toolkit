from datetime import datetime, timedelta, timezone
import json
import subprocess
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import cloud_inventory
import oci_cost
if sys.platform == "win32":
    # Exercise merged(), which does not use the Linux file lock.
    with patch.dict(sys.modules, {"fcntl": SimpleNamespace()}):
        import publish
else:
    import publish


class OCICostPublishTests(unittest.TestCase):
    def setUp(self):
        traffic = patch.object(publish.traffic_records, "merge_reports")
        traffic.start()
        self.addCleanup(traffic.stop)
        self.at = datetime(2026, 12, 1, 18, tzinfo=timezone.utc)
        self.account = {"id": "oci-main", "type": "oci", "profile": "test", "region": "us-phoenix-1"}

    def fields(self, when, value, status="ok"):
        start, end = oci_cost.window(when)
        cost = None if value is None else {"amount": value, "currency": "SGD", "start": start.isoformat(),
                                           "end": end.isoformat(), "endExclusive": True}
        return oci_cost.windows_observation(status, cost, when)

    def snapshot(self, fields, updated):
        return {"accounts": [{**self.account, "cloud": fields}], "hosts": [], "updated": updated.isoformat()}

    def test_update_failure_retains_amount_and_original_timestamp(self):
        later = self.at + timedelta(minutes=15)
        before = self.fields(self.at, 8)
        previous = self.snapshot(before, self.at)
        failed = publish.merged(previous, self.snapshot(self.fields(later, None, "empty_report"), later))
        cloud = failed["accounts"][0]["cloud"]
        self.assertEqual(cloud["monthCost"], before["monthCost"])
        self.assertEqual(cloud["monthCostStatus"], "empty_report")
        self.assertEqual(cloud["monthCostCheckedAt"], later.isoformat())
        new = self.fields(later + timedelta(minutes=15), 0)
        refreshed = publish.merged(failed, self.snapshot(new, later + timedelta(minutes=15)))
        self.assertEqual(refreshed["accounts"][0]["cloud"], new)

    def test_out_of_order_publish_keeps_latest_attempt_and_latest_success(self):
        newer = self.at + timedelta(minutes=15)
        latest_failure = self.fields(newer, None, "permission_denied")
        old_success = self.fields(self.at, -2)
        result = publish.merged(self.snapshot(latest_failure, newer), self.snapshot(old_success, self.at))
        self.assertEqual(result["updated"], newer.isoformat())
        self.assertEqual(result["accounts"][0]["cloud"], {**latest_failure, "monthCost": old_success["monthCost"]})
        older_failure = self.fields(self.at - timedelta(minutes=15), None, "timeout")
        result = publish.merged(result, self.snapshot(older_failure, newer + timedelta(minutes=15)))
        self.assertEqual(result["accounts"][0]["cloud"], {**latest_failure, "monthCost": old_success["monthCost"]})

    def test_legacy_and_new_month_history(self):
        legacy = {"monthCost": {key: value for key, value in self.fields(self.at, 0)["monthCost"].items()
                                if key in {"amount", "currency", "start", "end"}}}
        next_month = self.at.replace(year=2027, month=1)
        before = self.snapshot(legacy, self.at)
        result = publish.merged(before, self.snapshot(self.fields(next_month, None, "timeout"), next_month))
        saved = result["accounts"][0]["cloud"]["monthCost"]
        self.assertEqual(saved["amount"], 0)
        self.assertEqual(saved["asOf"], self.at.isoformat())
        self.assertTrue(saved["legacyTimestamp"])

    def test_legacy_publish_just_after_utc_month_rollover(self):
        december_close = self.at.replace(day=31)
        january_open = datetime(2027, 1, 1, 0, 1, tzinfo=timezone.utc)
        legacy = {"monthCost": self.fields(december_close, 2)["monthCost"]}
        result = publish.merged(None, self.snapshot(legacy, january_open))
        cost = result["accounts"][0]["cloud"]["monthCost"]
        self.assertEqual(cost["start"], "2026-12-01T00:00:00+00:00")
        self.assertEqual(cost["asOf"], january_open.isoformat())
        self.assertTrue(cost["legacyTimestamp"])

    def test_missing_cloud_result_is_a_failed_attempt(self):
        later = self.at + timedelta(minutes=15)
        before = self.fields(self.at, 1)
        failed = publish.merged(self.snapshot(before, self.at), self.snapshot(None, later))
        cloud = failed["accounts"][0]["cloud"]
        self.assertEqual(cloud["monthCostStatus"], "query_failed")
        self.assertEqual(cloud["monthCost"], before["monthCost"])

    def test_slow_process_can_only_discard_its_own_fields(self):
        official = self.fields(self.at, 0)
        for inventory_slow in (True, False):
            with self.subTest(inventory_slow=inventory_slow):
                def run(args, **_):
                    cost_only = "--cost-only" in args
                    if cost_only != inventory_slow:
                        raise subprocess.TimeoutExpired(args, 40)
                    result = official if cost_only else {"vms": [], "storage": {"count": 0}}
                    return SimpleNamespace(stdout=json.dumps(result))
                with patch.object(cloud_inventory.subprocess, "run", side_effect=run):
                    result = cloud_inventory.cloud(self.account)
                self.assertEqual(result["monthCostStatus"], "ok" if inventory_slow else "timeout")
                self.assertEqual(result["monthCost"], official["monthCost"] if inventory_slow else None)
                self.assertEqual(result["vms"], None if inventory_slow else [])

    def test_unrecognized_failure_hides_raw_reason(self):
        fields = self.fields(self.at, None, "query_failed")
        fields["monthCostStatus"] = "unsanitized example"
        result = publish.merged(None, self.snapshot(fields, self.at))
        self.assertEqual(result["accounts"][0]["cloud"]["monthCostStatus"], "query_failed")


if __name__ == "__main__":
    unittest.main()
