"""Persistent, allowlisted owner jobs for Windows SSH and Phoenix workers."""

from contextlib import closing, contextmanager
import datetime as dt
import ipaddress
import json
import os
from pathlib import Path
import re
import secrets
import socket
import sqlite3
import stat
import struct
import sys
import time
from uuid import UUID, uuid4

import launch_catalog
from oci_shapes import BOOT_GB
import manage
from manage import RequestError


DB = "/var/lib/cloudops-device/jobs.db"
QUEUE_PAUSE = Path("/run/cloudops-queue-release.paused")
OCI_WORKER_SOCKET = Path("/run/cloudops-oci-jobs.sock")
OCI_JOB = "(kind IN ('launch-preview', 'launch-confirm', 'release-preview', 'launch-stop') AND json_extract(payload, '$.provider') IS 'oci')"
CLOUD_JOBS = {
    "google": "(kind IN ('gcp-start', 'gcp-stop') OR (kind IN ('launch-preview', 'launch-confirm', 'release-preview', 'launch-stop') "
              "AND json_extract(payload, '$.provider') IS 'gcp'))",
    "colab": "(kind = 'refresh-colab' OR (kind IN ('launch-preview', 'launch-confirm', 'launch-stop') "
             "AND json_extract(payload, '$.provider') IS 'colab'))",
}
CLOUD_PATHS = {worker: (Path(f"/etc/cloudops-{worker}/enable-jobs"), Path(f"/run/cloudops-{worker}-jobs.sock"))
               for worker in CLOUD_JOBS}
CLOUD_AUTH_SECONDS = 120
CLOUD_AUTH_STATES = {"ready", "authorization-required", "unavailable"}
REFRESH = "refresh-inventory"
REFRESH_COLAB = "refresh-colab"
READ_ONLY_REFRESH = {REFRESH, REFRESH_COLAB}
LAUNCH_PREVIEW = "launch-preview"
LAUNCH_CONFIRM = "launch-confirm"
LAUNCH_STOP = "launch-stop"
RELEASE_PREVIEW = "release-preview"
CANCEL_PENDING = "cancel-pending"
DISMISS_ALERTS = "dismiss-job-alerts"
ALERT_STATUSES = {"failed", "expired"}
RECENT_JOBS_LIMIT = 40
CANCELLABLE = {LAUNCH_PREVIEW, LAUNCH_CONFIRM}
PROVISION = {LAUNCH_PREVIEW, LAUNCH_CONFIRM, LAUNCH_STOP, RELEASE_PREVIEW}
PROVIDERS = {"colab", "oci", "gcp"}
PROVISION_PLAN_FIELDS = {"id", "label", "detail", "cost", "status", "reason"}
PROVISION_STATES = {"ready", "unknown", "unavailable", "permission"}
RELEASE_STATES = PROVISION_STATES | {
    "guard_required", "unsafe", "verify_required", "deleted", "disk_remaining",
    "confirmation_required", "rejected", "not_observed", "no_evidence", "retained",
}
OCI_RELEASE_MODES = {"retain-boot", "delete-boot"}
OCI_RECEIPT_FIELDS = {"instanceId": "instance", "bootVolumeId": "bootvolume",
                      "bootAttachmentId": "bootvolumeattachment", "compartmentId": "compartment", "imageId": "image"}
OCI_OCID_SUFFIX = {"compartment": r"\.", **dict.fromkeys(
    {"instance", "bootvolume", "bootvolumeattachment", "image"}, r"(?:phx|us-phoenix-1)\.\.?")}
OCI_AD = re.compile(r"(?:[A-Za-z0-9]+:)?PHX-AD-[123]")
OCI_RESOURCE_STATES = {"RUNNING", "STOPPED", "PROVISIONING", "STARTING", "STOPPING", "TERMINATING",
                       "TERMINATED", "AVAILABLE", "FAULTY", "RESTORING", "MOVING", "CREATING_IMAGE", "UNCONFIRMED"}
DNS_PREVIEW = "dns-preview"
DNS_APPLY = "dns-apply"
DNS = {DNS_PREVIEW, DNS_APPLY}
PREVIEW_VALIDITY = 10 * 60
POWER = {"gcp-start": ("TERMINATED", "RUNNING", "PENDING", "PROVISIONING", "STAGING"),
         "gcp-stop": ("RUNNING", "TERMINATED", "PENDING_STOP", "STOPPING")}
REQUIRES_INVENTORY = DNS | POWER.keys()
TTL = {REFRESH: 15 * 60, REFRESH_COLAB: 5 * 60, DNS_PREVIEW: 10 * 60, DNS_APPLY: 5 * 60,
       **dict.fromkeys(PROVISION | POWER.keys(), 5 * 60)}
ATTEMPTS = {REFRESH: 3, **dict.fromkeys(REQUIRES_INVENTORY | {REFRESH_COLAB, LAUNCH_PREVIEW}, 2),
            LAUNCH_CONFIRM: 1, LAUNCH_STOP: 1, RELEASE_PREVIEW: 1}
LEASE_SECONDS = 240
WORKER_FRAME_LIMIT = 48 * 1024
WORKER_ONLINE_SECONDS = 180
SNAPSHOT_MAX_AGE = 35 * 60
PHOENIX_CLOUD = Path("/var/lib/cloudops-phoenix-cloud/phoenix-cloud.json")
PHOENIX_MAX_AGE = 180
TARGET_FIELDS = ("account", "name", "zone", "expectedId")
DNS_FIELDS = ("domain", "host", "type", "value", "ttl")
RESOURCE = re.compile(r"[a-z](?:[a-z0-9-]{0,61}[a-z0-9])?")
PROVISION_ID = re.compile(r"[a-z0-9][a-z0-9-]{0,63}")
LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
INSTANCE_ID = re.compile(r"[1-9][0-9]{0,19}")
TOKEN = re.compile(r"[a-f0-9]{64}")


def connect():
    db = sqlite3.connect(DB, timeout=5)
    db.row_factory = sqlite3.Row
    return db


@contextmanager
def write_transaction():
    with closing(connect()) as db, db:
        db.execute("BEGIN IMMEDIATE")
        yield db


def initialize():
    with closing(connect()) as db, db:
        db.executescript("""
            CREATE TABLE IF NOT EXISTS jobs (
                id TEXT PRIMARY KEY, kind TEXT NOT NULL, payload TEXT NOT NULL,
                status TEXT NOT NULL, created INTEGER NOT NULL, updated INTEGER NOT NULL,
                expires INTEGER NOT NULL, available INTEGER NOT NULL, attempts INTEGER NOT NULL DEFAULT 0,
                lease TEXT, lease_until INTEGER, report_token TEXT, result TEXT,
                preview_id TEXT UNIQUE, plan_id TEXT, plan_expires INTEGER, executor TEXT
            );
            CREATE INDEX IF NOT EXISTS jobs_status ON jobs (status, available, created);
            CREATE TABLE IF NOT EXISTS job_events (
                seq INTEGER PRIMARY KEY, id TEXT NOT NULL, at INTEGER NOT NULL,
                event TEXT NOT NULL, summary TEXT
            );
            CREATE TABLE IF NOT EXISTS worker (
                singleton INTEGER PRIMARY KEY CHECK (singleton = 1), last_seen INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS oci_worker (
                singleton INTEGER PRIMARY KEY CHECK (singleton = 1), last_seen INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS cloud_worker (
                executor TEXT PRIMARY KEY, last_seen INTEGER NOT NULL,
                authorization TEXT, authorized_at INTEGER, activation TEXT
            );
            CREATE TABLE IF NOT EXISTS release_previews (
                preview_id TEXT PRIMARY KEY, launch_id TEXT NOT NULL,
                expires INTEGER NOT NULL, payload TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS oci_lifecycle_receipts (
                job_id TEXT PRIMARY KEY REFERENCES jobs(id), payload TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS phone_job_owners (job_id TEXT PRIMARY KEY, actor BLOB NOT NULL);
            CREATE INDEX IF NOT EXISTS phone_jobs_by_actor ON phone_job_owners(actor);
            CREATE TABLE IF NOT EXISTS job_cancellations (
                request_id TEXT PRIMARY KEY, job_id TEXT NOT NULL REFERENCES jobs(id)
            );
            CREATE TABLE IF NOT EXISTS job_alert_dismissals (
                job_id TEXT PRIMARY KEY REFERENCES jobs(id), dismissed_at INTEGER NOT NULL
            );
        """)
    with write_transaction() as db:
        columns = {column["name"] for column in db.execute("PRAGMA table_info(jobs)")}
        if "executor" not in columns:
            db.execute("ALTER TABLE jobs ADD COLUMN executor TEXT")
            # Legacy Google Cloud and Colab jobs were all served by Windows.
            # Legacy OCI receipts did not identify which worker served them.
            db.execute(f"""
                UPDATE jobs SET executor=CASE WHEN {OCI_JOB} THEN 'legacy-oci' ELSE 'windows' END
                WHERE attempts>0
            """)


