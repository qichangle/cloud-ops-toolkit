"""Serve the Cloud Ops Toolkit dashboard on loopback."""

import argparse
from contextlib import closing
from datetime import datetime, timedelta, timezone
from http.server import ThreadingHTTPServer
import mimetypes
import os
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from threading import Lock
import time
from urllib.parse import urlsplit
from uuid import uuid4

import demo
import ai_usage_portal as ai
import device
import jobs
import manage
import portal


SITE = Path(__file__).resolve().parents[1]
STATIC = {"/": SITE / "portal/index.html", "/subscriptions/": SITE / "portal/subscriptions/index.html",
          "/owner/dashboard-time.js": SITE / "owner/dashboard-time.js"}
STATIC.update({f"/portal-assets/{name}": SITE / "portal/assets" / name for name in (
    "portal.css", "portal-common.js", "subscriptions.css", "subscriptions.js", "dashboard.css", "dashboard.js",
)})
LEGACY = portal.BASE + "subscriptions"
COMPUTE = "/api/compute"
DEMO_PLANS = {"t4", "l4", "cpu"}
LOCK = Lock()


class Dashboard(device.Handler):
    def do_GET(self):
        path = urlsplit(self.path).path
        if path == "/favicon.ico":
            return self.reply(204)
        if path in STATIC:
            body = STATIC[path].read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", mimetypes.guess_type(STATIC[path])[0] + "; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-cache")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Security-Policy",
                             "default-src 'none'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
                             "img-src 'self' data:; connect-src 'self'; form-action 'self'; "
                             "base-uri 'none'; frame-ancestors 'none'")
            self.end_headers()
            self.wfile.write(body)
        elif path == "/api/dashboard":
            self.manage_reply(self.dashboard)
        elif not self.server.simulation or self.path in (ai.PATH, LEGACY):
            super().do_GET()
        else:
            self.reply(404)

    def do_POST(self):
        if self.path == COMPUTE and self.server.simulation:
            return self.manage_reply(self.simulate)
        if not self.server.simulation or self.path in (ai.PATH, LEGACY):
            return super().do_POST()
        self.reply(404)

    def paired_writer(self):
        return not self.server.read_only if self.server.simulation else super().paired_writer()

    def manage_reader(self):
        return self.paired_writer() if self.server.simulation else super().manage_reader()

    def device_grants(self):
        return None if self.server.simulation else super().device_grants()

    def ai_usage_get(self):
        if self.server.simulation:
            return ai.view(self.paired_writer())
        return super().ai_usage_get()

    def portal_get(self, kind):
        if self.server.simulation:
            return portal.view(kind, self.paired_writer())
        return super().portal_get(kind)

    def dashboard(self):
        self.manage_reader()
        sample = self.server.simulation
        if sample:
            hosts = [
                {"name": "Compute node", "provider": "OCI", "status": "Sample · Running"},
                {"name": "Build worker", "provider": "Google Cloud", "status": "Sample · Running"},
                {"name": "GPU workspace", "provider": "Colab", "status": "Sample · Stopped"},
            ]
            applications = demo.request("applications")["applications"]
            for job in applications:
                job["releaseState"] = demo.request("handoff", launchId=job["id"])["release"]["state"]
        else:
            data = portal.read_snapshot(self.server.snapshot) if self.server.snapshot else {}
            rows = data.get("hosts", []) if isinstance(data, dict) else []
            hosts = [{"name": str(row.get("name", ""))[:100], "provider": "Registered host",
                      "status": "Sample available" if row.get("sample") else "No sample"}
                     for row in rows[:100] if isinstance(row, dict)]
            applications = [{key: row[key] for key in ("id", "provider", "planId", "status")}
                            for row in self.manage_get(jobs.view)["jobs"] if row["kind"] == jobs.LAUNCH_CONFIRM]
        return {"simulation": sample, "writable": self.paired_writer(), "hosts": hosts,
                "providers": ["OCI", "Google Cloud", "Colab"], "applications": applications}

    def simulate(self):
        if not self.paired_writer() or self.headers.get_all("Origin", []) != [device.ORIGIN]:
            raise manage.RequestError(403, "paired_same_origin_required")
        frame = self.manage_body()
        if set(frame) != {"operation", "arguments"} or not isinstance(frame["arguments"], dict):
            raise manage.RequestError(400, "invalid_request")
        operation, arguments = frame["operation"], frame["arguments"]
        if operation not in ("preview", "apply", "release"):
            raise manage.RequestError(400, "invalid_operation")
        plan = arguments.get("planId")
        if operation == "preview":
            if arguments.get("provider") != "colab" or not isinstance(plan, str) or plan not in DEMO_PLANS:
                raise manage.RequestError(400, "invalid_demo_selection")
        if operation == "apply" and (not isinstance(plan, str) or plan not in DEMO_PLANS):
            raise manage.RequestError(400, "invalid_demo_selection")
        with LOCK:
            result = demo.request(operation, write=True, **arguments)
            if not result["ok"]:
                return result["status"], result
            job = result["job"]
            if job["status"] == "queued":
                if operation == "preview":
                    demo.finish(job["id"], plans=[{"id": plan, "label": plan.upper(), "status": "ready",
                                                   "reason": "", "detail": "Simulated", "cost": "Sample only"}])
                else:
                    demo.finish(job["id"])
                if operation == "apply":
                    handoff = demo.request("handoff", launchId=job["id"])
                    demo.api.verify_use("example-project", job["id"], None, handoff["expectedIdentity"]["sessionName"])
            return demo.request("job", id=job["id"])


