"""Schema and atomic publisher for the private CC Switch usage projection."""

from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import re
import sys
import tempfile


ROOT = Path("/var/lib/cloudops-cc-switch")
MAX_BYTES = 8192
RANGE = timedelta(days=7)
PRODUCTS = {
    ("codex", "codex_session"): ("codex", "gpt"),
    ("claude", "session_log"): ("claude_code", "claude"),
    ("gemini", "gemini_session"): ("gemini_cli", "gemini"),
    ("agy", "agy_session"): ("antigravity", "gemini"),
}
NOTES = ["account_pool_unmapped", "sources_may_overlap", "pricing_as_recorded"]
TIMESTAMP = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z")
USD = re.compile(r"(?:0|[1-9][0-9]{0,15})(?:\.[0-9]{1,12})?")
PRODUCT_KEYS = set("id provider product pricedUsd successfulRequests unpricedCount firstEventAt lastEventAt".split())
HEADER = {
    "schemaVersion": 1,
    "source": "cc_switch",
    "pricingSource": "cc_switch_recorded_api_equivalent",
    "pricingAsOf": None,
    "coverage": "local_cc_switch_ledger",
    "notes": NOTES,
}


def stamp(value):
    if not isinstance(value, str) or not TIMESTAMP.fullmatch(value):
        raise ValueError
    return datetime.fromisoformat(value[:-1] + "+00:00")


def validate(data):
    if (type(data) is not dict
            or data.keys() != HEADER.keys() | set("collectedAt rangeStartAt rangeEndAt lastEventAt products".split())
            or type(data["schemaVersion"]) is not int
            or any(data[key] != value for key, value in HEADER.items())):
        raise ValueError
    checked, start, end = (stamp(data[key]) for key in ("collectedAt", "rangeStartAt", "rangeEndAt"))
    latest = stamp(data["lastEventAt"]) if data["lastEventAt"] is not None else None
    if end != checked or end - start != RANGE or (latest is not None and latest >= end):
        raise ValueError

    expected = dict(PRODUCTS.values())
    products = data["products"]
    if type(products) is not list or len(products) != len(expected):
        raise ValueError
    recent = []
    for row in products:
        if type(row) is not dict or row.keys() != PRODUCT_KEYS:
            raise ValueError
        if row["id"] != row["product"] or expected.pop(row["id"]) != row["provider"]:
            raise ValueError
        count, unpriced = row["successfulRequests"], row["unpricedCount"]
        if type(count) is not int or type(unpriced) is not int or not 0 <= unpriced <= count < 2**53:
            raise ValueError
        amount = row["pricedUsd"]
        if unpriced == count:
            if amount is not None:
                raise ValueError
        elif not isinstance(amount, str) or not USD.fullmatch(amount):
            raise ValueError
        first, last = row["firstEventAt"], row["lastEventAt"]
        if count:
            if latest is None or not start <= stamp(first) <= stamp(last) <= latest:
                raise ValueError
            recent.append(stamp(last))
        elif first is not None or last is not None:
            raise ValueError
    if (recent and max(recent) != latest) or (not recent and latest is not None and latest >= start):
        raise ValueError
    return checked


def unique_keys(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError
    return result


def publish(raw, root=ROOT, *, now=None, owner=0, group=None):
    import fcntl
    import grp

    if len(raw) > MAX_BYTES:
        raise ValueError
    data = json.loads(raw, object_pairs_hook=unique_keys)
    checked = validate(data)
    if abs((checked - (now or datetime.now(timezone.utc))).total_seconds()) > 600:
        raise ValueError
    if group is None:
        group = grp.getgrnam("cloudops-device").gr_gid
    target = root / "current.json"

    with (root / ".publish.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if target.exists() and checked <= stamp(json.loads(target.read_bytes())["collectedAt"]):
            raise ValueError
        with tempfile.NamedTemporaryFile(dir=root, delete=False) as output:
            pending = Path(output.name)
            try:
                os.fchown(output.fileno(), owner, group)
                os.fchmod(output.fileno(), 0o640)
                output.write(json.dumps(data, ensure_ascii=True, separators=(",", ":")).encode("ascii") + b"\n")
                output.flush()
                os.fsync(output.fileno())
                os.replace(pending, target)
            finally:
                if pending.exists():
                    pending.unlink()


if __name__ == "__main__":
    os.umask(0o077)
    try:
        publish(sys.stdin.buffer.read(MAX_BYTES + 1))
    except (ValueError, TypeError, KeyError, AttributeError, OSError, RecursionError):
        sys.exit("CC Switch usage projection rejected.")
    print("ok")