def timestamp(value):
    return dt.datetime.fromtimestamp(value, dt.timezone.utc).isoformat() if value is not None else None


def epoch(value):
    instant = dt.datetime.fromisoformat(value)
    if instant.tzinfo is None:
        raise ValueError("Timezone required")
    return instant.timestamp()


def canonical_uuid(value):
    if not isinstance(value, str) or len(value) != 36:
        return None
    try:
        parsed = UUID(value)
    except ValueError:
        return None
    return str(parsed) if parsed.int and value.lower() == str(parsed) else None


def valid_target(target):
    if target.get("account") != "gcp-main":
        return False
    name, zone, expected = (target.get(key) for key in TARGET_FIELDS[1:])
    return (all(isinstance(value, str) and RESOURCE.fullmatch(value) for value in (name, zone))
            and isinstance(expected, str) and INSTANCE_ID.fullmatch(expected) and int(expected) < 2**64)


def dns_name(value):
    if not isinstance(value, str) or not 1 <= len(value) <= 254:
        return None
    name = (value[:-1] if value.endswith(".") else value).lower()
    if len(name) <= 253 and all(LABEL.fullmatch(label) for label in name.split(".")):
        return name
    return None


def valid_provision_id(value):
    return isinstance(value, str) and bool(PROVISION_ID.fullmatch(value))


def valid_provision_plan(plan):
    def bounded(value, maximum, allow_blank=False):
        return isinstance(value, str) and (allow_blank and value == "" or 0 < len(value) <= maximum and value.isprintable())

    return (isinstance(plan, dict) and set(plan) == PROVISION_PLAN_FIELDS and valid_provision_id(plan["id"])
            and isinstance(plan["status"], str) and plan["status"] in PROVISION_STATES
            and bounded(plan["label"], 72) and bounded(plan["detail"], 240) and bounded(plan["cost"], 240)
            and bounded(plan["reason"], 200, allow_blank=True))


def valid_provision_plans(plans):
    return (isinstance(plans, list) and len(plans) <= 12 and all(valid_provision_plan(plan) for plan in plans)
            and len({plan["id"] for plan in plans}) == len(plans))


def dns_target(request):
    domain = dns_name(request["domain"])
    host = request["host"]
    if host not in ("@", "*"):
        if isinstance(host, str) and host.startswith("*."):
            suffix = dns_name(host[2:])
            host = f"*.{suffix}" if suffix else None
        else:
            host = dns_name(host)
    kind, value, ttl = (request[key] for key in ("type", "value", "ttl"))
    if (not domain or "." not in domain or not host or len(host) > 253
            or (host != "@" and len(host) + 1 + len(domain) > 253)
            or type(ttl) is not int or not 1 <= ttl <= 86400):
        return None
    if kind in ("A", "AAAA") and isinstance(value, str) and len(value) <= 45 and "%" not in value:
        try:
            address = ipaddress.ip_address(value)
        except ValueError:
            return None
        value = str(address) if address.version == (4 if kind == "A" else 6) else None
    elif kind == "CNAME":
        value = dns_name(value)
        if value and "." not in value:
            return None
    else:
        return None
    return {"domain": domain, "host": host, "type": kind, "value": value, "ttl": ttl} if value else None


def phoenix_targets():
    try:
        with PHOENIX_CLOUD.open("rb") as stream:
            raw = stream.read(256 * 1024 + 1)
        if len(raw) > 256 * 1024:
            return None
        snapshot = json.loads(raw)
        if type(snapshot["schemaVersion"]) is not int or snapshot["schemaVersion"] != 1:
            return None
        source = snapshot["gcp"]
        if source["status"] not in ("ok", "partial") or not -30 <= time.time() - epoch(source["asOf"]) <= PHOENIX_MAX_AGE:
            return None
        rows = source["cloud"]["vms"]
        if not isinstance(rows, list):
            return None
        keys, identifiers, targets = set(), set(), []
        for row in rows:
            target = {"account": "gcp-main", "name": row["name"], "zone": row["location"],
                      "expectedId": row["id"], "state": row["state"]}
            key = (target["name"], target["zone"])
            if (not valid_target(target) or not isinstance(target["state"], str)
                    or not re.fullmatch("[A-Z_]{2,24}", target["state"]) or key in keys
                    or target["expectedId"] in identifiers):
                return None
            keys.add(key)
            identifiers.add(target["expectedId"])
            targets.append(target)
        return targets
    except (OSError, KeyError, TypeError, ValueError, OverflowError, RecursionError):
        return None


def inventory_view(kind=None):
    phoenix = None if kind in DNS else phoenix_targets()
    if kind in POWER and phoenix is not None:
        return {"targets": phoenix, "domains": {}}
    try:
        projection = manage.bridge("job-inventory")
        if not -60 <= time.time() - epoch(projection["updated"]) <= SNAPSHOT_MAX_AGE:
            raise ValueError("Stale Windows inventory")
        rows = [row for row in projection["targets"] if isinstance(row, dict) and valid_target(row)
                and isinstance(row.get("state"), str) and re.fullmatch("[A-Z_]{2,24}", row["state"])]
        domains = {}
        for row in projection["domains"]:
            name = dns_name(row.get("domain"))
            if name and "." in name and manage.bounded_text(row.get("account"), 200):
                domains[name] = None if name in domains else row["account"]
    except (RequestError, TypeError, ValueError, KeyError, AttributeError, OverflowError):
        return {"targets": phoenix, "domains": {}} if phoenix is not None else None
    by_location = {}
    for row in rows:
        key = (row["account"], row["name"], row["zone"])
        by_location[key] = None if key in by_location else row
    return {"targets": phoenix if phoenix is not None else [row for row in by_location.values() if row is not None],
            "domains": {name: account for name, account in domains.items() if account is not None}}


def target_state(current, payload):
    return next((row["state"] for row in current
                 if all(row[key] == payload[key] for key in TARGET_FIELDS)), None)


def can_cancel_pending(row, current):
    return (row["kind"] in CANCELLABLE and row["status"] == "queued" and row["attempts"] == 0
            and row["lease"] is None and row["lease_until"] is None and current < row["expires"])