def initialize(directory):
    device.DB = directory / "sessions.db"
    jobs.DB = directory / "jobs.db"
    portal.DB = directory / "portal.db"
    manage.DB = directory / "manage.db"
    device.initialize_sessions()
    jobs.initialize()
    manage.initialize()
    portal.initialize()
    ai.initialize()


def seed_demo(directory):
    initialize(directory)
    demo.configure(directory)
    now = datetime.now(timezone.utc)
    plan = str(uuid4())
    entries = (
        ("plans", plan, {"provider": "gpt", "alias": "示例工作账号", "planName": "示例 AI 订阅"}),
        ("windows", str(uuid4()), {"planId": plan, "title": "示例使用窗口", "unit": "percent",
                                  "total": "100", "used": "36", "remaining": "64", "period": "fixed",
                                  "nextResetAt": (now + timedelta(hours=5)).isoformat(timespec="seconds"),
                                  "checkedAt": now.isoformat(timespec="seconds"), "source": "模拟数据"}),
    )
    for collection, identifier, item in entries:
        ai.change({"collection": collection, "action": "create", "requestId": identifier, "item": item},
                  authorize=lambda: True)
    portal.change("subscriptions", {"action": "create", "requestId": str(uuid4()),
                                    "item": {"title": "示例月度订阅", "price": "20", "currency": "USD",
                                             "cycle": "monthly"}})


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=28744)
    parser.add_argument("--state-dir", type=Path, help="Persistent state directory for authenticated operation")
    parser.add_argument("--snapshot", type=Path, help="Optional private asset snapshot in authenticated operation")
    parser.add_argument("--read-only", action="store_true", help="Run the temporary demo with writes disabled")
    parser.add_argument("--issue", action="store_true", help="Print a short-lived pairing ticket and exit")
    args = parser.parse_args()
    simulation = args.state_dir is None
    if (simulation and (args.issue or args.snapshot)) or (not simulation and args.read_only):
        parser.error("select either demo options or a persistent state directory")
    if not simulation:
        origin = urlsplit(device.ORIGIN)
        if (origin.scheme != "https" or not origin.hostname or origin.hostname.endswith(".invalid")
                or origin.path or origin.username or origin.query or origin.fragment):
            parser.error("set CLOUDOPS_PANEL_ORIGIN to the site's HTTPS origin")
        os.umask(0o077)
        args.state_dir.mkdir(parents=True, mode=0o700, exist_ok=True)
        initialize(args.state_dir)
        if args.issue:
            with closing(sqlite3.connect(device.DB)) as conn, conn:
                device.retire_expired(conn, int(time.time()))
                print(device.issue(conn, "ticket", device.TICKET_TTL))
            return
    with TemporaryDirectory(prefix="cloudops-web-") as temporary:
        with ThreadingHTTPServer(("127.0.0.1", args.port), Dashboard) as server:
            server.simulation, server.read_only, server.snapshot = simulation, args.read_only, args.snapshot
            endpoint = f"http://127.0.0.1:{server.server_port}"
            if simulation:
                device.ORIGIN = endpoint
                seed_demo(Path(temporary))
            print(f"Cloud Ops Toolkit: {endpoint}", flush=True)
            try:
                server.serve_forever()
            except KeyboardInterrupt:
                pass


if __name__ == "__main__":
    main()
