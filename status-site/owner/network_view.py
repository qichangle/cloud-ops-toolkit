"""Project only non-secret measurements for the private network overview."""
import json
import os
from pathlib import Path


def read_json(path):
    try:
        with path.open("rb") as src:
            data = src.read(32769)
        value = json.loads(data) if len(data) <= 32768 else None
        return value if isinstance(value, dict) else None
    except (OSError, ValueError):
        return None


def external_check():
    item = read_json(Path("/var/lib/cloudops-probe/observed-site.json"))
    if not item or item.get("target", {}).get("scope") != "public_dns":
        return None
    return {"scope":"public", "checkedAt":item.get("checked_at"), "state":item.get("state"),
            "sampleOk":item.get("sample_ok"), "httpStatus":item.get("http_status"),
            "tlsVerified":item.get("tls_verified"), "certificateExpires":item.get("certificate_expires_at"),
            "consecutiveFailures":item.get("consecutive_failures"),
            "lastFailureAt":item.get("last_failure_at"), "lastRecoveryAt":item.get("last_recovery_at")}


def emergency_usage(data):
    if not data:
        return None
    usage = {k: data.get(k) for k in ("checkedAt","upload","download","total","expire")}
    counts = [usage[k] for k in ("upload","download","total")]
    valid = all(type(n) is int and n >= 0 for n in counts) and usage["total"] > 0
    usage["remainingBytes"] = max(0, usage["total"] - usage["upload"] - usage["download"]) if valid else None
    usage["unit"] = "bytes"
    return usage


def windows_network():
    from emergency_usage import refresh_emergency_usage

    directory = Path(os.environ["LOCALAPPDATA"]) / "cloudops-status"
    marker = directory / "emergency-standby-target.json"
    status_file = "emergency-status.json"
    if marker.exists():
        target = read_json(marker) or {}
        files = {("emergency-status.json", 17974): None,
                 ("emergency-standby-status.json", 17974): "on-demand",
                 ("emergency-standby-warm-status.json", 17975): "on-demand"}
        key = (target.get("statusFile"), target.get("proxyPort"))
        valid = isinstance(key[0], str) and type(key[1]) is int and key in files
        status_file = key[0] if valid and target.get("probePolicy") == files[key] else None
    status = (read_json(directory / status_file) or {}) if status_file else {}
    names = {"direct", "oci-a1", "subscription-1", "subscription-2"}
    paths = [{"name": p["name"], "healthy": p.get("healthy")}
             for p in (status.get("paths") or []) if isinstance(p, dict)
             and p.get("name") in names and (type(p.get("healthy")) is bool or p.get("healthy") is None)]
    failover = {"enabled": status.get("enabled") if type(status.get("enabled")) is bool else None,
                "current": status.get("current") if status.get("current") in names else None,
                "checkedAt":status.get("checkedAt"), "scope":"tcp", "paths":paths}
    if status.get("probePolicy") == "on-demand":
        failover["probePolicy"] = "on-demand"
    return {"emergencyUsage":emergency_usage(refresh_emergency_usage()), "failover":failover}