def public_job(row, current, leased_at=None, *, can_manage=False, oci_inspectable=False):
    payload = json.loads(row["payload"])
    status = row["status"]
    result = json.loads(row["result"]) if row["result"] else None
    if status == "queued" and current >= row["expires"]:
        status = "expired"
        result = expiry_result(row)
    elif status == "running" and current >= row["lease_until"]:
        status, result = lost_lease(row, current)
    job = {"id": row["id"], "kind": row["kind"], "status": status,
            **{key: payload.get(key) for key in TARGET_FIELDS},
            "createdAt": timestamp(row["created"]), "updatedAt": timestamp(row["updated"]),
            "expiresAt": timestamp(row["expires"]), "attempts": row["attempts"], "result": result,
            "executor": row["executor"] if "executor" in row.keys() and row["executor"] != "legacy-oci" else None,
            "canCancelPending": bool(can_manage and can_cancel_pending(row, current))}
    if "alert_dismissed_at" in row.keys():
        terminal_alert = row["status"] in ALERT_STATUSES
        dismissed_at = row["alert_dismissed_at"] if terminal_alert else None
        job.update(alertDismissedAt=timestamp(dismissed_at),
                   canDismissAlert=bool(can_manage and terminal_alert and dismissed_at is None))
    if leased_at is not None:
        job["leasedAt"] = timestamp(leased_at)
    if row["kind"] in DNS:
        job.update({key: payload.get(key) for key in DNS_FIELDS})
        job["previewId"] = row["preview_id"]
        if row["kind"] == DNS_PREVIEW and status == "succeeded":
            job["previewExpiresAt"] = timestamp(row["plan_expires"])
    if row["kind"] in PROVISION:
        job.update(provider=payload.get("provider"), planId=payload.get("planId"),
                   previewId=row["preview_id"], launchId=payload.get("launchId"))
        if (gcp_launch_plan(row, status, payload) is not None
                or oci_inspectable and oci_launch_plan(row, status, payload) is not None):
            job["releaseInspectable"] = True
        if payload.get("provider") == "oci" and row["kind"] in {RELEASE_PREVIEW, LAUNCH_STOP}:
            job["releaseMode"] = payload["releaseMode"]
            if payload.get("reconcile") is True:
                job["reconcile"] = True
            if result:
                result.setdefault("releaseMode", job["releaseMode"])
                result.setdefault("releaseState", "verify_required")
                if row["kind"] == RELEASE_PREVIEW:
                    result.setdefault("releaseEligible", False)
                    result.setdefault("releaseExpiresAt", None)
        if row["kind"] == RELEASE_PREVIEW and result and result.get("releaseEligible"):
            if current >= epoch(result["releaseExpiresAt"]):
                result["releaseEligible"] = False
        if row["kind"] == LAUNCH_PREVIEW and status == "succeeded":
            job["previewExpiresAt"] = timestamp(row["plan_expires"])
            if result and valid_provision_plans(result.get("plans")):
                display = launch_catalog.presentation(payload.get("provider"), result["plans"])
                if display:
                    result["presentation"] = display
    return job


def view(can_manage):
    available = inventory_view() or {"targets": [], "domains": {}}
    current = int(time.time())
    with closing(connect()) as db, db:
        db.execute("BEGIN")
        worker = db.execute("SELECT last_seen FROM worker WHERE singleton=1").fetchone()
        oci_worker = db.execute("SELECT last_seen FROM oci_worker WHERE singleton=1").fetchone()
        cloud = {provider: cloud_status(db, executor, current)
                 for provider, executor in (("gcp", "google"), ("colab", "colab"))}
        rows = db.execute("""
            SELECT jobs.*, job_alert_dismissals.dismissed_at AS alert_dismissed_at
            FROM jobs LEFT JOIN job_alert_dismissals ON job_alert_dismissals.job_id=jobs.id
            ORDER BY jobs.created DESC, jobs.rowid DESC LIMIT ?
        """, (RECENT_JOBS_LIMIT,)).fetchall()
        first_leases = {}
        project_jobs = set()
        if rows:
            placeholders = ",".join("?" for _ in rows)
            ids = tuple(row["id"] for row in rows)
            first_leases = dict(db.execute(f"""
                SELECT id, MIN(at) FROM job_events WHERE event='leased' AND id IN ({placeholders})
                GROUP BY id
            """, ids))
            if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='project_api_v1_jobs'").fetchone():
                project_jobs = {row["job_id"] for row in db.execute(
                    f"SELECT job_id FROM project_api_v1_jobs WHERE job_id IN ({placeholders})", ids)}
    last_seen = worker["last_seen"] if worker else None
    oci_seen = oci_worker["last_seen"] if oci_worker else None
    return {"canManage": can_manage, "worker": {"lastSeen": timestamp(last_seen),
            "online": last_seen is not None and last_seen >= current - WORKER_ONLINE_SECONDS},
            "ociWorker": {"enabled": OCI_WORKER_SOCKET.exists(), "lastSeen": timestamp(oci_seen),
                          "online": oci_seen is not None and oci_seen >= current - 25},
            "executors": cloud,
            "launchActions": {"gcpRelease": True, "ociRelease": True},
            "jobs": [public_job(row, current, first_leases.get(row["id"]), can_manage=can_manage,
                                oci_inspectable=row["id"] not in project_jobs) for row in rows],
            "targets": available["targets"],
            "domains": sorted(available["domains"]),
            "launchCatalog": {provider: launch_catalog.presentation(provider) for provider in sorted(PROVIDERS)}}


def record(db, job_id, current, event, summary=None):
    db.execute("INSERT INTO job_events (id, at, event, summary) VALUES (?, ?, ?, ?)",
               (job_id, current, event, summary))


def set_state(db, row, current, status, result, *, delay=0, report_token=None):
    db.execute("""
        UPDATE jobs SET status=?, updated=?, available=?, lease=NULL, lease_until=NULL,
                        result=?, report_token=COALESCE(?, report_token)
        WHERE id=?
    """, (status, current, current + delay, json.dumps(result), report_token, row["id"]))
    record(db, row["id"], current, status, result["summary"])


def expiry_result(row):
    if row["attempts"] and (row["kind"] in POWER or row["kind"] in {DNS_APPLY, LAUNCH_CONFIRM, LAUNCH_STOP}):
        return {"ok": False, "summary": "确认已过期，上次操作结果未确认，请在云控制台核对"}
    return {"ok": False, "summary": "作业已过期"}


def lost_lease(row, current):
    retry = (current < row["expires"] and row["attempts"] < ATTEMPTS[row["kind"]]
             and ("executor" not in row.keys() or row["executor"] != "legacy-oci"))
    return ("queued" if retry else "failed",
            {"ok": False, "summary": "工作端未上报结果，等待重试" if retry else
             "工作端未上报结果，请核对实际状态"})


def recover(db, current):
    db.execute("DELETE FROM release_previews WHERE expires<=?", (current,))
    for row in db.execute("SELECT * FROM jobs WHERE status='queued' AND expires<=?", (current,)).fetchall():
        set_state(db, row, current, "expired", expiry_result(row))
    for row in db.execute("SELECT * FROM jobs WHERE status='running' AND lease_until<=?", (current,)).fetchall():
        status, result = lost_lease(row, current)
        set_state(db, row, current, status, result)


