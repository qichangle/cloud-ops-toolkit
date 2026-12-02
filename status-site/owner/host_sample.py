"""Collect a read-only Linux host sample when run as `python3 -` over SSH."""

import csv
import json
import math
import os
import shlex
import shutil
import subprocess
import sys
import time
from pathlib import Path


TUNNEL_KINDS = {
    "amt", "bareudp", "erspan", "geneve", "gre", "gretap", "gtp", "ip6erspan",
    "ip6gre", "ip6gretap", "ip6tnl", "ipip", "l2tpeth", "ovpn", "ovpn-dco",
    "sit", "tap", "tun",
    "vti", "vti6", "vxlan", "wireguard", "xfrm",
}


def read_text(path):
    try:
        return Path(path).read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        return ""


def cpu_times():
    try:
        with Path("/proc/stat").open(encoding="ascii") as stats:
            fields = stats.readline().split()
        if len(fields) >= 9 and fields[0] == "cpu":
            # Guest ticks are already included in user and nice.
            return tuple(map(int, fields[1:9]))
    except (OSError, ValueError):
        pass
    return None


def cpu_percent(before, after):
    if before is None or after is None:
        return None
    ticks = [end - start for start, end in zip(before, after)]
    total = sum(ticks)
    if total <= 0 or min(ticks) < 0:
        return None
    idle, iowait, steal = ticks[3], ticks[4], ticks[7]
    return round(100 * (total - idle - iowait - steal) / total, 1)


def ip_json(*args):
    try:
        result = subprocess.run(
            ["ip", "-j", *args], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            check=True, timeout=2,
        )
        rows = json.loads(result.stdout)
    except (OSError, ValueError, subprocess.SubprocessError):
        return []
    return rows if isinstance(rows, list) else []


def default_interface():
    eligible = set()
    for link in ip_json("-d", "link", "show"):
        flags = link.get("flags", [])
        kind = link.get("linkinfo", {}).get("info_kind")
        if (
            "UP" in flags
            and "LOOPBACK" not in flags
            and link.get("operstate") in ("UP", "UNKNOWN")
            and kind not in TUNNEL_KINDS
        ):
            eligible.add(link["ifname"])

    if not eligible:
        return None

    for family in ("-4", "-6"):
        routes = ip_json(family, "route", "show", "default")
        for route in sorted(routes, key=lambda row: row.get("metric", 0)):
            for hop in route.get("nexthops") or [route]:
                if hop.get("dev") in eligible and not {"linkdown", "dead"}.intersection(
                    route.get("flags", []) + hop.get("flags", [])
                ):
                    return hop["dev"]
    return None


def network_bytes(interface):
    if interface is not None:
        for line in read_text("/proc/net/dev").splitlines():
            name, separator, counters = line.rpartition(":")
            if separator and name.strip() == interface:
                fields = counters.split()
                try:
                    return int(fields[0]), int(fields[8])
                except (IndexError, ValueError):
                    break
    return None


def network_mbps(before, after, elapsed):
    if before is None or after is None or elapsed <= 0:
        return None, None
    rx, tx = (end - start for start, end in zip(before, after))
    return (
        round(rx * 8 / elapsed / 1_000_000, 3) if rx >= 0 else None,
        round(tx * 8 / elapsed / 1_000_000, 3) if tx >= 0 else None,
    )


def sample_activity():
    interface = default_interface()
    cpu_before = cpu_times()
    net_before = network_bytes(interface)
    started = time.monotonic()
    time.sleep(0.4)
    net_after = network_bytes(interface)
    elapsed = time.monotonic() - started
    cpu_after = cpu_times()
    rx, tx = network_mbps(net_before, net_after, elapsed)
    return {"cpuPercent": cpu_percent(cpu_before, cpu_after), "rxMbps": rx, "txMbps": tx}


def memory_sample():
    memory = {}
    for line in read_text("/proc/meminfo").splitlines():
        key, _, value = line.partition(":")
        if key in ("MemTotal", "MemAvailable"):
            try:
                memory[key] = int(value.split()[0])
            except (IndexError, ValueError):
                continue

    total = memory.get("MemTotal", 0)
    available = memory.get("MemAvailable")
    sample = {
        "memoryPercent": None,
        "memoryUsedGiB": None,
        "memoryTotalGiB": round(total / 1024**2, 2) if total > 0 else None,
    }
    if total > 0 and available is not None and 0 <= available <= total:
        sample["memoryPercent"] = round(100 * (1 - available / total))
        sample["memoryUsedGiB"] = round((total - available) / 1024**2, 2)
    return sample


