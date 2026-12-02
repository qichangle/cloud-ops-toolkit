"""Publish A1-observed freshness without republishing the underlying records."""

import argparse
from contextlib import closing
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import sqlite3
import tempfile


LIVE = Path("/srv/cloudops-live/live.json")
HEALTH = Path("/var/www/cloudops/health.json")
ASSETS = Path("/srv/cloudops-owner/snapshot.json")
RESOURCES = Path("/srv/cloudops-owner/resources.json")
JOBS = Path("/var/lib/cloudops-device/jobs.db")
OUTPUT = Path("/var/lib/cloudops-freshness/freshness.json")
MAX_JSON_BYTES = 8 * 1024 * 1024
FUTURE_TOLERANCE = timedelta(seconds=90)
WINDOWS = {
    "hostProbes": 180, "siteA1": 180, "siteOffsite": 360,
    "windowsAssets": 2100, "windowsResources": 120, "windowsWorker": 180,
}


def read_json(path):
    try:
        with path.open("rb") as stream:
            raw = stream.read(MAX_JSON_BYTES + 1)
        if len(raw) <= MAX_JSON_BYTES:
            data = json.loads(raw.decode("utf-8"))
            if isinstance(data, dict):
                return data, None
    except FileNotFoundError:
        return {}, "missing"
    except OSError:
        return {}, "unavailable"
    except (ValueError, RecursionError):
        pass
    return {}, "invalid"


def read_worker(path):
    try:
        path.stat()
    except FileNotFoundError:
        return None, "missing"
    except OSError:
        return None, "unavailable"
    try:
        # Keep the normal SQLite locking and WAL rules. Never use immutable=1 on the live database.
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=2)) as db:
            db.execute("PRAGMA query_only=ON")
            row = db.execute("SELECT last_seen FROM worker WHERE singleton=1").fetchone()
        return (row[0], None) if row else (None, "missing")
    except sqlite3.Error:
        return None, "unavailable"


def stamp(raw, now):
    try:
        if type(raw) is int:
            at = datetime.fromtimestamp(raw, timezone.utc)
        elif isinstance(raw, str) and len(raw) <= 40:
            at = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        else:
            return None
        if at.tzinfo is not None and datetime(1970, 1, 1, tzinfo=timezone.utc) < at <= now + FUTURE_TOLERANCE:
            return at.astimezone(timezone.utc)
    except (ValueError, OverflowError, OSError):
        pass
    return None


def record(name, raw, status, now, **extra):
    at = stamp(raw, now)
    window = WINDOWS[name]
    if at is None and status not in ("missing", "unavailable", "invalid"):
        status = "missing" if raw is None else "invalid"
    return {"updatedAt": at.isoformat() if at else None,
            "stale": at is None or now - at > timedelta(seconds=window),
            "staleAfterSeconds": window, "status": status, **extra}


def field(data, key):
    return data.get(key) if isinstance(data, dict) else None


def status_in(raw, allowed):
    return raw if raw in allowed else "unknown"


def provider_auth(name, now):
    sample, error = read_json(Path(f"/var/lib/cloudops-{name}-snapshot/{name}.json"))
    observed = stamp(sample.get("updatedAt"), now)
    last_success = stamp(sample.get("lastSuccessAt"), now)
    status = sample.get("status")
    if (error or sample.get("schemaVersion") != 1 or observed is None
            or now - observed > timedelta(seconds=180)
            or status not in ("ok", "partial", "authorization-required")):
        status = "unavailable"
    return {"status": status, "observedAt": observed.isoformat() if observed else None,
            "lastSuccessAt": last_success.isoformat() if last_success and observed and last_success <= observed else None}


def billing_capability(now):
    report, error = read_json(ASSETS.with_name("phoenix-oci-billing.json"))
    if error == "missing":
        return "disabled"
    at = stamp(report.get("checkedAt"), now)
    if error or report.get("version") != 1 or not at or now - at > timedelta(minutes=35):
        return "unavailable"
    if report.get("status") == "permission_denied":
        return "permission_required"
    return "available" if report.get("status") == "ok" else "unavailable"


