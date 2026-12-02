"""Create and verify encrypted, read-only panel history bundles."""
import argparse
from contextlib import closing
from datetime import datetime, timezone
from decimal import Decimal
import gzip
import hashlib
import io
import ipaddress
import json
import os
from pathlib import Path
import re
import socket
import sqlite3
import subprocess
import tarfile
import tempfile
from uuid import UUID

from snapshot_schema import SNAPSHOTS, fields, project


MAX_CIPHER = 16 * 1024 * 1024
MAX_PLAIN = 64 * 1024 * 1024
DB_NAME = "panel-history.sqlite"
FORMAT_V1 = "cloudops-panel-history-v1"
FORMAT = "cloudops-panel-history-v2"
SOURCE = os.environ.get("CLOUDOPS_BACKUP_SOURCE", "cloud-ops-origin")
SOURCES = {
    "assets.json": "owner/snapshot.json",
    "resources.json": "owner/resources.json",
    "live.json": "live/live.json",
    "health.json": "public/health.json",
}
JOB_KINDS = {
    "refresh-inventory", "refresh-colab", "launch-preview", "launch-confirm",
    "launch-stop", "release-preview", "dns-preview", "dns-apply", "gcp-start", "gcp-stop",
}
JOB_STATES = {"queued", "running", "succeeded", "failed", "expired", "cancelled"}
RESULT = {"ok": None, "plans": [fields("id label cost status")]}
RELEASE_STATES = {"ready", "unknown", "unavailable", "permission", "guard_required", "unsafe",
                  "verify_required", "deleted", "disk_remaining", "confirmation_required",
                  "rejected", "not_observed", "no_evidence"}
TRAFFIC_UNITS = {"standby": "GB", "gateway": "G"}
AMOUNT = re.compile(r"[0-9]{1,9}(?:\.[0-9]{1,6})?")
PROJECT = re.compile(r"[a-z0-9][a-z0-9-]{0,61}")
MUTATIONS = {"launch-confirm", "launch-stop", "dns-apply", "gcp-start", "gcp-stop"}
SQL = """
CREATE TABLE historical_jobs (
    id TEXT PRIMARY KEY, kind TEXT NOT NULL, observed_status TEXT NOT NULL,
    created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL, expires_at INTEGER NOT NULL,
    attempts INTEGER NOT NULL, reference_json TEXT NOT NULL, result_json TEXT,
    reconciliation_required INTEGER NOT NULL CHECK (reconciliation_required IN (0, 1))
);
CREATE TABLE historical_job_events (
    seq INTEGER PRIMARY KEY, job_id TEXT NOT NULL, at INTEGER NOT NULL, event TEXT NOT NULL
);
CREATE TABLE historical_maintenance (host TEXT PRIMARY KEY, enabled INTEGER NOT NULL, version INTEGER NOT NULL);
CREATE TABLE historical_maintenance_events (id INTEGER PRIMARY KEY, at TEXT, action TEXT, host TEXT);
"""
TABLES = (
    "historical_jobs", "historical_job_events", "historical_maintenance",
    "historical_maintenance_events",
)
SQL_V2 = """
CREATE TABLE historical_traffic_records (
    account TEXT NOT NULL, version INTEGER NOT NULL, used TEXT NOT NULL, total TEXT NOT NULL,
    unit TEXT NOT NULL, observed_at TEXT NOT NULL, source_kind TEXT NOT NULL,
    PRIMARY KEY (account, version)
);
CREATE TABLE historical_project_ownership (
    job_id TEXT PRIMARY KEY REFERENCES historical_jobs(id), project TEXT NOT NULL, bound_at INTEGER NOT NULL,
    verified_at INTEGER, has_use_receipt INTEGER NOT NULL CHECK (has_use_receipt IN (0, 1)), reclaimed_at INTEGER
);
CREATE TABLE historical_coverage (source TEXT PRIMARY KEY, state TEXT NOT NULL);
"""
TABLES_V2 = ("historical_traffic_records", "historical_project_ownership", "historical_coverage")
MEMBERS = {*SOURCES, DB_NAME, "manifest.json", "manifest.sig"}


def json_bytes(value):
    return (json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False) + "\n").encode("utf-8")


def digest(value):
    return hashlib.sha256(value).hexdigest()


def read_limited(path, limit):
    with path.open("rb") as stream:
        value = stream.read(limit + 1)
    if len(value) > limit:
        raise ValueError(f"Size limit exceeded for {path.name}")
    return value


