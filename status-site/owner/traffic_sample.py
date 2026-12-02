"""Read the primary uplink's counters when run as `python3 -B -` over pinned SSH."""

import datetime as dt
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import time


def command_json(*argv):
    result = subprocess.run(argv, capture_output=True, check=True, timeout=3)
    return json.loads(result.stdout)


def uplink():
    devices = set()
    for family in ("-4", "-6"):
        candidates = []
        for route in command_json("ip", "-j", family, "route", "show", "default"):
            for hop in route.get("nexthops") or [route]:
                flags = set(route.get("flags", [])) | set(hop.get("flags", []))
                if hop.get("dev") and not flags.intersection(("dead", "linkdown")):
                    candidates.append((route.get("metric", 0), hop["dev"]))
        if candidates:
            best = min(metric for metric, _ in candidates)
            devices.update(name for metric, name in candidates if metric == best)
    if len(devices) == 1:
        return devices.pop()
    return None


def link_identity(name):
    link = Path("/sys/class/net") / name

    def read(field):
        return (link / field).read_text(encoding="ascii").strip()

    index = read("ifindex")
    # An Ethernet NIC with a backing device excludes loopback and software overlays.
    if read("type") != "1" or read("iflink") != index or not (link / "device").exists():
        return None
    return (name, index, str(link.stat().st_ino), str((link / "device").resolve()), read("address"))


def network_bytes(name):
    for line in Path("/proc/net/dev").read_text(encoding="ascii").splitlines():
        interface, sep, counters = line.rpartition(":")
        if sep and interface.strip() == name:
            fields = counters.split()
            return int(fields[0]), int(fields[8])
    return None


def vnstat_month(name, at):
    binary = shutil.which("vnstat")
    if binary is None:
        return "not_installed", None
    try:
        data = command_json(binary, "--json", "m", "2", "-i", name)
        if str(data["jsonversion"]) != "2":
            return "unsupported", None
        interface, = data["interfaces"]
        if interface["name"] != name or interface.get("monthrotate") != 1:
            return "unsupported", None
        generated = interface["created"]["timestamp"]
        updated = interface["updated"]["timestamp"]
        start = int(dt.datetime.fromtimestamp(at, dt.timezone.utc).replace(
            day=1, hour=0, minute=0, second=0, microsecond=0).timestamp())
        # Accept a bucket only when its actual epoch boundary matches the UTC month.
        month = next((row for row in interface["traffic"]["month"]
                      if row.get("timestamp") == start), None)
        if month is None or not 0 < generated < updated <= at or updated <= start:
            return "no_matching_bucket", None
        rx, tx = month["rx"], month["tx"]
        if not all(type(value) is int and value >= 0 for value in (rx, tx)):
            return "unsupported", None
        return "available", {"start": start, "created": generated, "at": updated,
                             "rxBytes": rx, "txBytes": tx}
    except (KeyError, ValueError, TypeError, OSError, subprocess.SubprocessError):
        return "unavailable", None


def sample():
    result = {"counter": None, "vnstatStatus": "unavailable", "vnstat": None}
    try:
        name = uplink()
        identity = link_identity(name) if name else None
        if identity is None:
            return result
        boot = Path("/proc/sys/kernel/random/boot_id").read_text(encoding="ascii").strip()
        namespace = os.readlink("/proc/self/ns/net")
        counters = network_bytes(name)
        at = int(time.time())
        boot_seconds = time.clock_gettime(time.CLOCK_BOOTTIME)
        if not boot or counters is None or identity != link_identity(name):
            return result
        fingerprint = hashlib.sha256("\0".join((boot, namespace, *identity)).encode()).hexdigest()
        rx, tx = counters
        result["counter"] = {"id": fingerprint, "interface": name, "at": at,
                             "bootSeconds": boot_seconds, "rxBytes": rx, "txBytes": tx}
        result["vnstatStatus"], result["vnstat"] = vnstat_month(name, at)
    except (OSError, ValueError, TypeError, IndexError, subprocess.SubprocessError):
        pass
    return result


if __name__ == "__main__":
    print(json.dumps(sample(), allow_nan=False))
