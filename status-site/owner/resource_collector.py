"""Sample Windows and the enrolled compute host, then publish private metrics to A1."""
from concurrent.futures import ThreadPoolExecutor
import ctypes
from ctypes import wintypes
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time

from host_sample import gpu_sample

HERE = Path(__file__).resolve().parent
SITE_SSH = ["ssh.exe", "-F", str(HERE.parents[1] / "vps-ops/hosts.ssh"), "cloud-ops-origin"]
COLAB_PYTHON = Path(os.environ.get("CLOUDOPS_COLAB_PYTHON", sys.executable))
AI_INTERVAL = 300
FIND_STORE_CODEX = r"""
$ErrorActionPreference = 'Stop'
$app = Get-AppxPackage -Name OpenAI.Codex |
    Where-Object { $_.SignatureKind -eq 'Store' -and $_.PublisherId -eq '2p2nqsd0c76g0' } |
    Sort-Object Version -Descending | Select-Object -First 1
if (-not $app) { exit 1 }
$exe = Join-Path $app.InstallLocation 'app/resources/codex.exe'
$signature = Get-AuthenticodeSignature -LiteralPath $exe
if ($signature.Status -ne 'Valid' -or
    $signature.SignerCertificate.GetNameInfo('SimpleName', $false) -ne 'OpenAI OpCo, LLC') { exit 1 }
[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)
[Console]::WriteLine($exe)
"""


def timestamp():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def windows_cpu():
    idle, kernel, user = (wintypes.FILETIME() for _ in range(3))
    if not ctypes.windll.kernel32.GetSystemTimes(ctypes.byref(idle), ctypes.byref(kernel), ctypes.byref(user)):
        raise ctypes.WinError()
    return tuple((record.dwHighDateTime << 32) | record.dwLowDateTime for record in (idle, kernel, user))


class MemoryStatus(ctypes.Structure):
    _fields_ = [("length", wintypes.DWORD), ("load", wintypes.DWORD)] + [
        (name, ctypes.c_ulonglong) for name in ("total", "available", "page_total", "page_available",
                                                "virtual_total", "virtual_available", "extended")
    ]


def workstation():
    idle, kernel, user = windows_cpu()
    time.sleep(0.4)
    new_idle, new_kernel, new_user = windows_cpu()
    total = new_kernel - kernel + new_user - user
    active = total - (new_idle - idle)
    memory = MemoryStatus()
    memory.length = ctypes.sizeof(memory)
    if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(memory)):
        raise ctypes.WinError()
    disk = shutil.disk_usage(os.getenv("SystemDrive", "C:") + "\\")
    return {"osName": "Windows", "cpuCount": os.cpu_count(),
            "cpuPercent": round(100 * active / total, 1) if total and 0 <= active <= total else None,
            "memoryPercent": round(100 * (memory.total - memory.available) / memory.total, 1),
            "memoryUsedGiB": round((memory.total - memory.available) / 1024**3, 2),
            "memoryTotalGiB": round(memory.total / 1024**3, 2),
            "diskPercent": round(100 * disk.used / disk.total, 1),
            "diskUsedGiB": round(disk.used / 1024**3, 2), "diskTotalGiB": round(disk.total / 1024**3, 2),
            "gpus": gpu_sample()}


def command(args, data=None, timeout=12):
    result = subprocess.run(args, input=data, stdin=subprocess.DEVNULL if data is None else None,
                            capture_output=True, timeout=timeout, creationflags=subprocess.CREATE_NO_WINDOW)
    if result.returncode:
        raise RuntimeError("Sampling command failed")
    return result.stdout


def compute():
    ssh = ["ssh.exe", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes",
           "-o", "ConnectTimeout=6", "compute-node", "python3 -B - --compute"]
    return json.loads(command(ssh, (HERE / "host_sample.py").read_bytes()))


def read_host(sample):
    try:
        return {"at": timestamp(), "sample": sample()}
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
        return {"at": timestamp(), "sample": None}


def read_colab():
    try:
        metrics = json.loads(command([str(COLAB_PYTHON), "-B", str(HERE / "colab_metrics.py")], timeout=15))
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
        metrics = {"status": "unavailable"}
    return {"at": timestamp(), **metrics}


def read_ai_usage(previous):
    base = os.getenv("LOCALAPPDATA")
    config = Path(base) / "cloudops-status/resource-collector.json" if base else None
    empty = {"status": "disabled", "observedAt": None, "source": None, "subscription": None}
    try:
        enabled = config is not None and json.loads(config.read_text(encoding="utf-8-sig")).get("aiUsage") is True
    except (OSError, ValueError, AttributeError, RecursionError):
        enabled = False
    if not enabled:
        return empty
    try:
        from ai_usage import collect_ai_usage

        powershell = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
        exe = command([str(powershell), "-NoProfile", "-NonInteractive", "-Command", FIND_STORE_CODEX],
                      timeout=6).decode("utf-8").strip()
        if exe:
            return collect_ai_usage(previous, executable=exe)
    except Exception:
        # Optional provider failures must not interrupt host and Colab publishing.
        pass
    if previous and previous["status"] in ("available", "stale"):
        return {**previous, "status": "stale"}
    return {**empty, "status": "unavailable"}


def publish(data):
    target = "sudo -n /usr/bin/python3 -B /usr/local/sbin/cloudops-resource-publish.py"
    ack = command([*SITE_SSH, target], json.dumps(data, allow_nan=False).encode("utf-8"))
    return ack.strip() == b"colab-source=phoenix"


def main(loop=False):
    next_colab = 0
    colab = {}
    # The first heartbeat of a recurring collector obtains its route from A1.
    collect_colab = not loop
    next_ai = 0
    ai_sample = None
    ai_pending = None
    with ThreadPoolExecutor(max_workers=4) as pool:
        while True:
            started = time.monotonic()
            hosts = {name: pool.submit(read_host, sample)
                     for name, sample in (("local", workstation), ("compute", compute))}
            if ai_pending is None and started >= next_ai:
                ai_pending = pool.submit(read_ai_usage, ai_sample)
                next_ai = started + AI_INTERVAL
            if collect_colab and started >= next_colab:
                colab = {"account-1": read_colab()}
                next_colab = started + 180
            data = {"updated": timestamp(), "hosts": {name: future.result() for name, future in hosts.items()},
                    "colab": colab}
            if ai_pending is not None and (ai_pending.done() or not loop):
                ai_sample = ai_pending.result()
                ai_pending = None
            if ai_sample is not None:
                data["aiUsage"] = ai_sample
            try:
                collect_colab = not publish(data)
                if not collect_colab:
                    colab = {}
                    next_colab = 0
            except (OSError, RuntimeError, subprocess.SubprocessError):
                if not loop:
                    raise
                print("Resource snapshot publish failed at " + timestamp(), file=sys.stderr, flush=True)
            if not loop:
                return
            time.sleep(max(1, started + 30 - time.monotonic()))


if __name__ == "__main__":
    main(loop="--loop" in sys.argv)
