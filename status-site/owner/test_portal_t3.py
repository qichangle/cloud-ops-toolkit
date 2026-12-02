from datetime import datetime, timezone
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

import ai_usage_portal as ai
import portal_t3 as t3


class T3UsageProjectionTest(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "current.json"
        self.now = datetime(2026, 12, 2, 0, tzinfo=timezone.utc)

    def source(self, identifier, **changes):
        return {"id": identifier, "provider": "gpt", "product": "codex", "title": "Codex fixture",
                "accountAlias": "Fixture", "unit": "percent", "period": "dynamic",
                "durationMinutes": 10080, "total": 100, "used": "56", "remaining": None,
                "checkedAt": "2026-12-01T23:59:00Z", "nextResetAt": "2026-12-08T10:00:00Z", **changes}

    def read(self, windows, credits=(), native=None):
        self.path.write_text(json.dumps({"schemaVersion": 1, "windows": windows, "resetCredits": credits}),
                             encoding="utf-8")
        if native is None:
            row = t3.window(self.source("native", checkedAt="2026-12-01T23:57:00Z"))
            native = [{**row, "id": "codex-10080", "sourceKind": "native"}]
        return t3.read(native, self.path, self.now)

    def test_codex_merges_a_proven_identity_and_keeps_distinct(self):
        rows, _ = self.read([
            self.source("unknown", localCodexMatch="unknown"),
            self.source("sample", localCodexMatch="same"),
            self.source("other", localCodexMatch="distinct"),
            self.source("additional", durationMinutes=300, localCodexMatch="unknown"),
        ])
        self.assertEqual([row["id"] for row in rows], ["t3-sample", "t3-other", "t3-additional"])
        self.assertEqual(rows[0]["checkedAt"], "2026-12-01T23:59:00+00:00")

    def test_other_product_scope_values_and_reset_credits(self):
        rows, credits = self.read([
            self.source("claude", provider="claude", product="claude_code", unit="%", period="session",
                        total=None, used=None, remaining="36.5"),
            self.source("antigravity", provider="gemini", product="antigravity", accountAlias="user@example.test"),
            self.source("mismatched", provider="claude", product="antigravity"),
            self.source("too-old", provider="gemini", product="gemini_web", checkedAt="2026-11-30T00:00:00Z"),
        ], [self.source("card", provider="claude", product="claude_web", quantity="1", expiresAt="2027-01-03")])
        self.assertEqual([row["provider"] for row in rows], ["gpt", "claude", "gemini"])
        self.assertEqual((rows[1]["unit"], rows[1]["sourcePeriod"], rows[1]["total"],
                          ai.allowance(rows[1], self.now)["effectiveRemaining"]), ("percent", "session", "", "36.5"))
        self.assertEqual(rows[2]["accountAlias"], "")
        self.assertEqual((credits[0]["quantity"], credits[0]["expiresAt"]), ("1", "2027-01-03"))

    def test_absent_and_malformed_projection_is_optional(self):
        self.assertEqual(t3.read([], self.path, self.now), ([], []))
        self.path.write_text("{broken", encoding="utf-8")
        self.assertEqual(t3.read([], self.path, self.now), ([], []))

    def test_stale_and_absent_source_coverage_are_distinct(self):
        known = self.source("source-window", sourceStatus="available", reportedWindowCount=1)
        missing = self.source("gemini", provider="gemini", product="gemini_web", sourceStatus="not_exposed",
                              checkedAt=None, reportedWindowCount=0)
        report = t3.source_coverage({"schemaVersion": 1, "collectedAt": "2026-12-01T23:30Z",
                                    "sources": [known, missing]}, self.now)
        self.assertEqual(report["status"], "stale")
        self.assertEqual([row["sourceStatus"] for row in report["entries"]], ["stale", "not_exposed"])
        self.assertFalse(report["entries"][1]["checkedAt"])


if __name__ == "__main__":
    unittest.main()