def enqueue_request(payload):
    kind = payload.get("kind")
    if isinstance(kind, str) and kind in READ_ONLY_REFRESH and set(payload) == {"kind"}:
        return kind, None, {}
    if kind == REFRESH and set(payload) == {"kind", "requestId"}:
        target = {}
    elif (kind == CANCEL_PENDING and set(payload) == {"kind", "jobId", "confirmed", "requestId"}
          and payload["confirmed"] is True and canonical_uuid(payload["jobId"])):
        target = {"jobId": canonical_uuid(payload["jobId"])}
    elif kind == DNS_PREVIEW and set(payload) == {"kind", "requestId", *DNS_FIELDS}:
        target = dns_target(payload)
        if target is None:
            raise RequestError(400, "invalid_dns_record")
    elif (kind == DNS_APPLY and set(payload) == {"kind", "requestId", "confirmed", "previewId"}
          and payload["confirmed"] is True and canonical_uuid(payload["previewId"])):
        target = {"previewId": canonical_uuid(payload["previewId"])}
    elif (kind == LAUNCH_PREVIEW and set(payload) in ({"kind", "requestId", "provider"},
                                                      {"kind", "requestId", "provider", "planId"})
          and isinstance(payload["provider"], str) and payload["provider"] in PROVIDERS):
        target = {"provider": payload["provider"]}
        if "planId" in payload:
            if not valid_provision_id(payload["planId"]) or not launch_catalog.supports(payload["provider"], payload["planId"]):
                raise RequestError(400, "invalid_launch_plan")
            target["planId"] = payload["planId"]
    elif (kind == LAUNCH_CONFIRM and set(payload) == {"kind", "requestId", "confirmed", "previewId", "planId"}
          and payload["confirmed"] is True and canonical_uuid(payload["previewId"]) and valid_provision_id(payload["planId"])):
        target = {"previewId": canonical_uuid(payload["previewId"]), "planId": payload["planId"]}
    elif (kind == RELEASE_PREVIEW and set(payload) in ({"kind", "requestId", "launchId"},
                                                      {"kind", "requestId", "launchId", "releaseMode"},
                                                      {"kind", "requestId", "launchId", "releaseMode", "reconcile"})
          and canonical_uuid(payload["launchId"])):
        target = {"launchId": canonical_uuid(payload["launchId"])}
        if "releaseMode" in payload:
            target["releaseMode"] = valid_release_mode(payload["releaseMode"])
        if "reconcile" in payload:
            if payload["reconcile"] is not True:
                raise RequestError(400, "invalid_job")
            target["reconcile"] = True
    elif (kind == LAUNCH_STOP and set(payload) in ({"kind", "requestId", "confirmed", "launchId"},
                                                  {"kind", "requestId", "confirmed", "launchId", "previewId"},
                                                  {"kind", "requestId", "confirmed", "launchId", "previewId", "releaseMode"})
          and payload["confirmed"] is True and canonical_uuid(payload["launchId"])):
        target = {"launchId": canonical_uuid(payload["launchId"])}
        if "previewId" in payload:
            if not canonical_uuid(payload["previewId"]):
                raise RequestError(400, "invalid_job")
            target["previewId"] = canonical_uuid(payload["previewId"])
        if "releaseMode" in payload:
            target["releaseMode"] = valid_release_mode(payload["releaseMode"])
    elif (isinstance(kind, str) and kind in POWER
          and set(payload) == {"kind", "confirmed", "requestId", *TARGET_FIELDS}
          and payload["confirmed"] is True and valid_target(payload)):
        target = {key: payload[key] for key in TARGET_FIELDS}
    else:
        raise RequestError(400, "invalid_job")
    job_id = canonical_uuid(payload["requestId"])
    if job_id is None:
        raise RequestError(400, "invalid_request_id")
    return kind, job_id, target


def valid_release_mode(value):
    if not isinstance(value, str) or value not in OCI_RELEASE_MODES:
        raise RequestError(400, "invalid_release_mode")
    return value


def existing_job(db, kind, job_id, payload, current):
    if job_id is None:
        return db.execute("SELECT * FROM jobs WHERE kind=? AND status IN ('queued', 'running') "
                          "AND ((status='running' AND lease_until>?) OR (status='queued' AND expires>?)) "
                          "LIMIT 1", (kind, current, current)).fetchone()
    if db.execute("SELECT 1 FROM job_cancellations WHERE request_id=?", (job_id,)).fetchone():
        raise RequestError(409, "request_id_conflict")
    existing = db.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
    if existing and kind == LAUNCH_PREVIEW and json.loads(existing["payload"]) != payload:
        raise RequestError(409, "request_id_conflict")
    if existing and (existing["kind"] != kind
                     or any(json.loads(existing["payload"]).get(key) != value
                            for key, value in payload.items())):
        raise RequestError(409, "request_id_conflict")
    if existing and kind == LAUNCH_STOP and existing["preview_id"] != payload.get("previewId"):
        raise RequestError(409, "request_id_conflict")
    if existing and kind in {LAUNCH_STOP, RELEASE_PREVIEW}:
        saved = json.loads(existing["payload"])
        if any(saved.get(key) != payload.get(key) for key in ("releaseMode", "reconcile")):
            raise RequestError(409, "request_id_conflict")
    if existing is None and kind in {DNS_APPLY, LAUNCH_CONFIRM}:
        existing = db.execute("SELECT * FROM jobs WHERE preview_id=?", (payload["previewId"],)).fetchone()
        if existing is not None and kind == LAUNCH_CONFIRM:
            if existing["status"] == "cancelled" or json.loads(existing["payload"]).get("planId") != payload["planId"]:
                raise RequestError(409, "preview_consumed")
    return existing


def dns_apply_payload(db, target, current):
    row = db.execute("SELECT * FROM jobs WHERE id=?", (target["previewId"],)).fetchone()
    if not row or row["kind"] != DNS_PREVIEW or row["status"] != "succeeded" or not row["plan_id"]:
        raise RequestError(409, "preview_required")
    expires = row["plan_expires"]
    if current >= expires:
        raise RequestError(409, "preview_expired")
    return {**json.loads(row["payload"]), **target, "planId": row["plan_id"]}, expires


def launch_payload(db, target, current):
    row = db.execute("SELECT * FROM jobs WHERE id=?", (target["previewId"],)).fetchone()
    if not row or row["kind"] != LAUNCH_PREVIEW or row["status"] != "succeeded" or row["plan_expires"] is None:
        raise RequestError(409, "preview_required")
    if current >= row["plan_expires"]:
        raise RequestError(409, "preview_expired")
    plans = json.loads(row["result"]).get("plans")
    if not valid_provision_plans(plans):
        raise RequestError(409, "preview_required")
    plan = next((plan for plan in plans if plan["id"] == target["planId"]), None)
    if plan is None or plan["status"] != "ready":
        raise RequestError(409, "plan_unavailable")
    provider = json.loads(row["payload"])["provider"]
    if row["executor"] != configured_executor(LAUNCH_CONFIRM, {"provider": provider}):
        raise RequestError(409, "preview_required")
    return {**target, "provider": provider, "plan": plan}, row["plan_expires"]


def stop_payload(db, target):
    launch = db.execute("SELECT * FROM jobs WHERE id=?", (target["launchId"],)).fetchone()
    if not launch or launch["kind"] != LAUNCH_CONFIRM or launch["status"] != "succeeded":
        raise RequestError(409, "launch_not_available")
    payload = json.loads(launch["payload"])
    if payload.get("provider") != "colab" or not valid_provision_plan(payload.get("plan")):
        raise RequestError(409, "launch_not_available")
    return {**target, "provider": "colab", "planId": payload["planId"], "plan": payload["plan"]}


def gcp_launch_plan(row, status, payload):
    if (row["kind"] != LAUNCH_CONFIRM or status not in {"succeeded", "failed", "expired"}
            or "executor" not in row.keys() or row["executor"] not in {"windows", "google"} or row["attempts"] < 1
            or payload.get("provider") != "gcp"):
        return None
    plan = payload.get("plan")
    if (valid_provision_plan(plan) and plan["status"] == "ready" and plan["id"] == payload.get("planId")
            and launch_catalog.supports("gcp", plan["id"])):
        return plan
    return None


def oci_launch_plan(row, status, payload):
    if (row["kind"] != LAUNCH_CONFIRM or status != "succeeded" or "executor" not in row.keys()
            or row["executor"] != "oci" or row["attempts"] != 1 or payload.get("provider") != "oci"
            or canonical_uuid(row["preview_id"]) is None or payload.get("previewId") != row["preview_id"]):
        return None
    plan = payload.get("plan")
    if (valid_provision_plan(plan) and plan["status"] == "ready" and plan["id"] == payload.get("planId")
            and launch_catalog.supports("oci", plan["id"]) and json.loads(row["result"] or "{}").get("ok") is True):
        return plan
    return None


def release_preview_target(db, target):
    row = db.execute("SELECT * FROM jobs WHERE id=?", (target["launchId"],)).fetchone()
    plan = gcp_launch_plan(row, row["status"], json.loads(row["payload"])) if row else None
    if plan is None:
        raise RequestError(409, "launch_not_available")
    return {**target, "provider": "gcp", "planId": plan["id"], "plan": plan}