def disk_sample():
    try:
        disk = shutil.disk_usage("/")
        if disk.total > 0:
            return {
                "diskPercent": round(100 * disk.used / disk.total),
                "diskUsedGiB": round(disk.used / 1024**3, 2),
                "diskTotalGiB": round(disk.total / 1024**3, 2),
            }
    except OSError:
        pass
    return {"diskPercent": None, "diskUsedGiB": None, "diskTotalGiB": None}


def os_name():
    release = read_text("/etc/os-release") or read_text("/usr/lib/os-release")
    names = {}
    for line in release.splitlines():
        key, _, value = line.partition("=")
        if key in ("PRETTY_NAME", "NAME"):
            try:
                names[key] = " ".join(shlex.split(value))
            except ValueError:
                continue
    return names.get("PRETTY_NAME") or names.get("NAME")


def uptime_days():
    try:
        seconds = float(read_text("/proc/uptime").split()[0])
        if 0 <= seconds < float("inf"):
            return round(seconds / 86400, 1)
    except (IndexError, ValueError):
        pass
    return None


def sample_host():
    try:
        load = round(os.getloadavg()[0], 2)
    except OSError:
        load = None
    return {
        "load": load,
        "uptimeDays": uptime_days(),
        "cpuCount": os.cpu_count(),
        "osName": os_name(),
        **memory_sample(),
        **disk_sample(),
        **sample_activity(),
    }


def gpu_sample():
    fields = "index,name,utilization.gpu,memory.used,memory.total,temperature.gpu,power.draw,clocks.sm"
    try:
        result = subprocess.run(["nvidia-smi", "--query-gpu=" + fields, "--format=csv,noheader,nounits"],
                                capture_output=True, text=True, timeout=5, check=True,
                                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except (OSError, subprocess.SubprocessError):
        return None

    def reading(value):
        try:
            number = float(value)
            return number if math.isfinite(number) and number >= 0 else None
        except ValueError:
            return None

    devices = []
    for row in csv.reader(result.stdout.splitlines(), skipinitialspace=True):
        if len(row) != 8 or not row[0].isdigit():
            continue
        stats = dict(zip(("percent", "usedMiB", "totalMiB", "temperature", "watts", "clockMHz"),
                         map(reading, row[2:])))
        devices.append({"index": int(row[0]), "name": row[1].strip()[:80], **stats})
    return sorted(devices, key=lambda gpu: gpu["index"])


def logical_cpu_times():
    times = {}
    for line in read_text("/proc/stat").splitlines():
        fields = line.split()
        if fields and fields[0].startswith("cpu") and len(fields) >= 9:
            times[fields[0]] = tuple(map(int, fields[1:9]))
    return times


def disk_sectors():
    counters = {}
    for device in Path("/sys/block").glob("*"):
        if not (device / "device").exists():
            continue
        stats = read_text(device / "stat").split()
        if len(stats) >= 7:
            counters[device.name] = int(stats[2]), int(stats[6])
    return counters


def sample_compute():
    before_cpu = logical_cpu_times()
    before_disk = disk_sectors()
    started = time.monotonic()
    time.sleep(0.4)
    after_cpu = logical_cpu_times()
    after_disk = disk_sectors()
    elapsed = time.monotonic() - started
    io = []
    for name in sorted(before_disk.keys() & after_disk.keys()):
        read, write = (end - start for start, end in zip(before_disk[name], after_disk[name]))
        if min(read, write) >= 0:
            io.append({"name": name, "readMBps": round(read * 512 / elapsed / 1e6, 2),
                       "writeMBps": round(write * 512 / elapsed / 1e6, 2)})
    return {"cpuPercent": cpu_percent(before_cpu.get("cpu"), after_cpu.get("cpu")),
            "cpuCount": os.cpu_count(), "load": round(os.getloadavg()[0], 2), "osName": os_name(),
            "cores": [{"index": int(key[3:]), "percent": cpu_percent(before_cpu.get(key), value)}
                      for key, value in after_cpu.items() if key[3:].isdigit()],
            "disks": io, "gpus": gpu_sample(), **memory_sample(), **disk_sample()}


if __name__ == "__main__":
    print(json.dumps(sample_compute() if sys.argv[1:] == ["--compute"] else sample_host()))
