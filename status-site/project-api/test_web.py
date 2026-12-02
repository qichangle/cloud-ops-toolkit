import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from unittest import TestCase
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from uuid import uuid4


WEB = Path(__file__).with_name("web.py")
SUBSCRIPTIONS = "/owner/manage/portal/ai-usage"


class DashboardTest(TestCase):
    def server(self, *flags):
        scratch = self.enterContext(TemporaryDirectory(prefix="cloudops-web-test-"))
        server = subprocess.Popen([sys.executable, "-B", str(WEB), "--port", "0", *flags],
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                                  env={**os.environ, "TEMP": scratch, "TMP": scratch, "TMPDIR": scratch})
        self.addCleanup(server.stdout.close)
        self.addCleanup(server.stderr.close)
        self.addCleanup(server.wait, 8)
        self.addCleanup(server.terminate)
        line = server.stdout.readline()
        self.assertTrue(line.startswith("Cloud Ops Toolkit: "), line)
        self.origin = line.strip().split()[-1]

    def request(self, path, body=None, origin=None):
        headers = {}
        if body is not None:
            headers = {"Content-Type": "application/json", "Origin": origin or self.origin}
            body = json.dumps(body).encode()
        with urlopen(Request(self.origin + path, data=body, headers=headers), timeout=5) as result:
            return result.read() if path.endswith("/") else json.load(result)

    def test_read_only_routes_deny_writes(self):
        self.server("--read-only")
        self.assertIn(b"Cloud Ops Toolkit", self.request("/"))
        self.assertIn(b"subscriptions.js", self.request("/subscriptions/"))
        self.assertFalse(self.request("/api/dashboard")["writable"])
        self.assertFalse(self.request(SUBSCRIPTIONS)["writable"])
        for endpoint in ("/api/compute", SUBSCRIPTIONS):
            with self.subTest(endpoint=endpoint), self.assertRaises(HTTPError) as denied:
                self.request(endpoint, {})
            self.assertEqual(denied.exception.code, 403)

    def test_simulated_lifecycle_deduplicates_and_reports_release(self):
        self.server()

        def compute(operation, **arguments):
            return self.request("/api/compute", {"operation": operation, "arguments": arguments})["job"]

        with self.assertRaises(HTTPError) as denied:
            self.request("/api/compute", {}, origin="https://example.invalid")
        self.assertEqual(denied.exception.code, 403)
        preview = compute("preview", requestId=str(uuid4()), provider="colab", planId="t4")
        self.assertEqual(preview["status"], "succeeded")
        launch = str(uuid4())
        fields = {"requestId": launch, "previewId": preview["id"], "planId": "t4", "confirmed": True}
        self.assertEqual(compute("apply", **fields)["id"], compute("apply", **fields)["id"])
        self.assertEqual(compute("release", requestId=str(uuid4()), launchId=launch, confirmed=True)["status"],
                         "succeeded")
        applications = self.request("/api/dashboard")["applications"]
        self.assertEqual([(row["id"], row["releaseState"]) for row in applications],
                         [(launch, "released_at_readback")])
