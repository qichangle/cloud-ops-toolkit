"""Owner maintenance state and the local, fixed-command Linux probe bridge."""

from collections import deque
from contextlib import closing
import datetime as dt
import json
import math
import os
from pathlib import Path
import socket
import sqlite3
import sys
import threading
import time


DB = "/var/lib/cloudops-device/manage.db"
PROBE_SOCKET = "/run/cloudops-manage-probe.sock"
LIVE_STATE = Path("/var/lib/cloudops-live")
LIVE_LIB = "/usr/local/lib/cloudops-live"
BODY_LIMIT = 8192
HOST_LIMIT = 200
NOTE_LIMIT = 500
FRAME_LIMIT = 65536
EVENT_LIMIT = 50
METRICS = ("cpuPercent", "memoryPercent", "diskPercent", "rxMbps", "txMbps")
RATE_LIMITS = {"update": (12, 10), "sample": (4, 15), "jobs": (6, 30)}
REQUESTS = {action: deque() for action in RATE_LIMITS}
RATE_LOCK = threading.Lock()
SAMPLE_SLOT = threading.BoundedSemaphore()


class RequestError(Exception):
    def __init__(self, status, code):
        super().__init__(code)
        self.status = status
        self.code = code


def now():
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="milliseconds")


def database():
    connection = sqlite3.connect(DB, timeout=3)
    connection.row_factory = sqlite3.Row
    return connection


def initialize():
    with closing(database()) as db, db:
        db.executescript("""
            CREATE TABLE IF NOT EXISTS maintenance (
                host TEXT PRIMARY KEY, maintenance INTEGER NOT NULL,
                note TEXT NOT NULL, version INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS events (
                id INTEGER PRIMARY KEY, at TEXT NOT NULL, action TEXT NOT NULL,
                host TEXT NOT NULL, summary TEXT NOT NULL
            );
        """)


def bounded_text(value, limit, *, empty=False):
    if not isinstance(value, str) or len(value) > limit or (not empty and not value) or "\x00" in value:
        return False
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def allow_request(action):
    count, seconds = RATE_LIMITS[action]
    with RATE_LOCK:
        recent = REQUESTS[action]
        current = time.monotonic()
        while recent and recent[0] <= current - seconds:
            recent.popleft()
        if len(recent) >= count:
            raise RequestError(429, "rate_limited")
        recent.append(current)


def frame(stream, limit):
    line = stream.readline(limit + 1)
    if len(line) > limit or not line.endswith(b"\n"):
        raise ValueError("Incomplete probe frame")
    return json.loads(line.decode("utf-8"))


def bridge(action, **fields):
    if not hasattr(socket, "AF_UNIX"):
        raise RequestError(503, "probe_service_unavailable")
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
            client.settimeout(17)
            client.connect(PROBE_SOCKET)
            client.sendall(json.dumps({"action": action, **fields}).encode("ascii") + b"\n")
            with client.makefile("rb") as reply:
                response = frame(reply, FRAME_LIMIT)
    except (OSError, ValueError) as error:
        raise RequestError(503, "probe_service_unavailable") from error
    if not isinstance(response, dict):
        raise RequestError(503, "probe_service_unavailable")
    if response.get("ok") is not True:
        status, code = {
            "host_not_found": (404, "host_not_found"),
            "probe_not_enrolled": (403, "probe_not_enrolled"),
            "sample_unavailable": (502, "sample_unavailable"),
            "roster_unavailable": (503, "roster_unavailable"),
        }.get(response.get("error"), (503, "probe_service_unavailable"))
        raise RequestError(status, code)
    return response


def host_row(host, record=None):
    return {
        **host, "maintenance": bool(record["maintenance"]) if record else False,
        "note": record["note"] if record else "", "version": record["version"] if record else 0,
    }


def state(can_manage):
    roster = bridge("roster")["hosts"]
    with closing(database()) as db, db:
        db.execute("BEGIN")
        settings = {row["host"]: row for row in db.execute("SELECT * FROM maintenance")}
        events = db.execute("SELECT at, action, host, summary FROM events ORDER BY id DESC LIMIT ?",
                            (EVENT_LIMIT,)).fetchall()
    return {"canManage": can_manage, "hosts": [host_row(h, settings.get(h["id"])) for h in roster],
            "events": [dict(event) for event in events]}


def event(db, at, action, host, summary):
    inserted = db.execute("INSERT INTO events (at, action, host, summary) VALUES (?, ?, ?, ?)",
                          (at, action, host, summary))
    db.execute("DELETE FROM events WHERE id <= ?", (inserted.lastrowid - EVENT_LIMIT,))


