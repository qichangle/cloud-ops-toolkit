"""Validate and atomically publish resource samples behind the owner panel login."""
from datetime import datetime, timezone
import fcntl
import grp
import json
import math
import os
from pathlib import Path
import re
import sys
import tempfile

OWNER_DIR = Path("/srv/cloudops-owner")
HOSTS = ("local", "compute")
LAPTOP = "laptop-example"
HOUR = 3600
AI_SOURCE = "codex_app_server"
AI_MAX_AGE = 24 * HOUR
AI_FRESH_AGE = 6 * 60


def number(value, maximum=1e9):
    return value if type(value) in (int, float) and math.isfinite(value) and 0 <= value <= maximum else None


def stamp(value):
    try:
        parsed = datetime.fromisoformat(value)
        return parsed.timestamp() if parsed.tzinfo else 0
    except (TypeError, ValueError, OverflowError):
        return 0


def text(value, size=80):
    return value[:size] if isinstance(value, str) and value.isprintable() else None


def items(value, limit):
    return (row for row in value[:limit] if isinstance(row, dict)) if isinstance(value, list) else ()


def fields(row, keys, maximum=1e9):
    return {key: number(row.get(key), maximum) for key in keys}


def clean_sample(raw):
    if not isinstance(raw, dict):
        return None
    gpus = raw.get("gpus")
    sample = {
        **fields(raw, ("cpuPercent", "memoryPercent", "diskPercent"), 100),
        **fields(raw, ("cpuCount", "memoryUsedGiB", "memoryTotalGiB", "diskUsedGiB", "diskTotalGiB", "load")),
        "osName": text(raw.get("osName")),
        "gpus": [{**fields(gpu, ("index", "usedMiB", "totalMiB", "temperature", "watts", "clockMHz")),
                  "percent": number(gpu.get("percent"), 100), "name": text(gpu.get("name"))}
                 for gpu in items(gpus, 16)] if isinstance(gpus, list) else None,
        "cores": [{"index": index, "percent": number(core.get("percent"), 100)}
                  for core in items(raw.get("cores"), 256) if (index := number(core.get("index"), 255)) is not None],
        "disks": [{"name": text(disk.get("name")), **fields(disk, ("readMBps", "writeMBps"))}
                  for disk in items(raw.get("disks"), 32)],
    }
    return sample


def recent_row(at, sample):
    if not sample:
        return {"at": at, "available": False}
    return {"at": at, "available": True, **fields(sample, ("cpuPercent", "memoryPercent"), 100),
            "gpus": [fields(gpu, ("index", "percent", "usedMiB", "totalMiB")) for gpu in sample["gpus"] or []]}