def oci_release_target(db, target):
    launch_id = target["launchId"]
    row = db.execute("SELECT * FROM jobs WHERE id=?", (launch_id,)).fetchone()
    if row is None or json.loads(row["payload"]).get("provider") != "oci":
        raise RequestError(409, "launch_not_available")
    plan = oci_launch_plan(row, row["status"], json.loads(row["payload"]))
    # Project API OCI launches continue to require their explicitly authorized cleanup path.
    scoped = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='project_api_v1_jobs'").fetchone()
    if (plan is None or scoped and db.execute("SELECT 1 FROM project_api_v1_jobs WHERE job_id=?", (launch_id,)).fetchone()):
        raise RequestError(409, "launch_not_available")
    if not OCI_WORKER_SOCKET.exists():
        raise RequestError(503, "oci_worker_unavailable")
    return {**target, "provider": "oci", "planId": plan["id"], "plan": plan}


def oci_release_attempt(db, launch_id):
    return db.execute("""
        SELECT id, status, payload FROM jobs WHERE kind='launch-stop' AND json_extract(payload, '$.provider')='oci'
          AND json_extract(payload, '$.launchId')=? AND (attempts>0 OR status IN ('queued','running'))
        LIMIT 1
    """, (launch_id,)).fetchone()


def gcp_release_busy(db, launch_id):
    return db.execute("""
        SELECT 1 FROM jobs WHERE kind='launch-stop' AND json_extract(payload, '$.provider')='gcp'
          AND json_extract(payload, '$.launchId')=? AND (attempts>0 OR status IN ('queued','running'))
        LIMIT 1
    """, (launch_id,)).fetchone() is not None


def gcp_stop_target(db, target, current):
    target = release_preview_target(db, target)
    return release_stop_target(db, target, current)


def release_stop_target(db, target, current):
    preview_id, launch_id = target["previewId"], target["launchId"]
    preview = db.execute("""
        SELECT p.expires, j.payload, j.executor FROM release_previews AS p JOIN jobs AS j ON j.id=p.preview_id
        WHERE p.preview_id=? AND p.launch_id=? AND j.kind='release-preview'
            AND j.status='succeeded' AND p.expires>?
    """, (preview_id, launch_id, current)).fetchone()
    if preview is None:
        raise RequestError(409, "release_preview_required")
    if target["provider"] == "oci":
        original = json.loads(preview["payload"])
        if (preview["executor"] != "oci" or original.get("provider") != "oci"
                or original.get("releaseMode") != target["releaseMode"] or original.get("reconcile") is True):
            raise RequestError(409, "release_preview_required")
        busy = oci_release_attempt(db, launch_id)
        if not db.execute("SELECT 1 FROM oci_lifecycle_receipts WHERE job_id=?", (launch_id,)).fetchone():
            raise RequestError(409, "release_preview_required")
    else:
        busy = gcp_release_busy(db, launch_id)
    if busy or db.execute(
            "SELECT 1 FROM jobs WHERE preview_id=?", (preview_id,)).fetchone():
        raise RequestError(409, "release_already_attempted")
    db.execute("""
        UPDATE jobs SET result=json_set(result, '$.releaseEligible', json('false'))
        WHERE id IN (SELECT preview_id FROM release_previews WHERE launch_id=?)
    """, (launch_id,))
    db.execute("DELETE FROM release_previews WHERE launch_id=? AND preview_id<>?", (launch_id, preview_id))
    return target, preview["expires"]

def matching_provision_job(db, kind, target, statuses):
    placeholders = ",".join("?" for _ in statuses)
    rows = db.execute(f"SELECT * FROM jobs WHERE kind=? AND status IN ({placeholders})", (kind, *statuses))
    for row in rows:
        payload = json.loads(row["payload"])
        if all(payload.get(key) == value for key, value in target.items()):
            return row
    return None


def cancel_pending(request_id, job_id, actor=None):
    with write_transaction() as db:
        if QUEUE_PAUSE.exists():
            raise RequestError(503, "queue_maintenance")
        current = int(time.time())
        if actor is not None and not db.execute("SELECT 1 FROM phone_job_owners WHERE job_id=? AND actor=?",
                                                (job_id, actor)).fetchone():
            raise RequestError(403, "operation_not_granted")
        receipt = db.execute("SELECT job_id FROM job_cancellations WHERE request_id=?", (request_id,)).fetchone()
        if ((receipt is not None and receipt["job_id"] != job_id)
                or db.execute("SELECT 1 FROM jobs WHERE id=?", (request_id,)).fetchone()):
            raise RequestError(409, "request_id_conflict")
        row = db.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
        if row is None:
            raise RequestError(404, "job_not_found")
        if receipt is None:
            if row["kind"] not in CANCELLABLE:
                raise RequestError(409, "job_not_cancellable")
            if row["attempts"] != 0 or row["lease"] is not None or row["lease_until"] is not None:
                raise RequestError(409, "job_already_claimed")
            if row["status"] != "cancelled":
                if not can_cancel_pending(row, current):
                    raise RequestError(409, "job_not_cancellable")
                set_state(db, row, current, "cancelled",
                          {"ok": False, "summary": "作业尚未领取，已撤回"})
                row = db.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
            db.execute("INSERT INTO job_cancellations VALUES (?, ?)", (request_id, job_id))
        return 200, {"ok": True, "job": public_job(row, current)}


def dismiss_alerts(payload):
    requested = payload.get("jobIds")
    if (set(payload) != {"kind", "jobIds"} or not isinstance(requested, list)
            or not 1 <= len(requested) <= RECENT_JOBS_LIMIT):
        raise RequestError(400, "invalid_job")
    job_ids = [canonical_uuid(value) for value in requested]
    if None in job_ids or len(set(job_ids)) != len(job_ids):
        raise RequestError(400, "invalid_job")
    placeholders = ",".join("?" for _ in job_ids)
    with write_transaction() as db:
        if QUEUE_PAUSE.exists():
            raise RequestError(503, "queue_maintenance")
        statuses = dict(db.execute(f"SELECT id, status FROM jobs WHERE id IN ({placeholders})", job_ids))
        if len(statuses) != len(job_ids):
            raise RequestError(404, "job_not_found")
        if any(status not in ALERT_STATUSES for status in statuses.values()):
            raise RequestError(409, "job_alert_not_dismissible")
        current = int(time.time())
        db.executemany("""
            INSERT INTO job_alert_dismissals (job_id, dismissed_at) VALUES (?, ?)
            ON CONFLICT(job_id) DO NOTHING
        """, ((job_id, current) for job_id in job_ids))
        dismissed = dict(db.execute(f"""
            SELECT job_id, dismissed_at FROM job_alert_dismissals WHERE job_id IN ({placeholders})
        """, job_ids))
    return 200, {"ok": True, "dismissed": [
        {"id": job_id, "alertDismissedAt": timestamp(dismissed[job_id])} for job_id in job_ids
    ]}


