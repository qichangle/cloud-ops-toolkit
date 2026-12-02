import datetime as dt
import json
import subprocess
from threading import Event
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import oci_allowance as collector
from finance import oci_financial_cloud


class SubscriptionTests(unittest.TestCase):
    def setUp(self):
        self.now = dt.datetime(2026, 12, 1, tzinfo=dt.timezone.utc)
        self.expiry = self.now + dt.timedelta(days=28)
        self.config = {"tenancy": "test", "region": "us-phoenix-1"}
        self.item = SimpleNamespace(
            id="test-subscription", status="ACTIVE", service_name="Universal Credits",
            time_start=self.now, time_end=self.expiry, currency="SGD",
        )
        self.line = SimpleNamespace(
            product=SimpleNamespace(part_number="B88385"), status="ACTIVE",
            time_start=self.now, time_end=self.expiry, original_promo_amount="400",
            available_amount="0",
        )
        self.detail = SimpleNamespace(
            status="ACTIVE", service_name="Universal Credits", currency="SGD",
            subscribed_services=[self.line],
        )
        for name in ("OrganizationSubscriptionClient", "SubscriptionClient"):
            patcher = patch.object(collector.oci.onesubscription, name)
            patcher.start()
            self.addCleanup(patcher.stop)
        sleep = patch.object(collector.time, "sleep")
        sleep.start()
        self.addCleanup(sleep.stop)

    @staticmethod
    def service_error(status, code=None):
        return collector.oci.exceptions.ServiceError(status, code, {}, "private response")

    def test_transient_detail_failures_recover_and_keep_official_zero(self):
        failures = [
            self.service_error(404),
            collector.oci.exceptions.ConnectTimeout("private transport error"),
        ]
        with patch.object(collector, "subscription_rows", side_effect=[[self.item], *failures, [self.detail]]) as rows:
            summary, credit = collector.subscription_info(self.config, self.now)
        self.assertEqual(rows.call_count, 4)
        self.assertEqual(rows.call_args.kwargs, {
            "subscription_id": "test-subscription", "is_commit_info_required": True,
        })
        self.assertEqual(summary["kind"], "universal_credits_promotion")
        self.assertEqual(credit["state"], "observed")
        self.assertEqual((credit["remaining"], credit["total"], credit["currency"]), (0, 400, "SGD"))
        self.assertEqual(credit["expires_at"], self.expiry.isoformat())
        self.assertNotIn("read_error", credit)

    def test_connection_timeout_retries_and_preserves_only_sanitized_cause(self):
        failure = collector.oci.exceptions.ConnectTimeout("private transport error")
        with patch.object(collector, "subscription_rows", side_effect=failure) as rows:
            _, credit = collector.subscription_info(self.config, self.now)
        self.assertEqual(rows.call_count, 3)
        self.assertEqual(credit["read_error"], "组织订阅查询：建立网络连接超时")

    def test_detail_failure_retains_active_subscription_without_balance(self):
        with patch.object(collector, "subscription_rows", side_effect=[[self.item], *[self.service_error(404) for _ in range(3)]]) as rows:
            summary, credit = collector.subscription_info(self.config, self.now)
        self.assertEqual(rows.call_count, 4)
        self.assertEqual(summary["state"], "active")
        self.assertEqual(credit["state"], "service_unavailable")
        self.assertIsNone(credit["remaining"])
        self.assertEqual(credit["read_error"], "订阅余额明细：HTTP 404（无 OCI 错误码）")

    def test_code_bearing_access_error_does_not_retry_or_disclose_response(self):
        failure = self.service_error(404, "NotAuthorizedOrNotFound")
        with patch.object(collector, "subscription_rows", side_effect=failure) as rows:
            summary, credit = collector.subscription_info(self.config, self.now)
        rows.assert_called_once()
        self.assertEqual(summary["state"], "access_denied_or_not_found")
        self.assertEqual(credit["read_error"], "组织订阅查询：HTTP 404（NotAuthorizedOrNotFound）")
        self.assertIsNone(credit["remaining"])

    def test_successful_detail_response_with_missing_amount_remains_unverified(self):
        self.line.available_amount = None
        with patch.object(collector, "subscription_rows", side_effect=[[self.item], [self.detail]]) as rows:
            _, credit = collector.subscription_info(self.config, self.now)
        self.assertEqual(rows.call_count, 2)
        self.assertEqual(credit["state"], "balance_not_reported")
        self.assertIsNone(credit["remaining"])
        self.assertEqual(credit["read_error"], "订阅余额明细：未返回完整、有效的促销余额")

    def test_subscription_follows_all_pages_without_sdk_retry_wrapper(self):
        pages = iter([SimpleNamespace(data=[self.item], has_next_page=True, next_page="next"),
                      SimpleNamespace(data=SimpleNamespace(items=[self.detail]), has_next_page=False)])
        tokens = []

        def read_page(root, **kwargs):
            self.assertEqual(root, "test")
            tokens.append(kwargs.get("page"))
            return next(pages)

        with patch.object(collector.oci.pagination, "list_call_get_all_results", side_effect=AssertionError):
            rows, error = collector.subscription_read(read_page, "test")
        self.assertIsNone(error)
        self.assertEqual(rows, [self.item, self.detail])
        self.assertEqual(tokens, [None, "next"])

    def test_allowance_retains_sanitized_diagnostic_for_publisher(self):
        summary, credit = collector.empty_subscription("service_unavailable")
        credit["read_error"] = "订阅余额明细：HTTP 404（无 OCI 错误码）"
        with (
            patch.object(collector, "subscription_info", return_value=(summary, credit)),
            patch.object(collector, "tenancy_scope", return_value=(None, [], False, None)),
            patch.object(collector, "usage_rows", return_value=[]),
            patch.object(collector, "tenancy_plan", return_value={}),
            patch.object(collector, "billing_plan", return_value=None),
        ):
            result = collector.allowance(self.config)
        self.assertIsNone(result["credits"]["remaining"])
        self.assertIn("Oracle OneSubscription 本次读取失败（订阅余额明细：HTTP 404（无 OCI 错误码））。", result["notes"])