def source_db(path, expected):
    db = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=4)
    try:
        db.execute("PRAGMA query_only=ON")
        db.execute("PRAGMA trusted_schema=OFF")
        if db.execute("PRAGMA journal_mode").fetchone()[0] != expected:
            raise ValueError(f"Unexpected journal mode for {path.name}")
        db.execute("BEGIN")
        return db
    except sqlite3.Error as error:
        db.close()
        raise RuntimeError(f"SQLite source failed at {path.name}: {error.sqlite_errorname}") from error
    except Exception:
        db.close()
        raise


def checked_uuid(value):
    if isinstance(value, str) and re.fullmatch(r"[0-9a-f-]{36}", value):
        if str(UUID(value)) == value:
            return value
    raise ValueError("Malformed job identifier")


def reference(kind, value):
    result = {}
    for key in ("provider", "account", "name", "zone", "expectedId",
                "domainAccount", "domain", "host", "type", "ttl"):
        if key in value:
            result[key] = project(value[key], None)
    if kind in ("launch-confirm", "launch-stop", "dns-apply"):
        if "previewId" in value:
            result["previewId"] = checked_uuid(value["previewId"])
    if kind in ("launch-stop", "release-preview") and "launchId" in value:
        result["launchId"] = checked_uuid(value["launchId"])
    if kind.startswith("launch-"):
        plan_id = value.get("planId")
        if isinstance(plan_id, str) and re.fullmatch(r"[a-z0-9][a-z0-9-]{0,63}", plan_id):
            result["catalogId"] = plan_id
    if kind in ("dns-apply", "dns-preview") and isinstance(value.get("value"), str):
        if value.get("type") in ("A", "AAAA"):
            result["address"] = str(ipaddress.ip_address(value["value"]))
        elif value.get("type") == "CNAME":
            result["canonicalName"] = project(value["value"], None)
    return result


def observed_timestamp(value):
    instant = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if instant.tzinfo is None:
        raise ValueError("Observation requires a timezone")
    return instant.astimezone(timezone.utc).isoformat()


def job_result(kind, data):
    result = project(data, RESULT)
    if kind in ("release-preview", "launch-stop"):
        if isinstance(data.get("releaseState"), str) and data["releaseState"] in RELEASE_STATES:
            result["releaseState"] = data["releaseState"]
        if kind == "release-preview" and type(data.get("releaseEligible")) is bool:
            result["releaseEligibleAtRecord"] = data["releaseEligible"]
        if isinstance(data.get("releaseExpiresAt"), str):
            result["releaseExpiresAt"] = observed_timestamp(data["releaseExpiresAt"])
    return result


def table_exists(db, name):
    return db.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name=?", (name,)).fetchone() is not None


def copy_project_ownership(dst, src):
    if not table_exists(src, "project_api_v1_jobs"):
        return "table_absent"
    rows = src.execute("""
        SELECT job_id, project, bound_at, verified_at,
               CASE WHEN ssh_alias IS NULL OR ssh_alias = '' THEN 0 ELSE 1 END, reclaimed_at
        FROM project_api_v1_jobs
    """)
    count = 0
    for job_id, project_name, bound, verified, has_receipt, reclaimed in rows:
        if (not isinstance(project_name, str) or not PROJECT.fullmatch(project_name)
                or type(bound) is not int or any(value is not None and type(value) is not int
                                                for value in (verified, reclaimed))):
            raise ValueError("Invalid project ownership metadata")
        dst.execute("INSERT INTO historical_project_ownership VALUES (?,?,?,?,?,?)",
                    (checked_uuid(job_id), project_name, bound, verified, has_receipt, reclaimed))
        count += 1
    return "recorded" if count else "empty"


def copy_traffic_records(dst, path):
    if not path.exists():
        return "database_absent"
    # The application creates the file before its first schema commit.
    with closing(source_db(path, "delete")) as src:
        if not table_exists(src, "traffic_records"):
            return "table_absent"
        count = 0
        for account, version, used, total, observed in src.execute("""
            SELECT account, version, used, total, observed FROM traffic_records
        """):
            if (account not in TRAFFIC_UNITS or type(version) is not int or version < 0
                    or not all(isinstance(value, str) and AMOUNT.fullmatch(value) for value in (used, total))
                    or Decimal(used) > Decimal(total)):
                raise ValueError("Invalid traffic record")
            dst.execute("INSERT INTO historical_traffic_records VALUES (?,?,?,?,?,?,?)", (
                account, version, used, total, TRAFFIC_UNITS[account], observed_timestamp(observed),
                "baseline" if version == 0 else "owner_registration",
            ))
            count += 1
    return "recorded" if count else "empty"