def update(payload):
    if (set(payload) != {"host", "maintenance", "note", "version"}
            or not bounded_text(payload["host"], HOST_LIMIT)
            or type(payload["maintenance"]) is not bool
            or not bounded_text(payload["note"], NOTE_LIMIT, empty=True)
            or type(payload["version"]) is not int
            or not 0 <= payload["version"] < 2**53 - 1):
        raise RequestError(400, "invalid_update")
    host_id = payload["host"]
    host = next((h for h in bridge("roster")["hosts"] if h["id"] == host_id), None)
    if host is None:
        raise RequestError(404, "host_not_found")
    with closing(database()) as db, db:
        db.execute("BEGIN IMMEDIATE")
        old = host_row(host, db.execute("SELECT * FROM maintenance WHERE host=?", (host_id,)).fetchone())
        if payload["version"] != old["version"]:
            raise RequestError(409, "version_conflict")
        enabled, note, version = payload["maintenance"], payload["note"], old["version"] + 1
        db.execute("""
            INSERT INTO maintenance VALUES (?, ?, ?, ?)
            ON CONFLICT(host) DO UPDATE SET
            maintenance=excluded.maintenance, note=excluded.note, version=excluded.version
        """, (host_id, enabled, note, version))
        summary = "已保存维护状态"
        if enabled != old["maintenance"]:
            summary = "已开启维护" if enabled else "已结束维护"
        event(db, now(), "update", host_id, summary)
    return {"ok": True, "host": {**host, "maintenance": enabled, "note": note, "version": version}}


def resample(payload):
    if set(payload) != {"host"} or not bounded_text(payload["host"], HOST_LIMIT):
        raise RequestError(400, "invalid_sample")
    if not SAMPLE_SLOT.acquire(blocking=False):
        raise RequestError(429, "sample_busy")
    try:
        result = bridge("sample", host=payload["host"])
        with closing(database()) as db, db:
            event(db, result["at"], "sample", payload["host"], "已重新采样")
        return result
    finally:
        SAMPLE_SLOT.release()


def read_roster(snapshot):
    hosts = json.loads(snapshot.read_bytes())["hosts"]
    if not isinstance(hosts, list):
        raise ValueError("Invalid asset roster")
    try:
        enrolled = json.loads((LIVE_STATE / "targets.json").read_bytes())
        targets = {(t["name"], t["account"]): t for t in enrolled}
    except (OSError, ValueError, KeyError, TypeError):
        targets = {}
    roster = {}
    for host in hosts:
        name = host["name"]
        if not bounded_text(name, HOST_LIMIT) or name in roster:
            raise ValueError("Invalid or duplicate asset name")
        roster[name] = targets.get((name, host["account"]))
    return roster


def sample_target(target):
    # Only the root-owned enrollment provides the target passed to the fixed probe.
    sys.path.insert(0, LIVE_LIB)
    from live import read_target

    raw = read_target(target).get("sample")
    if not isinstance(raw, dict):
        raise RequestError(502, "sample_unavailable")
    sample = {}
    for key in METRICS:
        value = raw.get(key)
        sample[key] = value if type(value) in (int, float) and math.isfinite(value) and value >= 0 else None
    if all(value is None for value in sample.values()):
        raise RequestError(502, "sample_unavailable")
    return {"ok": True, "sample": sample, "at": now()}


def job_inventory_projection(snapshot):
    try:
        data = json.loads(snapshot.read_bytes())
        accounts = [a for a in data["accounts"] if a.get("id") == "gcp-main" and a.get("type") == "gcp"]
        cloud = (accounts[0].get("cloud") or {}) if len(accounts) == 1 else {}
        targets = [
            {"account": "gcp-main", "name": vm.get("name"), "zone": vm.get("location"),
             "expectedId": vm.get("id"), "state": vm.get("state")}
            for vm in cloud.get("vms") or []
            if isinstance(vm, dict)
        ]
        domains = [
            {"domain": row.get("name"), "account": row.get("account")}
            for row in data.get("domains", [])
            if isinstance(row, dict)
        ]
        return {"ok": True, "updated": data["updated"], "targets": targets, "domains": domains}
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
        raise RequestError(503, "roster_unavailable") from error


def probe_request(request, snapshot):
    if request == {"action": "job-inventory"}:
        return job_inventory_projection(snapshot)
    if request == {"action": "roster"}:
        host = None
    elif (isinstance(request, dict) and set(request) == {"action", "host"}
          and request["action"] == "sample" and bounded_text(request["host"], HOST_LIMIT)):
        host = request["host"]
    else:
        raise RequestError(400, "invalid_probe_request")
    try:
        roster = read_roster(snapshot)
    except (OSError, ValueError, KeyError, TypeError) as error:
        raise RequestError(503, "roster_unavailable") from error
    if host is None:
        return {"ok": True, "hosts": [
            {"id": name, "name": name, "canProbe": target is not None}
            for name, target in roster.items()
        ]}
    if host not in roster:
        raise RequestError(404, "host_not_found")
    if roster[host] is None:
        raise RequestError(403, "probe_not_enrolled")
    return sample_target(roster[host])


def serve_bridge():
    try:
        request = frame(sys.stdin.buffer, BODY_LIMIT)
        credentials = Path(os.environ["CREDENTIALS_DIRECTORY"])
        if request == {"action": "portal-subscriptions"}:
            from portal import observations

            result = {"ok": True, "observed": observations(credentials)}
        elif request == {"action": "portal-ai-usage"}:
            from ai_usage_portal import codex_observations

            result = {"ok": True, "observed": codex_observations(credentials)}
        else:
            result = probe_request(request, credentials / "owner-snapshot.json")
    except RequestError as error:
        result = {"ok": False, "error": error.code}
    except (OSError, ValueError, KeyError):
        result = {"ok": False, "error": "probe_service_unavailable"}
    print(json.dumps(result, ensure_ascii=True, allow_nan=False), flush=True)


if __name__ == "__main__":
    if sys.argv[1:] != ["bridge"]:
        sys.exit("Expected bridge")
    serve_bridge()
