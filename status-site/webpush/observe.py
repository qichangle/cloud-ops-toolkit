"""Project fresh owner snapshots into fixed alert signals for DediOne."""

from contextlib import closing
from datetime import date, datetime, timedelta, timezone
import json
import math
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import time

from .common import ALERT_LEASE_TTL, ALERT_TTL, SLOT
from .control import _exchange, _slot


DAY = 86400
SKEW = 90
SNAPSHOT_AGE = 35 * 60
LIVE_AGE = 3 * 60
RESOURCES_AGE = 3 * 60
SNAPSHOT_LIMIT = 4 * 1024 * 1024
SNAPSHOT = Path("/srv/cloudops-owner/snapshot.json")
LIVE = Path("/srv/cloudops-live/live.json")
RESOURCES = Path("/srv/cloudops-owner/resources.json")
SESSIONS = "file:/var/lib/cloudops-device/sessions.db?mode=ro"


def record(value):
    return value if isinstance(value, dict) else {}


def records(value):
    return [row for row in value if isinstance(row, dict)] if isinstance(value, list) else []


def read_snapshot(path):
    try:
        with path.open("rb") as stream:
            raw = stream.read(SNAPSHOT_LIMIT + 1)
        return record(json.loads(raw.decode("utf-8"))) if len(raw) <= SNAPSHOT_LIMIT else {}
    except (OSError, ValueError, RecursionError):
        return {}


def timestamp(raw, *, day_allowed=False):
    if not isinstance(raw, str) or len(raw) > 40:
        return None
    try:
        if day_allowed and len(raw) == 10:
            day = date.fromisoformat(raw)
            stamp = datetime(day.year, day.month, day.day, tzinfo=timezone.utc)
        else:
            stamp = datetime.fromisoformat(raw[:-1] + "+00:00" if raw.endswith("Z") else raw)
            if stamp.utcoffset() is None:
                return None
        value = int(stamp.timestamp())
        return value if 0 < value <= 253402300799 else None
    except (ValueError, OverflowError, OSError):
        return None


def decimal(value):
    return (type(value) is int and 0 <= value <= 10**18
            or type(value) is float and math.isfinite(value) and 0 <= value <= 10**18)


def fresh_end(at, now, age):
    if at is None or not now - age < at <= now + SKEW:
        return None
    return min(now, at) + age


def collector(signals, subject, at, now, age):
    if at is None or at > now + SKEW:
        return
    valid_until = fresh_end(at, now, age)
    if valid_until:
        signals[subject] = ["normal", 0, min(valid_until, now + ALERT_TTL)]
    else:
        signals[subject] = ["critical", 0, now + ALERT_TTL]


def remaining(signals, subject, available, total, scope, valid_until):
    if not decimal(available) or not decimal(total) or not 0 < total or not 0 <= available <= total:
        return
    share = available / total
    if share <= 0.05:
        signals[subject] = ["critical", scope, valid_until]
    elif share <= 0.20:
        signals[subject] = ["near", scope, valid_until]
    elif share >= 0.25:
        signals[subject] = ["normal", scope, valid_until]


def deadline(signals, subject, expiry, now, valid_until):
    if expiry is None:
        return
    left = expiry - now
    level = "critical" if left <= DAY else "near" if left <= 7 * DAY else "normal"
    signals[subject] = [level, expiry, valid_until]


def oci_allowances(signals, allowance, updated, now, valid_until):
    balance = record(allowance.get("balance"))
    observed = timestamp(balance.get("asOf"))
    fresh = fresh_end(observed, now, SNAPSHOT_AGE)
    if fresh and not balance.get("historical") and balance.get("source") == "OCI OneSubscription · 促销额度":
        credit_valid_until = min(valid_until, fresh)
        expiry = timestamp(balance.get("expires"))
        deadline(signals, "oci-credit-expiry", expiry, now, credit_valid_until)
        if expiry and expiry > now:
            remaining(signals, "oci-credit", balance.get("amount"), balance.get("total"), expiry,
                      min(credit_valid_until, expiry))

    current = datetime.fromtimestamp(now, timezone.utc)
    if datetime.fromtimestamp(updated, timezone.utc).date().replace(day=1) != current.date().replace(day=1):
        return
    month = int(current.replace(day=1, hour=0, minute=0, second=0, microsecond=0).timestamp())
    next_month = int((datetime.fromtimestamp(month, timezone.utc) + timedelta(days=32)).replace(day=1).timestamp())
    next_day = int((current.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1)).timestamp())
    plan = record(allowance.get("plan")).get("plan")
    paid = plan == "PAYG"
    basis = "paid_tenancy" if paid else "conservative_reference"
    for metric in records(allowance.get("metrics")):
        if metric.get("state") != "verified" or metric.get("source") != "OCI Usage API":
            continue
        unit, limit, scope = metric.get("unit"), metric.get("limit"), month
        if unit == "GB" and limit == 10000:
            subject = "oci-outbound"
        elif (plan in ("PAYG", "FREE_TIER") and metric.get("limit_basis") == basis
              and unit == "OCPU·h" and limit == (3000 if paid else 1500)):
            subject = "oci-a1-cpu"
            scope += int(paid)
        elif (plan in ("PAYG", "FREE_TIER") and metric.get("limit_basis") == basis
              and unit == "GB·h" and limit == (18000 if paid else 9000)):
            subject = "oci-a1-memory"
            scope += int(paid)
        else:
            continue
        end = timestamp(metric.get("latest_bucket_end"))
        if end is None or not max(now - 3 * DAY, month + 1) <= end <= next_day:
            continue
        used = metric.get("observed")
        if decimal(used):
            remaining(signals, subject, max(0, limit - used), limit, scope, min(valid_until, next_month))