def copy_history(dst, root, *, format_version=FORMAT):
    with closing(source_db(root / "jobs.db", "delete")) as src:
        for identifier, kind, status, created, updated, expires, attempts, payload, result in src.execute("""
            SELECT id, kind, status, created, updated, expires, attempts, payload, result FROM jobs
        """):
            known = kind in JOB_KINDS and status in JOB_STATES
            dst.execute("INSERT INTO historical_jobs VALUES (?,?,?,?,?,?,?,?,?,?)", (
                checked_uuid(identifier), kind if kind in JOB_KINDS else "unclassified",
                status if status in JOB_STATES else "unclassified", created, updated, expires, attempts,
                json_bytes(reference(kind, json.loads(payload)) if known else {}).decode("utf-8"),
                json_bytes(job_result(kind, json.loads(result))).decode("utf-8") if known and result is not None else None,
                int(not known or (kind in MUTATIONS and status != "succeeded"
                                  and not (status == "cancelled" and attempts == 0))),
            ))
        dst.executemany("INSERT INTO historical_job_events VALUES (?,?,?,?)", (
            (seq, checked_uuid(job_id), at, project(event, None))
            for seq, job_id, at, event in src.execute("SELECT seq, id, at, event FROM job_events")
        ))
        if format_version == FORMAT:
            ownership_state = copy_project_ownership(dst, src)
    with closing(source_db(root / "manage.db", "delete")) as src:
        dst.executemany("INSERT INTO historical_maintenance VALUES (?,?,?)", (
            (project(host, None), enabled, version)
            for host, enabled, version in src.execute("SELECT host, maintenance, version FROM maintenance")
        ))
        dst.executemany("INSERT INTO historical_maintenance_events VALUES (?,?,?,?)", (
            (identifier, project(at, None), project(action, None), project(host, None))
            for identifier, at, action, host in src.execute("SELECT id, at, action, host FROM events")
        ))
    if format_version == FORMAT:
        traffic_state = copy_traffic_records(dst, root / "traffic-records.db")
        dst.executemany("INSERT INTO historical_coverage VALUES (?,?)",
                        (("traffic_records", traffic_state), ("project_ownership", ownership_state)))


def inspect_db(data, format_version=FORMAT):
    tables = TABLES + TABLES_V2 if format_version == FORMAT else TABLES
    with closing(sqlite3.connect(":memory:")) as db:
        db.deserialize(data)
        db.execute("PRAGMA query_only=ON")
        db.execute("PRAGMA trusted_schema=OFF")
        objects = dict(db.execute("SELECT name, type FROM sqlite_schema WHERE name NOT LIKE 'sqlite_%'"))
        if objects != dict.fromkeys(tables, "table"):
            raise ValueError("Unexpected database schema")
        if db.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
            raise ValueError("SQLite integrity check failed")
        columns = {row[1] for row in db.execute("PRAGMA table_info(historical_jobs)")}
        if columns != set("id kind observed_status created_at updated_at expires_at attempts reference_json result_json "
                          "reconciliation_required".split()):
            raise ValueError("Unexpected archive job columns")
        report = {
            "tables": {name: db.execute(f"SELECT count(*) FROM {name}").fetchone()[0] for name in tables},
            "job_status": dict(db.execute("SELECT observed_status, count(*) FROM historical_jobs GROUP BY 1")),
            "needs_reconciliation": db.execute("SELECT count(*) FROM historical_jobs WHERE reconciliation_required").fetchone()[0],
            "replayable_jobs": 0,
        }
        if format_version == FORMAT:
            coverage = dict(db.execute("SELECT source, state FROM historical_coverage"))
            expected = {"traffic_records": "historical_traffic_records", "project_ownership": "historical_project_ownership"}
            if (set(coverage) != set(expected)
                    or any(state not in {"database_absent", "table_absent", "empty", "recorded"}
                           or (state == "recorded") != bool(report["tables"][expected[source]])
                           for source, state in coverage.items())
                    or coverage["project_ownership"] == "database_absent"):
                raise ValueError("Unexpected historical coverage")
            if db.execute("PRAGMA foreign_key_check").fetchone():
                raise ValueError("Orphaned historical project ownership")
            report["coverage"] = coverage
        return report