def enqueue(payload, *, actor=None):
    if payload.get("kind") == DISMISS_ALERTS:
        return dismiss_alerts(payload)
    kind, job_id, target = enqueue_request(payload)
    if QUEUE_PAUSE.exists():
        raise RequestError(503, "queue_maintenance")
    if kind == CANCEL_PENDING:
        return cancel_pending(job_id, target["jobId"], actor)
    current = int(time.time())
    with closing(connect()) as db:
        existing = existing_job(db, kind, job_id, target, current)
    if existing:
        return 200, {"ok": True, "job": public_job(existing, current)}
    available = inventory_view(kind) if kind in REQUIRES_INVENTORY else None
    with write_transaction() as db:
        if QUEUE_PAUSE.exists():
            raise RequestError(503, "queue_maintenance")
        current = int(time.time())
        recover(db, current)
        existing = existing_job(db, kind, job_id, target, current)
        if existing:
            return 200, {"ok": True, "job": public_job(existing, current)}
        expires = current + TTL[kind]
        if kind in REQUIRES_INVENTORY and available is None:
            raise RequestError(503, "inventory_unavailable")
        if kind in POWER:
            if target_state(available["targets"], target) != POWER[kind][0]:
                raise RequestError(409, "target_changed")
            pending = db.execute("SELECT payload FROM jobs WHERE kind IN ('gcp-start','gcp-stop') "
                                 "AND status IN ('queued','running')")
            if any(all(json.loads(row["payload"])[key] == target[key] for key in TARGET_FIELDS[:3])
                   for row in pending):
                raise RequestError(409, "target_busy")
        elif kind in DNS:
            if kind == DNS_APPLY:
                target, preview_expires = dns_apply_payload(db, target, current)
                expires = min(expires, preview_expires)
            account = available["domains"].get(target["domain"])
            if account is None or (kind == DNS_APPLY and target["domainAccount"] != account):
                raise RequestError(409, "domain_not_registered")
            target["domainAccount"] = account
        elif kind == LAUNCH_PREVIEW:
            running = matching_provision_job(db, kind, {"provider": target["provider"], "planId": target.get("planId")},
                                             ("queued", "running"))
            if running is not None:
                return 200, {"ok": True, "job": public_job(running, current)}
        elif kind == LAUNCH_CONFIRM:
            target, preview_expires = launch_payload(db, target, current)
            expires = min(expires, preview_expires)
        elif kind == RELEASE_PREVIEW:
            match = {"launchId": target["launchId"]}
            if "releaseMode" in target:
                target = oci_release_target(db, target)
                prior = oci_release_attempt(db, target["launchId"])
                if target.get("reconcile"):
                    if prior is None or prior["status"] in {"queued", "running"}:
                        raise RequestError(409, "release_not_reconcilable")
                    if json.loads(prior["payload"])["releaseMode"] != target["releaseMode"]:
                        raise RequestError(409, "release_mode_mismatch")
                elif prior is not None:
                    raise RequestError(409, "release_already_attempted")
                match.update(releaseMode=target["releaseMode"], reconcile=target.get("reconcile"))
            else:
                target = release_preview_target(db, target)
            pending = matching_provision_job(db, kind, match, ("queued", "running"))
            if pending is not None:
                return 200, {"ok": True, "job": public_job(pending, current)}
        elif kind == LAUNCH_STOP and "previewId" in target:
            if "releaseMode" in target:
                target, preview_expires = release_stop_target(db, oci_release_target(db, target), current)
            else:
                target, preview_expires = gcp_stop_target(db, target, current)
            expires = min(expires, preview_expires)
        elif kind == LAUNCH_STOP:
            target = stop_payload(db, target)
            pending = matching_provision_job(db, kind, {"launchId": target["launchId"]}, ("queued", "running", "succeeded"))
            if pending is not None:
                return 200, {"ok": True, "job": public_job(pending, current)}
        job_id = job_id or str(uuid4())
        db.execute("""
            INSERT INTO jobs (id, kind, payload, status, created, updated, expires, available, preview_id)
            VALUES (?, ?, ?, 'queued', ?, ?, ?, ?, ?)
        """, (job_id, kind, json.dumps(target), current, current, expires, current, target.get("previewId")))
        if actor is not None and kind in CANCELLABLE:
            db.execute("INSERT INTO phone_job_owners VALUES (?, ?)", (job_id, actor))
        record(db, job_id, current, "confirmed" if kind in POWER or kind in {DNS_APPLY, LAUNCH_CONFIRM, LAUNCH_STOP} else "queued")
        row = db.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
        return 202, {"ok": True, "job": public_job(row, current)}


def cloud_activation(executor):
    try:
        metadata = CLOUD_PATHS[executor][0].lstat()
    except OSError:
        return None
    if (stat.S_ISREG(metadata.st_mode) and metadata.st_uid == 0 and not metadata.st_mode & 0o022):
        return f"{metadata.st_dev}:{metadata.st_ino}:{metadata.st_mtime_ns}:{metadata.st_ctime_ns}"
    return None


def cloud_status(db, executor, current):
    row = db.execute("SELECT * FROM cloud_worker WHERE executor=?", (executor,)).fetchone()
    activation = cloud_activation(executor)
    seen = row["last_seen"] if row else None
    connection = CLOUD_PATHS[executor][1].is_socket()
    observed = None
    if activation is None:
        authorization = "disabled"
    elif row is None or row["activation"] != activation or row["authorized_at"] is None:
        authorization = "unknown"
    else:
        observed = row["authorized_at"]
        authorization = row["authorization"] if 0 <= current - observed <= CLOUD_AUTH_SECONDS else "stale"
    return {"enabled": activation is not None, "online": connection and seen is not None and
            0 <= current - seen <= WORKER_ONLINE_SECONDS, "lastSeen": timestamp(seen),
            "authorization": authorization, "authorizedAt": timestamp(observed)}


def configured_executor(kind, payload):
    provider = payload.get("provider")
    if kind in {RELEASE_PREVIEW, LAUNCH_STOP} and provider == "oci":
        return "oci"
    if kind in {LAUNCH_PREVIEW, LAUNCH_CONFIRM} and provider == "oci":
        return "oci" if OCI_WORKER_SOCKET.exists() else "windows"
    if kind in POWER or kind in PROVISION and provider == "gcp":
        return "google" if cloud_activation("google") else "windows"
    if kind == REFRESH_COLAB or kind in PROVISION and provider == "colab":
        return "colab" if cloud_activation("colab") else "windows"
    return "windows"


def heartbeat(db, current, executor, authorization=None, activation=None):
    if executor in CLOUD_JOBS:
        db.execute("""
            INSERT INTO cloud_worker VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(executor) DO UPDATE SET
                last_seen=excluded.last_seen,
                authorization=COALESCE(excluded.authorization, cloud_worker.authorization),
                authorized_at=COALESCE(excluded.authorized_at, cloud_worker.authorized_at),
                activation=CASE WHEN excluded.authorization IS NULL THEN cloud_worker.activation
                                ELSE excluded.activation END
            WHERE excluded.authorization IS NOT NULL OR excluded.last_seen >= cloud_worker.last_seen + 8
        """, (executor, current, authorization, current if authorization is not None else None, activation))
        return
    table = "oci_worker" if executor == "oci" else "worker"
    db.execute(f"INSERT INTO {table} VALUES (1, ?) ON CONFLICT(singleton) "
               f"DO UPDATE SET last_seen=excluded.last_seen WHERE excluded.last_seen >= {table}.last_seen + 8", (current,))


def next_job(db, current, executor="windows"):
    if executor in CLOUD_JOBS:
        gate = cloud_status(db, executor, current)
        if gate["authorization"] != "ready" or not gate["online"]:
            return None
        scope = CLOUD_JOBS[executor]
    else:
        scope = OCI_JOB if executor == "oci" else "1"
    if db.execute("SELECT 1 FROM jobs WHERE executor=? AND status='running' LIMIT 1", (executor,)).fetchone():
        return None
    # Claims pin their executor. Confirmations and releases inherit an executor
    # from their originating row even when enqueued by the project API.
    route = f"""
        COALESCE(executor,
            CASE WHEN kind='launch-confirm' THEN
                (SELECT origin.executor FROM jobs AS origin WHERE origin.id=jobs.preview_id)
            WHEN kind IN ('release-preview','launch-stop') THEN
                (SELECT origin.executor FROM jobs AS origin WHERE origin.id=json_extract(jobs.payload, '$.launchId'))
            END,
            CASE WHEN {OCI_JOB} THEN ?
                 WHEN {CLOUD_JOBS["google"]} THEN ?
                 WHEN {CLOUD_JOBS["colab"]} THEN ?
                 ELSE 'windows' END)
    """
    destinations = (configured_executor(LAUNCH_PREVIEW, {"provider": "oci"}),
                    configured_executor("gcp-start", {}), configured_executor(REFRESH_COLAB, {}))
    return db.execute(f"""
        SELECT * FROM jobs WHERE {scope} AND status='queued' AND available<=? AND expires>?
            AND ({route})=?
        ORDER BY (kind='refresh-inventory'), created, rowid LIMIT 1
    """, (current, current, *destinations, executor)).fetchone()