def gcp_credit(signals, balance, now, valid_until):
    if balance.get("historical") or balance.get("source") != "billing.credits.list":
        return
    fresh = fresh_end(timestamp(balance.get("asOf")), now, SNAPSHOT_AGE)
    if not fresh:
        return
    expiry = timestamp(balance.get("expires"), day_allowed=True)
    valid_until = min(valid_until, fresh)
    deadline(signals, "gcp-credit-expiry", expiry, now, valid_until)
    amount = balance.get("amount")
    if not expiry or expiry <= now or balance.get("currency") != "USD" or not decimal(amount):
        return
    if amount <= 5:
        signals["gcp-credit"] = ["critical", expiry, min(valid_until, expiry)]
    elif amount <= 30:
        signals["gcp-credit"] = ["near", expiry, min(valid_until, expiry)]
    elif amount >= 40:
        signals["gcp-credit"] = ["normal", expiry, min(valid_until, expiry)]


def vendor_traffic(signals, subject, provider, now, valid_until):
    traffic = record(provider.get("traffic"))
    if traffic.get("status") != "verified" or traffic.get("direction") not in ("outbound", "inbound", "bidirectional"):
        return
    start, end = (timestamp(traffic.get(key), day_allowed=True) for key in ("periodStart", "periodEnd"))
    observed = timestamp(traffic.get("asOf"))
    fresh = fresh_end(observed, now, SNAPSHOT_AGE)
    if start is None or end is None or not start <= now < end or not fresh or not start <= observed < end:
        return
    remaining(signals, subject, traffic.get("remainingBytes"), traffic.get("limitBytes"), start,
              min(valid_until, fresh, end))


def extract(snapshot, live, resources, now):
    signals = {}
    updated = timestamp(snapshot.get("updated")) if isinstance(snapshot.get("accounts"), list) else None
    collector(signals, "inventory-collector", updated, now, SNAPSHOT_AGE)
    collector(signals, "live-collector", timestamp(live.get("updated")) if records(live.get("hosts")) else None,
              now, LIVE_AGE)
    local = record(record(resources.get("hosts")).get("local"))
    collector(signals, "resources-collector", timestamp(local.get("at")), now, RESOURCES_AGE)
    laptop = record(record(resources.get("hosts")).get("laptop-example"))
    collector(signals, "laptop-resources-collector", timestamp(laptop.get("at")), now, RESOURCES_AGE)
    asset_fresh = fresh_end(updated, now, SNAPSHOT_AGE)
    if asset_fresh is None:
        return signals
    valid_until = min(asset_fresh, now + ALERT_TTL)
    for account in records(snapshot.get("accounts")):
        ident = account.get("id")
        allowance = record(record(account.get("cloud")).get("allowance"))
        if ident == "oci-main" and account.get("type") == "oci":
            oci_allowances(signals, allowance, updated, now, valid_until)
        elif ident == "gcp-main" and account.get("type") == "gcp":
            gcp_credit(signals, record(allowance.get("balance")), now, valid_until)
        elif ident in ("gateway", "standby"):
            provider = record(account.get("providerData"))
            checked = fresh_end(timestamp(provider.get("checkedAt")), now, SNAPSHOT_AGE)
            if provider.get("status") != "matched" or provider.get("historical") or not checked:
                continue
            if ident == "gateway":
                targets = [h.get("providerIp") for h in records(snapshot.get("hosts")) if h.get("account") == ident]
                if len(targets) != 1 or not targets[0] or targets[0] != provider.get("matchedIp"):
                    continue
                due = timestamp(record(provider.get("instance")).get("nextDueDate"), day_allowed=True)
                deadline(signals, "rak-due", due, now, min(valid_until, checked))
            vendor_traffic(signals, "rak-traffic" if ident == "gateway" else "dedione-traffic",
                           provider, now, min(valid_until, checked))
    for domain in records(snapshot.get("domains")):
        if domain.get("account") == "dns-main" and domain.get("name") == os.environ.get("CLOUDOPS_ALERT_DOMAIN", "panel.example.invalid"):
            expiry = timestamp(record(domain.get("providerData")).get("expiresAt"), day_allowed=True)
            deadline(signals, "domain-expiry", expiry, now, valid_until)
    return signals


def phone_leases(db, slots, now):
    wanted = set(slots)
    leases = {}
    for signature, expires in db.execute("SELECT g.hash, g.expires FROM grants g JOIN phones p ON p.session=g.hash "
                                         "WHERE g.kind='phone' AND g.expires>?", (now,)):
        slot = _slot(signature)
        if slot in wanted:
            leases[slot] = min(expires, now + ALERT_LEASE_TTL)
    return leases


def main():
    try:
        reply = _exchange({"action": "alert-slots"})
        slots = reply.get("slots")
        if (reply.get("ok") is not True or not isinstance(slots, list) or len(slots) > 8
                or not all(isinstance(slot, str) and SLOT.fullmatch(slot) for slot in slots)):
            raise ValueError("invalid_alert_slots")
        now = int(time.time())
        with closing(sqlite3.connect(SESSIONS, uri=True, timeout=3)) as db:
            leases = phone_leases(db, slots, now)
        signals = extract(read_snapshot(SNAPSHOT), read_snapshot(LIVE), read_snapshot(RESOURCES), now)
        if _exchange({"action": "observe", "at": now, "leases": leases, "signals": signals}) != {"ok": True}:
            raise ValueError("invalid_observation_reply")
    except (OSError, ValueError, RecursionError, sqlite3.Error, subprocess.SubprocessError):
        sys.exit("Owner alert observation sync unavailable")


if __name__ == "__main__":
    main()