class FinancialCollectorTests(unittest.TestCase):
    account = {"type": "oci", "profile": "test", "region": "us-phoenix-1"}
    checked = "2026-12-01T22:39:05+00:00"

    def test_credit_starts_independently_and_survives_expired_metrics_process(self):
        credit_started = Event()
        _, credits = collector.empty_subscription("observed")
        credits.update(remaining=0, total=400, currency="SGD", expires_at="2026-12-29T23:59:59+00:00")

        def run(args, *, timeout, **kwargs):
            if "--credit-only" in args:
                credit_started.set()
                raw = {"observed_at": self.checked, "credits": credits, "subscription": {"state": "active"},
                       "metrics": {}, "notes": [], "sources": collector.SOURCES}
                return SimpleNamespace(stdout=json.dumps(raw).encode())
            self.assertIn("--metrics-only", args)
            self.assertTrue(credit_started.wait(1))
            raise subprocess.TimeoutExpired(args, timeout, stderr=b"private response")

        with (patch("finance.subprocess.run", side_effect=run),
              patch("finance.cloud", side_effect=ValueError("invalid inventory"))):
            cloud = oci_financial_cloud(self.account)
        self.assertIsNone(cloud["monthCost"])
        view = cloud["allowance"]
        self.assertEqual(view["balance"]["amount"], 0)
        self.assertEqual(view["balance"]["asOf"], self.checked)
        self.assertEqual(view["plan"]["state"], "active")
        self.assertEqual(view["notes"], ["OCI 用量与额度采集：读取超过 60 秒。"])

    def test_failed_credit_has_no_amount_or_success_time_and_cost_stays_separate(self):
        _, credits = collector.empty_subscription("service_unavailable")
        raw = {"observed_at": self.checked, "credits": credits, "subscription": {}, "metrics": {},
               "notes": ["Oracle OneSubscription 本次读取失败（响应不可用）。"], "sources": collector.SOURCES}
        cost = {"amount": 0, "currency": "SGD"}
        with (patch("finance.subprocess.run", return_value=SimpleNamespace(stdout=json.dumps(raw).encode())),
              patch("finance.cloud", return_value={"monthCost": cost})):
            cloud = oci_financial_cloud(self.account)
        self.assertIsNone(cloud["allowance"]["balance"]["amount"])
        self.assertIsNone(cloud["allowance"]["balance"]["asOf"])
        self.assertEqual(cloud["monthCost"], cost)


if __name__ == "__main__":
    unittest.main()