def poll(*, oci_worker=False, executor="windows"):
    # The bool keyword remains available to existing in-process callers.
    executor = "oci" if oci_worker else executor
    if QUEUE_PAUSE.exists():
        return {"ok": True, "job": None}
    with write_transaction() as db:
        current = int(time.time())
        heartbeat(db, current, executor)
        recover(db, current)
        candidate = next_job(db, current, executor)
    if candidate is None:
        return {"ok": True, "job": None}
    available = inventory_view(candidate["kind"]) if candidate["kind"] in REQUIRES_INVENTORY else None
    with write_transaction() as db:
        if QUEUE_PAUSE.exists():
            return {"ok": True, "job": None}
        current = int(time.time())
        row = next_job(db, current, executor)
        if row is None or row["id"] != candidate["id"]:
            return {"ok": True, "job": None}
        kind = row["kind"]
        payload = json.loads(row["payload"])
        release = None
        if kind == LAUNCH_STOP and payload.get("provider") in {"gcp", "oci"}:
            release = db.execute("""
                SELECT payload FROM release_previews WHERE preview_id=? AND launch_id=? AND expires>?
            """, (row["preview_id"], payload["launchId"], current)).fetchone()
            if release is None:
                set_state(db, row, current, "expired", expiry_result(row))
                return {"ok": True, "job": None}
        if kind in REQUIRES_INVENTORY and available is None:
            return {"ok": True, "job": None}
        if kind in POWER:
            allowed = POWER[kind] if row["attempts"] else POWER[kind][:1]
            if target_state(available["targets"], payload) not in allowed:
                set_state(db, row, current, "failed",
                          {"ok": False, "summary": "实例信息或状态已变化，请核对云控制台并重新确认"})
                return {"ok": True, "job": None}
        elif kind in DNS and available["domains"].get(payload["domain"]) != payload["domainAccount"]:
            set_state(db, row, current, "failed", {"ok": False, "summary": "域名登记已变化，请重新读取清单"})
            return {"ok": True, "job": None}
        lease = secrets.token_hex(32)
        lease_until = current + LEASE_SECONDS
        db.execute("UPDATE jobs SET status='running', updated=?, lease=?, lease_until=?, attempts=attempts+1, "
                   "executor=? WHERE id=?", (current, lease, lease_until, executor, row["id"]))
        record(db, row["id"], current, "leased")
        job = public_job(db.execute("SELECT * FROM jobs WHERE id=?", (row["id"],)).fetchone(), current)
        if kind in POWER or kind in {DNS_APPLY, LAUNCH_CONFIRM, LAUNCH_STOP}:
            job["confirmed"] = True
        if kind == DNS_APPLY:
            job["planId"] = payload["planId"]
        if kind in DNS:
            job["domainAccount"] = payload["domainAccount"]
        if kind in {LAUNCH_CONFIRM, LAUNCH_STOP, RELEASE_PREVIEW}:
            job["plan"] = payload["plan"]
        if kind in {RELEASE_PREVIEW, LAUNCH_STOP} and payload.get("provider") == "oci":
            receipt = oci_receipt(db, payload["launchId"])
            if receipt is not None:
                job["ociLaunchReceipt"] = receipt
            if payload.get("reconcile") is True:
                prior = oci_release_attempt(db, payload["launchId"])
                if prior is not None:
                    job["ociReleaseReceipt"] = oci_receipt(db, prior["id"]) or {}
        if release is not None:
            job["releasePreview"] = json.loads(release["payload"])
            db.execute("DELETE FROM release_previews WHERE preview_id=?", (row["preview_id"],))
        return {"ok": True, "job": job, "lease": lease, "leaseUntil": timestamp(lease_until)}


def legacy_windows_preview(db, job_id):
    row = db.execute("""
        SELECT * FROM jobs WHERE id=? AND executor IS NULL AND kind='launch-preview' AND status='running'
            AND attempts=1 AND report_token IS NULL AND json_extract(payload, '$.provider')='gcp'
    """, (job_id,)).fetchone()
    if row is not None and launch_catalog.supports("gcp", json.loads(row["payload"]).get("planId")):
        return row
    return None


def private_release_preview(value):
    if not isinstance(value, dict):
        raise RequestError(400, "invalid_release_preview")
    token = value.get("token")
    if not isinstance(token, str) or not 0 < len(token) <= 4096 or not token.isprintable():
        raise RequestError(400, "invalid_release_preview")
    try:
        expires = value["expiresAt"]
        if type(expires) is not int or not 0 < expires <= 253402300799:
            raise ValueError("Invalid release deadline")
        data = json.dumps(value, ensure_ascii=True, allow_nan=False)
    except (KeyError, TypeError, ValueError, OverflowError, RecursionError):
        raise RequestError(400, "invalid_release_preview") from None
    if len(data) > 12000:
        raise RequestError(400, "invalid_release_preview")
    return expires, data


def release_summary(summary, value):
    private = list(value.values())
    if value["token"] in summary:
        return "Google 已核对回收状态"
    while private:
        item = private.pop()
        if isinstance(item, dict):
            private.extend(item.values())
        elif isinstance(item, list):
            private.extend(item)
        elif isinstance(item, (int, str)) and len(str(item)) >= 8 and str(item) in summary:
            return "Google 已核对回收状态"
    return summary


def oci_receipt(db, job_id):
    row = db.execute("SELECT payload FROM oci_lifecycle_receipts WHERE job_id=?", (job_id,)).fetchone()
    return json.loads(row["payload"]) if row else None


def store_oci_receipt(db, job_id, value, *, launch):
    if launch:
        valid = (isinstance(value, dict) and set(value) == {*OCI_RECEIPT_FIELDS, "availabilityDomain"}
                 and isinstance(value["availabilityDomain"], str) and OCI_AD.fullmatch(value["availabilityDomain"])
                 and all(isinstance(value[key], str) and len(value[key]) <= 255 and re.fullmatch(
                     rf"ocid1\.{kind}\.oc1\.{OCI_OCID_SUFFIX[kind]}[a-z0-9]+", value[key])
                         for key, kind in OCI_RECEIPT_FIELDS.items()))
    else:
        valid = (isinstance(value, dict) and set(value) == {"terminated", "deleted"}
                 and all(type(flag) is bool for flag in value.values()) and (value["terminated"] or not value["deleted"]))
    if not valid:
        raise RequestError(400, "invalid_oci_receipt")
    db.execute("INSERT INTO oci_lifecycle_receipts VALUES (?, ?)", (job_id, json.dumps(value)))


