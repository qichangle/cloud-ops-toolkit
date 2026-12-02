"""Collect enrolled Linux hosts on A1, independent of the Windows/cloud collector."""
from concurrent.futures import ThreadPoolExecutor
import datetime as dt
import json
import os
import subprocess
import tempfile
from pathlib import Path

import traffic
import traffic_usage
from host_sample import sample_host
from traffic_sample import sample as counters

STATE = Path("/var/lib/cloudops-live")
OUT = Path("/srv/cloudops-live/live.json")
RAK_ACCOUNT = "gateway"
RAK_KNOWN_HOSTS = "known_hosts-rak"
DEDI_HOST = traffic_usage.SS_HOST


def read_target(target, known_hosts=None):
    row = {"account": target["account"], "name": target["name"]}
    try:
        if target.get("peer") or row["account"] == RAK_ACCOUNT:
            if known_hosts is None:
                pin = RAK_KNOWN_HOSTS if row["account"] == RAK_ACCOUNT else "known_hosts"
                known_hosts = STATE / pin
            cmd = ["ssh", "-T", "-F", "/dev/null", "-o", "IdentitiesOnly=yes", "-o", "BatchMode=yes",
                   "-o", "StrictHostKeyChecking=yes", "-o", "ConnectTimeout=5", "-o", "UpdateHostKeys=no",
                   "-o", "GlobalKnownHostsFile=none", "-o", f"UserKnownHostsFile={known_hosts}",
                   "-i", str(STATE / "read_metrics"), "-p", str(target.get("port", 22)),
                   "cloudops-probe@" + target["peer"], "sample"]
            res = subprocess.run(cmd, capture_output=True, timeout=12, check=True)
            payload = json.loads(res.stdout)
            if not all(isinstance(payload[k], dict) for k in ("sample", "trafficSample")):
                raise ValueError("Invalid SSH probe response")
            json.dumps(payload, allow_nan=False)
            row.update(sample=payload["sample"], trafficSample=payload["trafficSample"])
            if (row["account"], row["name"]) == DEDI_HOST:
                row.update(offsite=payload.get("offsite"), ssCounter=payload.get("ssCounter"))
        else:
            row.update(sample=sample_host(), trafficSample=counters())
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError):
        row.update(sample=None, trafficSample=None)
    return row


def roll_ss(current, previous, now):
    start, end = traffic.month_window(now)
    at = int(now.timestamp())
    if not traffic.valid_counter(current, max(start, at - 150), min(at + 5, end - 1)):
        current = None
    result = traffic.host_traffic(previous or {}, {"counter": current}, start, end, at)
    if result["source"]:
        result["source"] = "ss-public-443"
    return result


def main():
    previous = json.loads(OUT.read_bytes()) if OUT.exists() else None
    targets = json.loads((STATE / "targets.json").read_text())
    with ThreadPoolExecutor(max_workers=4) as pool:
        hosts = list(pool.map(read_target, targets))
    now = dt.datetime.now(dt.timezone.utc)
    usage = traffic_usage.aggregate(previous, hosts, int(now.timestamp()))
    prior = {(h["account"], h["name"]): h for h in (previous or {}).get("hosts", [])}
    for host in hosts:
        key = host["account"], host["name"]
        raw = host.pop("ssCounter", None)
        if key == DEDI_HOST:
            host["ssTraffic"] = roll_ss(raw, prior.get(key, {}).get("ssTraffic"), now)
    offsite = next((h.pop("offsite") for h in hosts if h.get("offsite")), None)
    data = traffic.apply(previous, {"updated": now.isoformat(), "hosts": hosts})
    data["offsite"] = offsite or (previous or {}).get("offsite")
    data["trafficUsage"] = usage
    # Keep a real sample for each 15-minute interval, including failed samples.
    history = (previous or {}).get("history", [])
    end_bucket = int(now.timestamp()) // 900
    history = [r for r in history if traffic.timestamp(r["at"]) >= now - dt.timedelta(days=7)]
    if not history or int(traffic.timestamp(history[-1]["at"]).timestamp()) // 900 < end_bucket:
        history.append({"at": data["updated"], "hosts": [
            {"account":h["account"], "name":h["name"], **{k:(h.get("sample") or {}).get(k) for k in
             ("cpuPercent", "memoryPercent", "diskPercent", "rxMbps", "txMbps")}} for h in data["hosts"]]})
    data["history"] = history
    with tempfile.NamedTemporaryFile(dir=OUT.parent, delete=False) as tmp:
        path = Path(tmp.name)
        try:
            tmp.write(json.dumps(data, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8"))
            tmp.flush()
            os.fchmod(tmp.fileno(), 0o640)
            os.replace(path, OUT)
        finally:
            path.unlink(missing_ok=True)


if __name__ == "__main__":
    main()
