from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from threading import Thread
import unittest
from unittest.mock import patch

import device
import traffic_records as records
from manage import RequestError


class TrafficRecordsTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.patch = patch.object(records, "DB", self.root / "records.db")
        self.patch.start()
        self.addCleanup(self.patch.stop)

    def update(self, used, version=0, total="1000", account="standby"):
        return records.update({"account": account, "used": used, "total": total, "version": version})

    def test_original_and_retry_conflict_history(self):
        original = records.read_records()
        self.assertEqual([(r["used"], r["total"], r["asOf"]) for r in original],
                         [("4.45", "1000", "2026-12-01T12:03:32Z"),
                          ("42.26", "1024", "2026-12-01T11:27:43Z")])
        self.assertFalse(records.DB.exists())
        first = self.update("5.0")
        self.assertEqual(first, self.update("5", version=0))
        self.assertEqual(first, self.update("05.000", version=1))
        self.assertEqual(self.update("6", version=0)[0], 409)
        self.assertEqual(self.update("5", version=2)[0], 409)
        self.assertEqual(self.update("6", version=1)["records"][0]["version"], 2)
        with closing(sqlite3.connect(records.DB)) as db:
            self.assertEqual(db.execute("SELECT version, used FROM traffic_records WHERE account=? ORDER BY version",
                                        ("standby",)).fetchall(), [(0, "4.45"), (1, "5"), (2, "6")])

    def test_decimal_validation(self):
        for invalid in ("NaN", "Infinity", "-1", "1e2", "1000.000001", "0000000000", "1.0000001", 1.25):
            with self.subTest(value=invalid), self.assertRaises(RequestError):
                self.update(invalid)
        with self.assertRaises(RequestError):
            self.update("0", account="other")
        self.assertEqual(self.update("0", total="0")["records"][0]["used"], "0")

    def test_two_writers_only_one_version_commits(self):
        with ThreadPoolExecutor(max_workers=2) as pool:
            replies = list(pool.map(self.update, ("80", "90")))
        self.assertEqual(sum(isinstance(reply, dict) for reply in replies), 1)
        self.assertEqual(sum(isinstance(reply, tuple) and reply[0] == 409 for reply in replies), 1)
        self.assertEqual(records.read_records()[0]["version"], 1)

    def test_projection_preserves_vendor_and_snapshot_clock(self):
        self.update("50.125")
        vendor = {"traffic": {"status": "verified", "remainingBytes": 1}}
        row = {"id": "standby", "providerData": vendor}
        updated = "2026-12-01T12:00:01Z"
        snapshot = {"accounts": [row], "updated": updated}
        records.merge_reports(snapshot, None)
        self.assertEqual(snapshot["updated"], updated)
        self.assertIs(row["providerData"], vendor)
        self.assertEqual(row["reportedTraffic"]["used"], 50.125)
        previous = {"accounts": [{"id": "standby", "reportedTraffic": row["reportedTraffic"]}]}
        # A restarted or older collector may only supply the original inventory observation.
        row["reportedTraffic"] = {"unit": "GB", "asOf": "2026-12-01T12:03:32Z", "used": 4.45, "total": 1000}
        with patch.object(records, "read_records", side_effect=sqlite3.OperationalError):
            records.merge_reports(snapshot, previous)
        self.assertEqual(row["reportedTraffic"]["used"], 50.125)

    def test_http_uses_viewer_and_paired_same_origin_authorization(self):
        with patch.object(device, "DB", str(self.root / "sessions.db")):
            device.initialize_sessions()
            with closing(sqlite3.connect(device.DB)) as db, db:
                session = device.issue(db, "session", 90)
            with ThreadingHTTPServer(("127.0.0.1", 0), device.Handler) as server:
                thread = Thread(target=server.serve_forever, daemon=True)
                thread.start()

                def request(method, headers=None, body=None):
                    with closing(HTTPConnection(*server.server_address, timeout=4)) as connection:
                        connection.request(method, "/owner/manage/traffic", body, headers or {})
                        reply = connection.getresponse()
                        return reply.status, json.loads(reply.read())

                try:
                    self.assertEqual(request("GET")[0], 403)
                    viewer = {"X-CloudOps-Viewer": "1"}
                    self.assertFalse(request("GET", viewer)[1]["canManage"])
                    paired = {"Cookie": f"{device.COOKIE}={session}"}
                    self.assertTrue(request("GET", paired)[1]["canManage"])
                    payload = json.dumps({"account": "gateway", "used": "43", "total": "1024", "version": 0})
                    origin = {"Origin": device.ORIGIN}
                    self.assertEqual(request("POST", viewer | origin, payload)[0], 403)
                    self.assertEqual(request("POST", paired | {"Origin": "https://example.invalid"}, payload)[0], 403)
                    self.assertEqual(request("POST", paired | origin, payload)[0], 415)
                    self.assertFalse(records.DB.exists())
                    status, result = request("POST", paired | origin | {"Content-Type": "application/json"}, payload)
                    self.assertEqual(status, 200)
                    self.assertEqual(result["records"][1]["version"], 1)
                    self.assertEqual(request("GET", paired)[1], result)
                finally:
                    server.shutdown()
                    thread.join(4)


if __name__ == "__main__":
    unittest.main()