def summarize_assets(members):
    assets, resources, live, health = (json.loads(members[name]) for name in SOURCES)
    for name, schema in SNAPSHOTS.items():
        data = json.loads(members[name])
        if data != project(data, schema) or not isinstance(data.get("updated"), str):
            raise ValueError(f"Invalid projection in {name}")
    return {
        "asset_hosts": len(assets["hosts"]),
        "accounts": len(assets["accounts"]),
        "domain_entries": len(assets["domains"]),
        "asset_points": len(assets["history"]),
        "finance_points": sum(len(row.get("finance", [])) for row in assets["history"]),
        "resource_points": {key: len(rows) for key, rows in resources["history"].items()},
        "live_points": len(live["history"]),
        "traffic_series": len(live["trafficUsage"]["series"]),
        "status_monitors": len(health["services"]),
        "status_populated_buckets": sum(sum(value is not None for value in row["history"]) for row in health["services"]),
        "observed_at": {name: json.loads(members[name])["updated"] for name in SOURCES},
    }


def openssl(binary, args, data=None, password_stdin=False):
    process = subprocess.run(
        [binary, *args], input=data,
        stdin=subprocess.DEVNULL if data is None and not password_stdin else None,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=30,
    )
    if process.returncode:
        raise ValueError(f"OpenSSL {args[0]} failed with exit code {process.returncode}")
    return process.stdout


def pack(members):
    stream = io.BytesIO()
    with tarfile.open(fileobj=stream, mode="w:gz", format=tarfile.USTAR_FORMAT) as archive:
        for name, content in sorted(members.items()):
            member = tarfile.TarInfo(name)
            member.size = len(content)
            member.mode = 0o600
            archive.addfile(member, io.BytesIO(content))
    return stream.getvalue()


def unpack(value):
    with gzip.GzipFile(fileobj=io.BytesIO(value)) as compressed:
        plain = compressed.read(MAX_PLAIN + 1)
    if len(plain) > MAX_PLAIN:
        raise ValueError("Uncompressed archive exceeds limit")
    result = {}
    with tarfile.open(fileobj=io.BytesIO(plain), mode="r:") as archive:
        for member in archive:
            if member.name not in MEMBERS or member.name in result or not member.isreg():
                raise ValueError("Unexpected, duplicate or non-regular archive member")
            result[member.name] = archive.extractfile(member).read()
    if set(result) != MEMBERS:
        raise ValueError("Incomplete archive")
    return result


def signature_args(operation, key, work):
    args = ["pkeyutl", operation, "-inkey", str(key), "-rawin", "-in", str(work / "manifest.json")]
    if operation == "-verify":
        args += ["-pubin", "-sigfile", str(work / "manifest.sig")]
    return args


def create(args):
    now = datetime.now(timezone.utc)
    members = {
        name: json_bytes(project(json.loads(read_limited(args.input / source, 4 * 1024 * 1024)), SNAPSHOTS[name]))
        for name, source in SOURCES.items()
    }
    with tempfile.TemporaryDirectory(prefix="panel-capture-") as folder:
        work = Path(folder)
        path = work / DB_NAME
        with closing(sqlite3.connect(path)) as db, db:
            db.executescript(SQL + SQL_V2)
            copy_history(db, args.input)
        members[DB_NAME] = read_limited(path, MAX_PLAIN)
        manifest = {
            "format": FORMAT, "captured_at": now.isoformat(), "source": SOURCE,
            "inventory": summarize_assets(members), "database": inspect_db(members[DB_NAME]),
            "files": {name: digest(data) for name, data in members.items()},
        }
        members["manifest.json"] = json_bytes(manifest)
        (work / "manifest.json").write_bytes(members["manifest.json"])
        members["manifest.sig"] = openssl(args.openssl, signature_args("-sign", args.signing_key, work))
    if sum(map(len, members.values())) > MAX_PLAIN - 10240:
        raise ValueError("Archive exceeds restore size limit")
    cipher = openssl(args.openssl, [
        "cms", "-encrypt", "-aes-256-gcm", "-binary", "-outform", "DER", "-recip", str(args.cert),
        "-keyopt", "rsa_padding_mode:oaep", "-keyopt", "rsa_oaep_md:sha256",
    ], pack(members))
    if not 0 < len(cipher) <= MAX_CIPHER:
        raise ValueError("Ciphertext exceeds transport size limit")
    with tempfile.NamedTemporaryFile(dir=args.output.parent, prefix=".encrypted-", delete=False) as stream:
        pending = Path(stream.name)
        try:
            stream.write(cipher)
            stream.flush()
            os.fchmod(stream.fileno(), 0o640)
            os.fsync(stream.fileno())
            # The production capture service runs on Linux.
            os.replace(pending, args.output)
        finally:
            pending.unlink(missing_ok=True)
    print(json.dumps({"captured_at": manifest["captured_at"], "sha256": digest(cipher), "bytes": len(cipher)}))


