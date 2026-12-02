from contextlib import closing
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest

from collect import collect
from publish import publish, validate


NOW = datetime(2026, 12, 1, tzinfo=timezone.utc)
END = int(NOW.timestamp())
START = END - 7 * 86400


class ProjectionTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.db = self.root / "source with spaces.db"
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.executescript("""
                CREATE TABLE proxy_request_logs (
                    request_id TEXT PRIMARY KEY, app_type TEXT, data_source TEXT, status_code INTEGER,
                    created_at INTEGER, model TEXT, pricing_model TEXT, input_tokens INTEGER,
                    output_tokens INTEGER, cache_read_tokens INTEGER, cache_creation_tokens INTEGER,
                    input_token_semantics INTEGER, input_cost_usd TEXT, output_cost_usd TEXT,
                    cache_read_cost_usd TEXT, cache_creation_cost_usd TEXT, total_cost_usd TEXT,
                    provider_id TEXT, error_message TEXT
                );
                CREATE TABLE model_pricing (
                    model_id TEXT PRIMARY KEY, input_cost_per_million TEXT, output_cost_per_million TEXT,
                    cache_read_cost_per_million TEXT, cache_creation_cost_per_million TEXT
                );
                INSERT INTO model_pricing VALUES ('normal', '5', '10', '1', '2');
                INSERT INTO model_pricing VALUES ('free-cache', '5', '10', '0', '2');
                INSERT INTO model_pricing VALUES ('free-write', '5', '10', '1', '0');
                CREATE TABLE usage_daily_rollups (total_cost_usd TEXT);
                INSERT INTO usage_daily_rollups VALUES ('9999999');
            """)

    def add(self, identifier, *, app="codex", source="codex_session", time=END - 1, status=200,
            model="normal", pricing=None, tokens=(100, 20, 25, 0, 0), costs=("0",) * 5):
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute("INSERT INTO proxy_request_logs VALUES (" + ",".join("?" * 19) + ")",
                         (identifier, app, source, status, time, model, pricing, *tokens, *costs,
                          "private-provider", "private-error"))

    def test_scope_boundaries_duplicates_and_decimal_values(self):
        self.add("start", time=START, model="retired",
                 costs=("0.1", "0.2", "0.000000000001", "0", "0.300000000001"))
        self.add("last", costs=("0.1", "0", "0", "0", "0.1"))
        with self.assertRaises(sqlite3.IntegrityError):
            self.add("last")
        for key, kwargs in {
            "millis": dict(time=(END - 1) * 1000), "end": dict(time=END), "old": dict(time=START - 1),
            "proxy": dict(source="proxy"), "failure": dict(status=429),
            "unknown": dict(app="other"), "unpriced": dict(model="missing"),
        }.items():
            self.add(key, **kwargs)
        before = self.db.read_bytes()
        result = collect(self.db, NOW)
        self.assertEqual(self.db.read_bytes(), before)
        self.assertEqual(collect(self.db, NOW), result)
        codex, *other = result["products"]
        self.assertEqual((codex["successfulRequests"], codex["unpricedCount"], codex["pricedUsd"]),
                         (3, 1, "0.400000000001"))
        self.assertEqual(codex["firstEventAt"], result["rangeStartAt"])
        self.assertEqual(codex["lastEventAt"], result["lastEventAt"])
        self.assertTrue(all(row["pricedUsd"] is None and row["successfulRequests"] == 0 for row in other))
        self.assertNotIn("private-", json.dumps(result))

    def test_zero_only_with_rate_evidence(self):
        self.add("known", tokens=(50, 0, 50, 0, 0), pricing="free-cache")
        self.add("write", tokens=(50, 0, 0, 50, 1), pricing="free-write")
        self.add("mismatch", tokens=(50, 0, 50, 0, 0), model="free-cache", pricing="missing")
        self.add("default", model="missing")
        self.add("invalid-cost", costs=("0.1", "0.1", "0", "0", "0.3"))
        self.add("no-usage", tokens=(0, 0, 0, 0, 2))
        row = collect(self.db, NOW)["products"][0]
        self.assertEqual((row["pricedUsd"], row["successfulRequests"], row["unpricedCount"]), ("0", 6, 4))

    def test_missing_source_is_failure_and_old_event_time_survives(self):
        with self.assertRaises(sqlite3.OperationalError):
            collect(self.root / "missing.db", NOW)
        self.add("old", time=START - 1)
        data = collect(self.db, NOW)
        self.assertEqual(data["lastEventAt"], "2026-11-23T23:59:59Z")
        self.assertIsNone(data["products"][0]["lastEventAt"])

    def test_schema_rejects_unknown_fields_and_inconsistent_data(self):
        data = collect(self.db, NOW)
        for key, value in (("products", [data["products"][0]] * 4), ("account", "private"),
                           ("lastEventAt", data["rangeEndAt"]), ("schemaVersion", True)):
            bad = deepcopy(data)
            bad[key] = value
            with self.assertRaises((ValueError, KeyError)):
                validate(bad)
        data["products"][0]["pricedUsd"] = "0"
        with self.assertRaises(ValueError):
            validate(data)

    @unittest.skipUnless(os.name == "posix", "A1 file security and flock are POSIX-specific")
    def test_atomic_publish_rejects_duplicates_stale_and_malformed_without_rewriting(self):
        raw = json.dumps(collect(self.db, NOW)).encode()
        kwargs = dict(root=self.root, now=NOW, owner=os.getuid(), group=os.getgid())
        publish(raw, **kwargs)
        target = self.root / "current.json"
        before = target.stat()
        for bad in (raw, b'{"schemaVersion":1,"schemaVersion":1}', b"{}", b"x" * 8193,
                    json.dumps(collect(self.db, NOW - timedelta(minutes=11))).encode()):
            with self.assertRaises(ValueError):
                publish(bad, **kwargs)
        self.assertEqual(target.stat().st_mtime_ns, before.st_mtime_ns)
        self.assertEqual(before.st_mode & 0o777, 0o640)
        self.assertEqual(json.loads(target.read_bytes()), json.loads(raw))


if __name__ == "__main__":
    unittest.main()
