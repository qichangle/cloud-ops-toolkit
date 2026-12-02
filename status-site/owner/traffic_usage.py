"""Bucket comparable byte-counter deltas without inferring provider billing."""
import os

import traffic


# Intervals align to Beijing civil time; UTC+8 is fixed for the retained window.
BEIJING_OFFSET = 8 * 3600
WINDOWS = {"5m": (300, 72), "1h": (3600, 168), "1d": (86400, 30)}
MAX_INTERVAL = 180
LATEST_TOLERANCE = 5
ACCOUNTS = {"standby", "gateway"}
SS_HOST = ("standby", os.environ.get("CLOUDOPS_STANDBY_NAME", "example-standby"))


def delta(previous, current, now):
    lower = now - MAX_INTERVAL * 2
    if not (traffic.valid_counter(previous, lower, now + LATEST_TOLERANCE)
            and traffic.valid_counter(current, now - MAX_INTERVAL, now + LATEST_TOLERANCE)):
        return None
    if any(previous[key] != current[key] for key in ("id", "interface")):
        return None
    start, end = previous["at"], current["at"]
    seconds = end - start
    uptime = current["bootSeconds"] - previous["bootSeconds"]
    rx, tx = (current[key] - previous[key] for key in ("rxBytes", "txBytes"))
    if not 0 < seconds <= MAX_INTERVAL or uptime <= 0 or abs(seconds - uptime) > 2 or min(rx, tx) < 0:
        return None
    return start, end, rx, tx


def align(at, size):
    return ((at + BEIJING_OFFSET) // size) * size - BEIJING_OFFSET


def piece(amount, start, end, left, right):
    return (amount * (right - start) // (end - start)
            - amount * (left - start) // (end - start))


def window(previous, observation, through, now, size, capacity):
    last = align(max(now, observation[1] - 1) if observation is not None else now, size)
    cutoff = last - (capacity - 1) * size
    rows = {row["start"]: dict(row) for row in previous if cutoff <= row["start"] <= last}
    if observation is not None:
        start, end, rx, tx = observation
        # Ignore an already accepted observation if a service run was replayed.
        if through is None or start >= through:
            for bucket in range(align(start, size), align(end - 1, size) + size, size):
                if not cutoff <= bucket <= last:
                    continue
                left, right = max(bucket, start), min(bucket + size, end)
                row = rows.setdefault(bucket, {"start": bucket, "end": bucket + size, "rxBytes": 0,
                                               "txBytes": 0, "coveredSeconds": 0, "boundaryEstimated": False})
                row["rxBytes"] += piece(rx, start, end, left, right)
                row["txBytes"] += piece(tx, start, end, left, right)
                row["coveredSeconds"] += right - left
                row["boundaryEstimated"] |= left != start or right != end
    return [rows[key] for key in sorted(rows)]


def series(account, host, meter, previous, old, current, now):
    through = previous.get("observedThrough")
    observation = delta(old, current, now)
    if observation is not None and (through is None or observation[0] >= through):
        observed_through = observation[1]
    else:
        observed_through = through
    previous_windows = previous.get("windows", {})
    return {"account": account, "host": host, "meter": meter, "observedThrough": observed_through,
            "windows": {key: window(previous_windows.get(key, []), observation, through, now, size, length)
                        for key, (size, length) in WINDOWS.items()}}


def aggregate(previous, hosts, now):
    old_hosts = {(row["account"], row["name"]): row for row in (previous or {}).get("hosts", [])}
    stored = (previous or {}).get("trafficUsage") or {}
    old_series = {
        (row["account"], row["host"], row["meter"]): row for row in stored.get("series", [])
    } if stored.get("schemaVersion") == 1 else {}
    results = []
    for host in hosts:
        account, name = host["account"], host["name"]
        if account not in ACCOUNTS:
            continue
        old = old_hosts.get((account, name), {})
        current_nic = (host.get("trafficSample") or {}).get("counter")
        old_nic = ((old.get("traffic") or {}).get("host") or {}).get("counter")
        results.append(series(account, name, "nic", old_series.get((account, name, "nic"), {}), old_nic, current_nic, now))
        if (account, name) == SS_HOST:
            old_ss = (old.get("ssTraffic") or {}).get("counter")
            results.append(series(account, name, "ss-public-443", old_series.get((account, name, "ss-public-443"), {}),
                                  old_ss, host.get("ssCounter"), now))
    return {"schemaVersion": 1, "updatedAt": traffic.iso(now), "timeZone": "Asia/Shanghai", "series": results}
