"""Versioned owner readings copied from two vendor billing consoles."""

from contextlib import closing
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
import re
import sqlite3

from manage import RequestError


DB = Path("/var/lib/cloudops-device/traffic-records.db")
ORIGINAL = {
    "standby": ("4.45", "1000", "GB", "2026-12-01T12:03:32Z", "用户提供"),
    "gateway": ("42.26", "1024", "G", "2026-12-01T11:27:43Z", "用户核对厂商后台"),
}
AMOUNT = re.compile(r"[0-9]{1,9}(?:\.[0-9]{1,6})?")
SOURCE = "业主登记"


def _record(account, version, used, total, as_of, source):
    return {"account": account, "used": used, "total": total, "unit": ORIGINAL[account][2],
            "asOf": as_of, "source": source, "version": version}


def _latest(db=None):
    records = {account: _record(account, 0, used, total, at, source)
               for account, (used, total, _, at, source) in ORIGINAL.items()}
    if db is not None:
        for account in records:
            latest = db.execute("SELECT version, used, total, observed, source FROM traffic_records "
                                "WHERE account=? ORDER BY version DESC LIMIT 1", (account,)).fetchone()
            if latest is not None:
                records[account] = _record(account, *latest)
    return list(records.values())


def read_records():
    if not DB.exists():
        return _latest()
    with closing(sqlite3.connect(DB.as_uri() + "?mode=ro", uri=True, timeout=3)) as db:
        db.execute("BEGIN")
        # Opening the SQLite file can precede the first writer's schema commit.
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='traffic_records'").fetchone():
            return _latest(db)
        return _latest()


def view(can_manage):
    return {"records": read_records(), "canManage": can_manage}


def _amount(value):
    if not isinstance(value, str) or len(value) > 16 or not AMOUNT.fullmatch(value):
        raise RequestError(400, "invalid_traffic_amount")
    return Decimal(value)


def update(payload):
    if set(payload) != {"account", "used", "total", "version"}:
        raise RequestError(400, "invalid_traffic_record")
    account, version = payload["account"], payload["version"]
    if (not isinstance(account, str) or account not in ORIGINAL
            or type(version) is not int or not 0 <= version < 2**53):
        raise RequestError(400, "invalid_traffic_record")
    used, total = _amount(payload["used"]), _amount(payload["total"])
    if used > total:
        raise RequestError(400, "invalid_traffic_amount")
    with closing(sqlite3.connect(DB, timeout=3)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("CREATE TABLE IF NOT EXISTS traffic_records ("
                   "account TEXT NOT NULL, version INTEGER NOT NULL, used TEXT NOT NULL, "
                   "total TEXT NOT NULL, observed TEXT NOT NULL, source TEXT NOT NULL, "
                   "PRIMARY KEY (account, version))")
        db.executemany("INSERT OR IGNORE INTO traffic_records VALUES (?, 0, ?, ?, ?, ?)",
                       ((name, u, t, at, source) for name, (u, t, _, at, source) in ORIGINAL.items()))
        records = _latest(db)
        current = next(row for row in records if row["account"] == account)
        same = used == Decimal(current["used"]) and total == Decimal(current["total"])
        if version > current["version"] or (version != current["version"] and not same):
            return 409, {"error": "version_conflict", "records": records, "canManage": True}
        if not same:
            observed = datetime.now(timezone.utc).isoformat(timespec="microseconds")
            db.execute("INSERT INTO traffic_records VALUES (?, ?, ?, ?, ?, ?)",
                       (account, version + 1, format(used.normalize(), "f"), format(total.normalize(), "f"),
                        observed, SOURCE))
            records = _latest(db)
        return {"records": records, "canManage": True}


def _observed(report, unit):
    if not isinstance(report, dict) or report.get("unit") != unit:
        return datetime.min.replace(tzinfo=timezone.utc)
    try:
        for key in ("used", "total"):
            if type(report.get(key)) not in (int, float):
                raise ValueError
        if not 0 <= report["used"] <= report["total"] <= 999999999.999999:
            raise ValueError
        observed = datetime.fromisoformat(report["asOf"].replace("Z", "+00:00"))
        if observed.tzinfo is not None:
            return observed.astimezone(timezone.utc)
    except (AttributeError, KeyError, ValueError, OverflowError):
        pass
    return datetime.min.replace(tzinfo=timezone.utc)


def merge_reports(snapshot, previous):
    try:
        records = read_records()
    except sqlite3.Error:
        records = _latest()
    prior = {row["id"]: row.get("reportedTraffic") for row in (previous or {}).get("accounts", [])}
    by_account = {row["account"]: row for row in records}
    for row in snapshot.get("accounts", []):
        account = row.get("id")
        if account not in by_account:
            continue
        report = by_account[account]
        projected = {key: report[key] for key in ("unit", "asOf", "source")}
        for key in ("used", "total"):
            value = Decimal(report[key])
            projected[key] = int(value) if value == value.to_integral_value() else float(value)
        # Existing snapshot fields remain numeric, with their own observation time.
        row["reportedTraffic"] = max((row.get("reportedTraffic"), prior.get(account), projected),
                                     key=lambda item: _observed(item, projected["unit"]))
