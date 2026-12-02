from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import threading
import unittest
from unittest.mock import patch
from uuid import uuid4

import device
import ai_usage_portal
import portal


class PortalTest(unittest.TestCase):
    def setUp(self):
        workspace = TemporaryDirectory()
        self.addCleanup(workspace.cleanup)
        self.root = Path(workspace.name)
        for module, name in ((portal, "portal.db"), (device, "sessions.db")):
            override = patch.object(module, "DB", str(self.root / name))
            override.start()
            self.addCleanup(override.stop)
        portal.initialize()
        ai_usage_portal.initialize()
        device.initialize_sessions()
        with closing(sqlite3.connect(device.DB)) as db, db:
            self.desktop = device.issue(db, "session", 120)
            self.phone = device.issue(db, "phone", 120)
            self.expired = device.issue(db, "session", -1)
        bridge = patch.object(device.manage, "bridge", side_effect=lambda action: {"observed":
            ai_usage_portal.codex_observations(self.root) if action == "portal-ai-usage"
            else portal.observations(self.root)})
        bridge.start()
        self.addCleanup(bridge.stop)
        server = ThreadingHTTPServer(("127.0.0.1", 0), device.Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.port = server.server_port
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)

    def call(self, kind, body=None, session=None, read_auth=False, origin=device.ORIGIN, basic=False):
        headers = {}
        if session:
            headers["Cookie"] = f"{device.COOKIE}={session}"
        if read_auth:
            headers["X-CloudOps-Viewer"] = "1"
        if basic:
            headers["Authorization"] = "Basic fixture"
        if body is not None:
            headers.update({"Origin": origin, "Content-Type": "application/json"})
        conn = HTTPConnection("127.0.0.1", self.port, timeout=4)
        with closing(conn):
            conn.request("GET" if body is None else "POST", portal.BASE + kind,
                         None if body is None else json.dumps(body).encode(), headers)
            response = conn.getresponse()
            self.assertEqual(response.getheader("Cache-Control"), "private, no-store")
            return response.status, json.loads(response.read())

    def test_permissions_and_collection_isolation(self):
        item = {"action": "create", "requestId": str(uuid4()), "item": {"title": "fixture"}}
        self.assertEqual(self.call("interests")[0], 403)
        self.assertEqual(self.call("interests", session=self.expired)[0], 403)
        self.assertFalse(self.call("interests", read_auth=True)[1]["writable"])
        self.assertEqual(self.call("interests", item, read_auth=True)[0], 403)
        self.assertEqual(self.call("interests", item, session=self.phone, origin="https://other.test")[0], 403)
        self.assertEqual(self.call("interests", item, session=self.phone, basic=True)[0], 403)
        self.assertEqual(self.call("interests", item, session=self.phone)[0], 200)
        self.assertTrue(self.call("interests", session=self.desktop)[1]["writable"])
        self.assertEqual(self.call("subscriptions", session=self.desktop)[1]["items"], [])

    def test_idempotency_revision_and_archive_restore(self):
        kind = "subscriptions"
        identifier = str(uuid4())
        create = {"action": "create", "requestId": identifier, "item": {
            "title": "fixture", "currency": "usd", "price": "9.99", "cycle": "monthly",
            "renewalDate": "2028-02-29", "url": "https://example.test/account"}}
        first = self.call(kind, create, self.desktop)
        self.assertEqual(first, self.call(kind, create, self.desktop))
        self.assertEqual(first[1]["item"]["currency"], "USD")
        update = {"action": "update", "id": identifier, "version": 1, "item": {"title": "changed"}}
        self.assertEqual(self.call(kind, update, self.desktop)[1]["item"]["version"], 2)
        self.assertEqual(self.call(kind, update, self.desktop)[1]["item"]["version"], 2)
        archive = {"action": "archive", "id": identifier, "version": 1}
        stale = self.call(kind, archive, self.desktop)
        self.assertEqual((stale[0], stale[1]["error"], stale[1]["item"]["version"]), (409, "version_conflict", 2))
        archive["version"] = 2
        self.assertTrue(self.call(kind, archive, self.desktop)[1]["item"]["archived"])
        self.assertEqual(self.call(kind, archive, self.desktop)[1]["item"]["version"], 3)
        restore = {"action": "restore", "id": identifier, "version": 3}
        self.assertFalse(self.call(kind, restore, self.desktop)[1]["item"]["archived"])
        self.assertEqual(self.call(kind, create, self.desktop)[1]["item"]["version"], 4)

    def test_concurrent_same_revision(self):
        kind = "interests"
        identifier = str(uuid4())
        self.call(kind, {"action": "create", "requestId": identifier, "item": {"title": "start"}}, self.desktop)

        def update(title):
            return self.call(kind, {"action": "update", "id": identifier, "version": 1,
                                   "item": {"title": title}}, self.desktop)[0]

        with ThreadPoolExecutor(2) as executor:
            self.assertEqual(sorted(executor.map(update, ["A", "B"])), [200, 409])

    def test_rejects_invalid_business_values(self):
        for field, value in (("price", 12), ("price", "1e2"), ("renewalDate", "2027-02-29"),
                             ("cycle", "fortnight"), ("url", "javascript:alert(1)"),
                             ("url", "https://example.test/path?token=value"),
                             ("url", "https://user:pass@example.test"), ("title", "\ud800"),
                             ("url", "https://example.test/%5cpath"), ("notes", "token=abc")):
            with self.subTest(field=field, value=value):
                self.assertEqual(self.call("subscriptions", {"action": "create", "requestId": str(uuid4()),
                    "item": {"title": "fixture", field: value}}, self.desktop)[0], 400)

    def test_observations_exclude_payload_and_billing_assumptions(self):
        now = "2026-11-01T01:00:00Z"
        (self.root / "owner-snapshot.json").write_text(json.dumps({"network": {"emergencyUsage": {
            "checkedAt": now, "total": 1024, "remainingBytes": 512, "expire": 1835654400,
            "token": "credential-fixture"}}}), encoding="utf-8")
        (self.root / "portal-resources.json").write_text(json.dumps({"aiUsage": {"observedAt": now,
            "subscription": {"windows": [{"durationMinutes": 300, "usedPercent": 23}], "price": 99}},
            "colab": {"balance": 100}}), encoding="utf-8")
        actual = self.call("subscriptions", read_auth=True)[1]["observed"]
        self.assertEqual([row["id"] for row in actual], ["network-emergency", "codex-usage"])
        for row in actual:
            self.assertTrue(row["source"] and row["asOf"])
            self.assertEqual([row[key] for key in ("price", "currency", "cycle", "renewalDate")], [""] * 4)
        self.assertNotIn("credential-fixture", json.dumps(actual))
        self.assertEqual(self.call("interests", read_auth=True)[1]["observed"], [])

    def test_ai_endpoint_uses_existing_permissions(self):
        kind = "ai-usage"
        payload = {"collection": "plans", "action": "create", "requestId": str(uuid4()),
                   "item": {"provider": "claude", "alias": "isolated fixture"}}
        self.assertEqual(self.call(kind)[0], 403)
        self.assertFalse(self.call(kind, read_auth=True)[1]["writable"])
        self.assertEqual(self.call(kind, payload, read_auth=True)[0], 403)
        self.assertEqual(self.call(kind, payload, session=self.phone, origin="https://other.test")[0], 403)
        self.assertEqual(self.call(kind, payload, session=self.phone)[0], 200)
        view = self.call(kind, read_auth=True)[1]
        self.assertEqual(view["plans"][0]["provider"], "claude")
        self.assertTrue(view["serverNow"])
        self.assertEqual(self.call("subscriptions", read_auth=True)[1]["items"], [])


if __name__ == "__main__":
    unittest.main()