def collect(now):
    live, live_error = read_json(LIVE)
    health, health_error = read_json(HEALTH)
    assets, assets_error = read_json(ASSETS)
    resources, resources_error = read_json(RESOURCES)
    worker_at, worker_error = read_worker(JOBS)

    # A recent successful publication can still contain probe failures.
    hosts = live.get("hosts")
    if isinstance(hosts, list):
        host_count = len(hosts)
        responding = sum(isinstance(field(host, "sample"), dict) and bool(host["sample"]) for host in hosts)
        host_status = "unavailable" if responding == 0 else "ok" if responding == host_count else "partial"
    else:
        host_count = responding = None
        host_status = "invalid"

    # Use the actual observation times. A1 can retain a previous DediOne observation when its SSH probe fails.
    services = health.get("services")
    site = next((row for row in services if field(row, "key") == "apex-https"), None) if isinstance(services, list) else None
    offsite = live.get("offsite")
    offsite_error = "invalid" if offsite is not None and field(offsite, "scope") != "public" else None
    if offsite_error:
        offsite = None
    site_status = status_in(field(site, "status"), ("up", "down", "pending", "maintenance"))
    offsite_status = status_in(field(offsite, "state"), ("up", "down", "unknown"))
    last_site_check = field(offsite, "sampleOk")

    # On modern publishers, a Colab-only update may exist without a Windows resource row.
    local = field(resources.get("hosts"), "local")
    available = field(local, "available")
    resource_status = "ok" if available is True else "unavailable" if available is False else "unknown"
    last_resource_success = stamp(field(local, "sampleAt"), now)
    local_at = stamp(field(local, "at"), now)

    sources = {
        "hostProbes": record("hostProbes", live.get("updated"), live_error or host_status, now,
                             total=host_count, responding=responding),
        "siteA1": record("siteA1", field(site, "last"), health_error or site_status, now),
        "siteOffsite": record("siteOffsite", field(offsite, "checkedAt"), live_error or offsite_error or offsite_status, now,
                              lastCheckOk=last_site_check if type(last_site_check) is bool else None),
        "windowsAssets": record("windowsAssets", assets.get("updated"), assets_error or "ok", now),
        "windowsResources": record("windowsResources", field(local, "at"), resources_error or resource_status, now,
                                   lastSuccessAt=last_resource_success.isoformat()
                                   if last_resource_success and local_at and last_resource_success <= local_at else None),
        "windowsWorker": record("windowsWorker", worker_at, worker_error or "ok", now),
    }
    auth = {p: provider_auth(service, now) for p, service in (("colab", "colab"), ("gcp", "google"))}
    return {"schemaVersion": 1, "generatedAt": now.isoformat(), "sources": sources,
            "capabilities": {"colab": "available" if auth["colab"]["status"] == "ok" else "windows_required",
                             "ociBilling": billing_capability(now), "providerAuth": auth}}


def publish(payload):
    with tempfile.NamedTemporaryFile(dir=OUTPUT.parent, prefix=".freshness-", delete=False) as stream:
        staged = Path(stream.name)
        try:
            stream.write(payload.encode("utf-8"))
            stream.flush()
            os.fchmod(stream.fileno(), 0o640)
            os.replace(staged, OUTPUT)
        finally:
            staged.unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="Write the redacted projection to stdout only")
    args = parser.parse_args()
    try:
        payload = json.dumps(collect(datetime.now(timezone.utc)), ensure_ascii=False, allow_nan=False,
                             separators=(",", ":")) + "\n"
        if args.check:
            print(payload, end="")
        else:
            publish(payload)
    except Exception:
        # Exit status suffices. Source content and exception details must not reach logs.
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