def colab_summary(payload, now):
    row = payload.get("colab", {}).get("account-1", {})
    status = row.get("status")
    if status not in ("ok", "authorization-required", "unavailable") or not now - HOUR <= stamp(row.get("at")) <= now + 90:
        return {}
    devices = row.get("devices")
    summary = {"at": row["at"], "status": status, **fields(row, ("balance", "rate", "active")),
               "devices": [text(device, 32) for device in devices[:32] if text(device, 32)] if isinstance(devices, list) else []}
    if status == "ok":
        for kind in ("eligibleGpus", "eligibleTpus"):
            codes = row.get(kind)
            if isinstance(codes, list):
                summary[kind] = list(dict.fromkeys(code for code in codes[:32]
                                                  if isinstance(code, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,24}", code)))
    return summary


def merge_colab(prior, incoming):
    latest = incoming if stamp(incoming.get("at")) > stamp(prior.get("at")) else prior
    return {"account-1": latest} if latest else {}


def ai_timestamp(value):
    if not isinstance(value, str) or len(value) > 35:
        return None
    at = stamp(value)
    if at <= 0:
        return None
    try:
        return datetime.fromtimestamp(at, timezone.utc).isoformat(timespec="seconds")
    except (OSError, OverflowError, ValueError):
        return None


def ai_summary(raw, now):
    empty = {"status": "unavailable", "observedAt": None, "source": None, "subscription": None}
    if not isinstance(raw, dict):
        return empty
    status = raw.get("status")
    if status == "disabled":
        return {**empty, "status": "disabled"}
    if status not in ("available", "stale") or raw.get("source") != AI_SOURCE:
        return empty
    observed = ai_timestamp(raw.get("observedAt"))
    at = stamp(observed)
    subscription = raw.get("subscription")
    if not now - AI_MAX_AGE <= at <= now + 90 or not isinstance(subscription, dict):
        return empty
    windows = []
    for row in items(subscription.get("windows"), 2):
        duration, used = row.get("durationMinutes"), row.get("usedPercent")
        window = {
            "durationMinutes": duration if type(duration) is int and 0 < duration < 2**53 else None,
            "usedPercent": used if type(used) in (int, float) and 0 <= used < 2**53 else None,
            "resetsAt": ai_timestamp(row.get("resetsAt")),
        }
        if any(value is not None for value in window.values()):
            windows.append(window)
    if not windows:
        return empty
    return {"status": "stale" if at < now - AI_FRESH_AGE else status,
            "observedAt": observed, "source": AI_SOURCE, "subscription": {"windows": windows}}


def merge(old, raw, now, laptop=False):
    result = {**old, "hosts": dict(old.get("hosts", {})), "history": dict(old.get("history", {}))}
    if laptop:
        result.setdefault("updated", raw["updated"])
        result.setdefault("colab", {})
    else:
        result["updated"] = raw["updated"]
        result["colab"] = merge_colab(colab_summary(old, now), colab_summary(raw, now))
        if "aiUsage" in raw or "aiUsage" in old:
            result["aiUsage"] = ai_summary(raw.get("aiUsage", old.get("aiUsage")), now)
    for name in (LAPTOP,) if laptop else HOSTS:
        row = raw.get("hosts", {}).get(name, {})
        at = stamp(row.get("at"))
        if not now - 5 * 60 <= at <= now + 90:
            raise ValueError("Invalid host timestamp")
        sample = clean_sample(row.get("sample"))
        prior = old.get("hosts", {}).get(name, {})
        if laptop and at <= stamp(prior.get("at")):
            return old
        result["hosts"][name] = {"at": row["at"], "available": sample is not None,
                                 "sampleAt": row["at"] if sample else prior.get("sampleAt"),
                                 "sample": sample if sample else prior.get("sample")}
        history = [*old.get("history", {}).get(name, []), recent_row(row["at"], sample)]
        times = {}
        for point in history:
            point_at = stamp(point.get("at"))
            if now - 24 * HOUR <= point_at <= now + 90:
                # Keep 30-second resolution for the past hour, then one sample per five minutes.
                slot = point_at if point_at >= now - HOUR else math.floor(point_at / 300) * 300
                times[slot] = point
        result["history"][name] = [times[t] for t in sorted(times)]
    return result


def publish(payload, laptop=False):
    now = datetime.now(timezone.utc).timestamp()
    updated = stamp(payload.get("updated"))
    if not now - 300 <= updated <= now + 90:
        raise ValueError("Invalid snapshot timestamp")
    if laptop:
        hosts = payload.get("hosts")
        if (set(payload) != {"updated", "hosts"} or not isinstance(hosts, dict) or set(hosts) != {LAPTOP}
                or not isinstance(hosts[LAPTOP], dict) or set(hosts[LAPTOP]) != {"at", "sample"}
                or stamp(hosts[LAPTOP]["at"]) != updated
                or (hosts[LAPTOP]["sample"] is not None and
                    (not isinstance(hosts[LAPTOP]["sample"], dict) or hosts[LAPTOP]["sample"].get("osName") != "Windows"))):
            raise ValueError("Invalid laptop snapshot")
    colab_only = payload.get("mode") == "colab-only"
    if colab_only:
        incoming = colab_summary(payload, now)
        if set(payload) != {"mode", "updated", "colab"} or incoming.get("status") != "ok" or stamp(incoming["at"]) != updated:
            raise ValueError("Invalid Colab-only snapshot")
    target = OWNER_DIR / "resources.json"
    fd = os.open(OWNER_DIR, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        old = json.loads(target.read_bytes()) if target.exists() else {}
        previous = stamp(old.get("updated")) if any(name in old.get("hosts", {}) for name in HOSTS) else 0
        if not colab_only and not laptop and updated <= previous:
            return
        if colab_only:
            result = {**(old or {"updated": payload["updated"], "hosts": {}, "history": {}}),
                      "colab": merge_colab(colab_summary(old, now), incoming)}
            if result == old:
                return
        else:
            result = merge(old, payload, now, laptop=laptop)
            if result == old:
                return
        with tempfile.NamedTemporaryFile(dir=OWNER_DIR, prefix=".resources.", delete=False) as stream:
            staged = Path(stream.name)
            try:
                stream.write(json.dumps(result, separators=(",", ":"), allow_nan=False).encode("utf-8"))
                stream.flush()
                os.fchown(stream.fileno(), 0, grp.getgrnam("caddy").gr_gid)
                os.fchmod(stream.fileno(), 0o640)
                os.replace(staged, target)
            finally:
                staged.unlink(missing_ok=True)
    finally:
        os.close(fd)


if __name__ == "__main__":
    if sys.argv[1:] not in ([], ["--laptop"]):
        sys.exit("Unknown publisher mode")
    laptop = sys.argv[1:] == ["--laptop"]
    limit = 8_192 if laptop else 65_536
    data = sys.stdin.buffer.read(limit + 1)
    if len(data) > limit:
        raise ValueError("Resource snapshot is too large")
    publish(json.loads(data), laptop=laptop)
    if laptop:
        print("laptop-metrics=accepted")
    else:
        print("colab-source=phoenix" if Path("/etc/cloudops-colab/enable-jobs").is_file() else "colab-source=windows")
