from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from uuid import uuid4

import ai_usage_portal as ai
import portal


class AIUsagePortalTest(unittest.TestCase):
    def setUp(self):
        work = TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.root = Path(work.name)
        override = patch.object(portal, "DB", str(self.root / "private.db"))
        override.start()
        self.addCleanup(override.stop)
        portal.initialize()
        ai.initialize()
        self.plan = self.create("plans", provider="gpt", alias="fixture", endsAt="2028-02-29")
        self.window = self.create("windows", planId=self.plan["id"], title="fixture", unit="percent",
                                  checkedAt="2026-01-01T22:05+08:00", remaining="52.50")

    def request(self, collection, **payload):
        return ai.change({"collection": collection, **payload}, lambda: True)

    def create(self, collection, **item):
        return self.request(collection, action="create", requestId=str(uuid4()), item=item)["item"]

    def use(self, card, receipt=None, when="2026-01-01T22:20:00+08:00"):
        return self.request("cards", action="use", id=card["id"], version=card["version"],
                            requestId=receipt or str(uuid4()), usedAt=when, notes="")

    def test_period_boundaries_and_expired_reports(self):
        now = datetime(2026, 1, 1, 15, tzinfo=timezone.utc)
        row = {"period": "fixed", "anchorAt": "2026-01-01T23:00+08:00",
               "intervalMinutes": "60", "nextResetAt": "2026-01-01T14:00Z",
               "total": "100", "used": "50.050", "remaining": ""}
        computed = ai.allowance(row, now)
        self.assertEqual(computed["effectiveResetAt"], "2026-01-02T00:00:00+08:00")
        self.assertEqual(computed["resetState"], "estimated")
        self.assertEqual(computed["effectiveRemaining"], "49.950")
        manual = ai.countdown({**row, "nextResetAt": "2026-01-01T15:01Z"}, now)
        self.assertEqual(manual["resetState"], "confirmed")
        for period in ("rolling", "dynamic", "custom", ""):
            self.assertEqual(ai.countdown({**row, "period": period}, now)["resetState"], "needs_review")
        self.assertEqual(ai.countdown({**row, "period": "dynamic", "nextResetAt": ""}, now)["resetState"], "unknown")

    def test_partial_amounts_and_date_only(self):
        snapshot = ai.view(True)
        window = snapshot["windows"][0]
        self.assertEqual((window["total"], window["effectiveUsed"], window["effectiveRemaining"]), ("", "", "52.50"))
        self.assertEqual(snapshot["plans"][0]["endsAt"], "2028-02-29")
        for value in ("2026-01-01T10:00", "2026-01-01T10:00+08:72", "2027-02-29T10:00Z"):
            with self.subTest(value=value), self.assertRaises(ai.RequestError):
                self.create("windows", planId=self.plan["id"], title="invalid", unit="tokens", nextResetAt=value)

    def test_concurrent_card_consumption_replays_exact_receipt(self):
        card = self.create("cards", title="fixture", quantity="1", windowId=self.window["id"])
        receipts = [str(uuid4()), str(uuid4())]
        with ThreadPoolExecutor(2) as pool:
            results = list(pool.map(lambda receipt: self.use(card, receipt), receipts))
        self.assertEqual(sum(isinstance(result, dict) for result in results), 1)
        winner = next(index for index, result in enumerate(results) if isinstance(result, dict))
        self.assertEqual(self.use(card, receipts[winner]), results[winner])
        snapshot = ai.view(True)
        self.assertEqual((len(snapshot["uses"]), snapshot["cards"][0]["remainingCount"]), (1, 0))
        self.assertEqual(snapshot["uses"][0]["planId"], self.plan["id"])
        self.assertEqual(snapshot["windows"][0]["effectiveRemaining"], "52.50")
        with self.assertRaisesRegex(ai.RequestError, "no_cards_remaining"):
            self.use(snapshot["cards"][0])
        with self.assertRaisesRegex(ai.RequestError, "quantity_below_recorded_uses"):
            self.request("cards", action="update", id=card["id"], version=snapshot["cards"][0]["version"],
                         item={"title": "fixture", "quantity": "0"})

    def test_card_links_and_exact_expiry(self):
        other = self.create("plans", provider="gemini", alias="other")
        with self.assertRaisesRegex(ai.RequestError, "window_plan_mismatch"):
            self.create("cards", title="wrong plan", quantity="1", planId=other["id"], windowId=self.window["id"])
        card = self.create("cards", title="expired", quantity="1", expiresAt="2026-01-01T14:20:00Z")
        with self.assertRaisesRegex(ai.RequestError, "card_expired_at_use"):
            self.use(card)
        self.assertEqual(len(ai.view(True)["uses"]), 0)
        earlier = self.use(card, when="2026-01-01T22:19:59+08:00")
        self.assertEqual(earlier["item"]["remainingCount"], 0)

    def test_observed_scope_and_missing_data(self):
        path = self.root / "portal-resources.json"
        path.write_text(json.dumps({"aiUsage": {"source": "codex_app_server",
            "status": "available", "observedAt": "2026-01-01T10:00Z", "subscription": {
                "windows": [{"durationMinutes": 300, "usedPercent": 34, "resetsAt": "2026-01-01T11:00Z"},
                            {"durationMinutes": 10080, "usedPercent": None, "resetsAt": "2026-01-06T12:30Z"}]
            }}, "colab": {"cost": 1}}), encoding="utf-8")
        rows = ai.codex_observations(self.root)
        self.assertEqual([row["id"] for row in rows], ["codex-300", "codex-10080"])
        self.assertEqual([row["total"] for row in rows], ["100", ""])
        self.assertEqual([row["provider"] for row in rows], ["gpt", "gpt"])
        self.assertTrue(all(not row["planId"] and row["checkedAt"] and row["nextResetAt"] for row in rows))
        stale = ai.projected_observations(rows, datetime(2026, 1, 1, 10, 7, tzinfo=timezone.utc))
        self.assertEqual([row["sourceStatus"] for row in stale], ["stale", "stale"])
        self.assertEqual(ai.projected_observations(rows, datetime(2026, 1, 2, 10, 1, tzinfo=timezone.utc)), [])


if __name__ == "__main__":
    unittest.main()