def finish(request, *, executor="windows"):
    job_id = canonical_uuid(request["id"])
    lease, ok, summary, retryable = (request[k] for k in ("lease", "ok", "summary", "retryable"))
    plan = request.get("planId")
    candidates = request.get("plans")
    release = request.get("releasePreview")
    release_state = request.get("releaseState")
    if (not job_id or not isinstance(lease, str) or not TOKEN.fullmatch(lease)
            or type(ok) is not bool or type(retryable) is not bool or (ok and retryable)
            or not manage.bounded_text(summary, 250) or not summary.isprintable()):
        raise RequestError(400, "invalid_worker_result")
    with write_transaction() as db:
        current = int(time.time())
        row = db.execute("SELECT * FROM jobs WHERE executor=? AND id=?", (executor, job_id)).fetchone()
        legacy = row is None and executor == "windows"
        if legacy:
            row = legacy_windows_preview(db, job_id)
        if row and row["report_token"] == lease:
            return {"ok": True}
        if (not row or row["status"] != "running" or row["lease"] != lease
                or current >= row["lease_until"]):
            raise RequestError(409, "lease_closed")
        if legacy:
            db.execute("UPDATE jobs SET executor='windows' WHERE id=?", (job_id,))
        heartbeat(db, current, executor)
        wants_plan = row["kind"] == DNS_PREVIEW and ok
        if wants_plan != (plan is not None) or (wants_plan and not valid_plan(plan)):
            raise RequestError(400, "invalid_preview_result")
        wants_options = row["kind"] == LAUNCH_PREVIEW and ok
        if wants_options != (candidates is not None) or (wants_options and not valid_provision_plans(candidates)):
            raise RequestError(400, "invalid_launch_plans")
        if wants_options:
            target = json.loads(row["payload"])
            selected = target.get("planId")
            if ((selected is not None and [item["id"] for item in candidates] != [selected])
                    or any(not launch_catalog.supports(target["provider"], item["id"]) for item in candidates)):
                raise RequestError(400, "invalid_launch_plans")
        if wants_plan:
            db.execute("UPDATE jobs SET plan_id=?, plan_expires=? WHERE id=?",
                       (plan, row["updated"] + PREVIEW_VALIDITY, job_id))
            if plan in summary:
                summary = "DNS 预览已完成"
        elif row["kind"] == DNS_APPLY and json.loads(row["payload"])["planId"] in summary:
            summary = "DNS 操作已完成" if ok else "DNS 操作结果未确认，请核对实际状态"
        payload = json.loads(row["payload"])
        is_lifecycle = row["kind"] in {RELEASE_PREVIEW, LAUNCH_STOP} and payload.get("provider") in {"gcp", "oci"}
        is_oci = executor == "oci" and payload.get("provider") == "oci"
        oci_lifecycle = is_oci and is_lifecycle
        if "ociLaunchReceipt" in request:
            if not is_oci or row["kind"] != LAUNCH_CONFIRM or not ok:
                raise RequestError(400, "invalid_oci_receipt")
            store_oci_receipt(db, job_id, request["ociLaunchReceipt"], launch=True)
        if "ociReleaseReceipt" in request:
            if not oci_lifecycle or row["kind"] != LAUNCH_STOP:
                raise RequestError(400, "invalid_oci_receipt")
            store_oci_receipt(db, job_id, request["ociReleaseReceipt"], launch=False)
        if "releaseState" in request:
            if not is_lifecycle or not isinstance(release_state, str):
                raise RequestError(400, "invalid_release_state")
            if release_state not in RELEASE_STATES:
                release_state = "unknown"
        if "releasePreview" in request:
            if (row["kind"] != RELEASE_PREVIEW or not ok or (not oci_lifecycle and executor not in {"windows", "google"})
                    or (oci_lifecycle and (payload.get("reconcile") or not oci_receipt(db, payload["launchId"])))
                    or release_state not in {None, "ready"}):
                raise RequestError(400, "invalid_release_preview")
            release_expires, release_data = private_release_preview(release)
            if not oci_lifecycle:
                summary = release_summary(summary, release)
        result = {"ok": ok, "summary": summary}
        if release_state is not None:
            result["releaseState"] = release_state
        for key in ("instanceState", "bootVolumeState"):
            if key in request:
                state = request[key]
                if not oci_lifecycle or not isinstance(state, str):
                    raise RequestError(400, "invalid_release_state")
                result[key] = state if state in OCI_RESOURCE_STATES else "UNCONFIRMED"
        if "releaseTarget" in request:
            if not oci_lifecycle or not isinstance(request["releaseTarget"], dict):
                raise RequestError(400, "invalid_release_preview")
            receipt = oci_receipt(db, payload["launchId"])
            if receipt is None:
                raise RequestError(400, "invalid_oci_receipt")
            result["releaseTarget"] = {
                "instanceName": f"owner-vm-{UUID(payload['launchId']).hex}",
                "bootVolumeLabel": "原启动盘",
                "bootSizeGb": BOOT_GB,
                "availabilityDomain": receipt["availabilityDomain"].rsplit(":", 1)[-1],
            }
        if row["kind"] == RELEASE_PREVIEW and ok:
            result["releaseEligible"] = False
            launch_id = payload["launchId"]
            busy = oci_release_attempt(db, launch_id) if oci_lifecycle else gcp_release_busy(db, launch_id)
            if release is not None and current < release_expires and not busy:
                expires = min(release_expires, current + TTL[RELEASE_PREVIEW])
                db.execute("INSERT INTO release_previews VALUES (?, ?, ?, ?)",
                           (job_id, launch_id, expires, release_data))
                result.update(releaseEligible=True, releaseExpiresAt=timestamp(expires))
        if wants_options:
            db.execute("UPDATE jobs SET plan_expires=? WHERE id=?", (current + PREVIEW_VALIDITY, job_id))
            result["plans"] = candidates
        retry = retryable and row["attempts"] < ATTEMPTS[row["kind"]] and current + 30 < row["expires"]
        status = "queued" if retry else ("succeeded" if ok else "failed")
        set_state(db, row, current, status, result,
                  delay=30 if retry else 0, report_token=lease)
    return {"ok": True}


def valid_plan(value):
    return manage.bounded_text(value, 256) and value.isprintable()


def worker_request(request, *, oci_worker=False, executor="windows"):
    executor = "oci" if oci_worker else executor
    if request == {"action": "poll"}:
        return poll(executor=executor)
    if (executor in CLOUD_JOBS and isinstance(request, dict)
            and set(request) == {"action", "authorization", "activation"} and request["action"] == "heartbeat"
            and isinstance(request["authorization"], str) and request["authorization"] in CLOUD_AUTH_STATES):
        with write_transaction() as db:
            activation = cloud_activation(executor)
            if activation is None or request["activation"] != activation:
                raise RequestError(409, "activation_changed")
            heartbeat(db, int(time.time()), executor, request["authorization"], activation)
        return {"ok": True}
    if (executor == "windows" and isinstance(request, dict) and set(request) == {"action", "wait"}
            and request["action"] == "poll" and type(request["wait"]) is int and 1 <= request["wait"] <= 42):
        response = poll()
        deadline = time.monotonic() + request["wait"]
        while response["job"] is None and time.monotonic() < deadline:
            time.sleep(min(1.0, max(0, deadline - time.monotonic())))
            with closing(connect()) as db:
                ready = next_job(db, int(time.time())) is not None
            if ready:
                response = poll()
        return response
    fields = {"action", "id", "lease", "ok", "summary", "retryable"}
    if (isinstance(request, dict)
            and set(request) - {"planId", "plans", "releasePreview", "releaseState", "releaseTarget",
                                "instanceState", "bootVolumeState", "ociReleaseReceipt", "ociLaunchReceipt"} == fields
            and request["action"] == "finish"):
        return finish(request, executor=executor)
    raise RequestError(400, "invalid_worker_request")


def worker_response(stream, *, executor="windows"):
    try:
        return worker_request(manage.frame(stream, WORKER_FRAME_LIMIT), executor=executor)
    except RequestError as error:
        return {"ok": False, "error": error.code}
    except (ValueError, RecursionError):
        return {"ok": False, "error": "invalid_worker_request"}
    except sqlite3.Error:
        return {"ok": False, "error": "storage_unavailable"}


def serve_worker():
    print(json.dumps(worker_response(sys.stdin.buffer), ensure_ascii=True, allow_nan=False), flush=True)


def serve_socket(executor):
    import pwd

    if os.environ.get("LISTEN_PID") != str(os.getpid()) or os.environ.get("LISTEN_FDS") != "1":
        raise RuntimeError("An activated local socket is required")
    user = "cloudops-oci-provision" if executor == "oci" else f"cloudops-{executor}"
    path = OCI_WORKER_SOCKET if executor == "oci" else CLOUD_PATHS[executor][1]
    uid = pwd.getpwnam(user).pw_uid
    with socket.socket(fileno=3) as listener:
        if listener.getsockname() != str(path):
            raise RuntimeError("Unexpected worker socket")
        while True:
            connection, _ = listener.accept()
            with connection, connection.makefile("rb") as stream:
                connection.settimeout(6)
                try:
                    peer = connection.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
                    if struct.unpack("3i", peer)[1] != uid:
                        continue
                    result = worker_response(stream, executor=executor)
                    connection.sendall(json.dumps(result, ensure_ascii=True, allow_nan=False).encode("ascii") + b"\n")
                except OSError:
                    continue


if __name__ == "__main__":
    args = sys.argv[1:]
    if not args or len(args) == 1 and args[0] in CLOUD_JOBS:
        serve_socket(args[0] if args else "oci")
    else:
        raise SystemExit("Usage: jobs.py [google|colab]")