def check_scope():
    if os.geteuid() == 0 or Path("/var/lib/cloudops-device").exists() or Path("/home/ubuntu").exists():
        raise RuntimeError("Capture requires the dedicated source filesystem view")
    for path in ("/input/jobs.db", "/input/manage.db", "/input/public", "/input/owner", "/input/live",
                 "/keys/recipient.pem", "/keys/signing.pem"):
        if not os.statvfs(path).f_flag & os.ST_RDONLY:
            raise RuntimeError(f"Capture input mount is writable: {path}")
    traffic = Path("/input/traffic-records.db")
    if traffic.exists() and not os.statvfs(traffic).f_flag & os.ST_RDONLY:
        raise RuntimeError("Traffic history input mount is writable")
    for name in ("/usr/local", "/input/owner/webpush"):
        if Path(name).exists() and os.stat(name).st_mode & 0o777:
            raise RuntimeError(f"Unmasked input directory: {name}")
    if not os.access("/output", os.W_OK) or Path("/keys/transport").exists():
        raise RuntimeError("Unexpected capture output or transport credential")
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM):
            pass
    except OSError:
        print("Capture scope verified: read-only inputs, isolated staging, IP sockets denied")
        return
    raise RuntimeError("Capture unexpectedly has IP socket access")


def restore(args):
    cipher = read_limited(args.archive, MAX_CIPHER)
    sha = digest(cipher)
    if args.sha256 and sha != args.sha256:
        raise ValueError("Ciphertext digest differs from the receipt")
    # Send the already-read ciphertext to OpenSSL through a private temporary file. Its
    # stdin is reserved for the key passphrase. Buffer plaintext until GCM verification succeeds.
    with tempfile.TemporaryDirectory(prefix="panel-verify-") as folder:
        work = Path(folder)
        encrypted = work / "archive.cms"
        encrypted.write_bytes(cipher)
        members = unpack(openssl(args.openssl, [
            "cms", "-decrypt", "-binary", "-inform", "DER", "-in", str(encrypted),
            "-recip", str(args.cert), "-inkey", str(args.recovery_key), "-passin", "stdin",
        ], password_stdin=True))
        for name in ("manifest.json", "manifest.sig"):
            (work / name).write_bytes(members[name])
        openssl(args.openssl, signature_args("-verify", args.verify_key, work))
    manifest = json.loads(members["manifest.json"])
    if manifest["format"] not in (FORMAT, FORMAT_V1) or manifest["source"] != SOURCE:
        raise ValueError("Unexpected backup source or format")
    if manifest["files"] != {name: digest(members[name]) for name in {*SOURCES, DB_NAME}}:
        raise ValueError("Archive member digest mismatch")
    if (manifest["database"] != inspect_db(members[DB_NAME], manifest["format"])
            or manifest["inventory"] != summarize_assets(members)):
        raise ValueError("Restored records differ from signed manifest")
    if args.out:
        args.out.mkdir(mode=0o700)
        for name, data in members.items():
            fd = os.open(args.out / name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "wb") as stream:
                stream.write(data)
    print(json.dumps({"sha256": sha, "bytes": len(cipher), "verified": True, "offline": True,
                      **{key: value for key, value in manifest.items() if key != "files"}}, sort_keys=True))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--openssl", default="openssl")
    commands = parser.add_subparsers(dest="command", required=True)
    capture = commands.add_parser("capture")
    commands.add_parser("check-scope")
    for name in ("input", "output", "cert", "signing-key"):
        capture.add_argument("--" + name, type=Path, required=True)
    recovery = commands.add_parser("recover")
    for name in ("archive", "cert", "recovery-key", "verify-key"):
        recovery.add_argument("--" + name, type=Path, required=True)
    recovery.add_argument("--out", type=Path, help="New directory for verified offline files")
    recovery.add_argument("--sha256")
    args = parser.parse_args()
    try:
        if args.command == "check-scope":
            check_scope()
        else:
            (create if args.command == "capture" else restore)(args)
    except RuntimeError as error:
        parser.exit(1, f"Backup precondition failed: {error}\n")
    except sqlite3.Error as error:
        parser.exit(1, f"Backup SQLite operation failed ({error.sqlite_errorname})\n")
    except (OSError, ValueError, KeyError, tarfile.TarError, subprocess.SubprocessError) as error:
        # Avoid logging untrusted source values or OpenSSL diagnostics.
        parser.exit(1, f"Backup operation failed ({type(error).__name__})\n")


if __name__ == "__main__":
    main()
