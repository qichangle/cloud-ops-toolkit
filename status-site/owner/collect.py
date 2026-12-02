"""Build the owner view on Windows using existing read-only queries and pinned SSH hosts."""
import concurrent.futures
import datetime as dt
import json
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
SSH = ["ssh.exe", "-F", str(ROOT / "vps-ops/hosts.ssh")]
from finance import financial_cloud
from domain_control import domains as domain_inventory
import traffic
from network_view import windows_network


def run(args, data=None, timeout=35):
    proc = subprocess.run(args, input=data, stdin=subprocess.DEVNULL if data is None else None,
                          capture_output=True, timeout=timeout,
                          creationflags=subprocess.CREATE_NO_WINDOW)
    if proc.returncode:
        raise RuntimeError("Command failed")
    return proc.stdout


def sample_host(alias, compute=False):
    command = "python3 - --compute" if compute else "python3 -"
    return json.loads(run([*SSH, alias, command], (HERE / "host_sample.py").read_bytes(), timeout=22))


def rak_account():
    from rak_read import rak_status
    return rak_status()


def collect():
    config = json.loads((HERE / "inventory.json").read_text(encoding="utf-8"))
    accounts = [{k:a[k] for k in ("id","name","scope","console","billing","recorded","type",
                                "reportedGrant","reportedGrantBalance","reportedWallet","reportedTraffic") if k in a}
                for a in config["accounts"]]
    hosts = [{k:v for k,v in h.items() if k not in ("ssh", "clashProbe", "dashboard")} for h in config["hosts"]]
    dashboard = [*config.get("dashboard", []), *(
        {**h["dashboard"], "source":"linux", "account":h["account"], "name":h["name"]}
        for h in config["hosts"] if h.get("dashboard"))]
    snapshot = {"accounts":accounts, "hosts":hosts, "domains":config["domains"], "dashboard":dashboard}
    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        snapshot["egress"] = None
        futures = {pool.submit(windows_network): (snapshot, "network")}
        registered_domains = pool.submit(domain_inventory, config)
        for item, source in zip(hosts, config["hosts"]):
            if source.get("ssh"):
                compute = (source.get("dashboard") or {}).get("group") == "compute"
                futures[pool.submit(sample_host, source["ssh"], compute)] = (item, "sample")
                futures[pool.submit(traffic.sample_host, run, SSH, source["ssh"])] = (item, "trafficSample")
        for item, source in zip(accounts, config["accounts"]):
            if source.get("type"):
                futures[pool.submit(financial_cloud, source)] = (item, "cloud")
            elif source["id"] == "gateway":
                futures[pool.submit(rak_account)] = (item, "providerData")
        for task in concurrent.futures.as_completed(futures):
            target, key = futures[task]
            try:
                target[key] = task.result()
            except Exception:
                target[key] = None
        try:
            records = registered_domains.result()
        except Exception:
            records = {}
        for domain in snapshot["domains"]:
            domain["providerData"] = records.get(domain["name"])
    snapshot["updated"] = dt.datetime.now(dt.timezone.utc).isoformat()
    return snapshot


if __name__ == "__main__":
    sys.path[:0] = [str(ROOT / "gcp-mcp"), str(ROOT / "vps-ops")]
    data = collect()
    if "--publish" in sys.argv:
        run([*SSH, "cloud-ops-origin", "sudo -n /usr/bin/python3 -B /usr/local/sbin/cloudops-owner-publish.py"],
            json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
    print(json.dumps({"updated":data["updated"],"egress":data["egress"],
                      "hosts":[(h["name"],"sample" in h and h["sample"] is not None) for h in data["hosts"]],
                      "cloud":[(a["name"],a.get("cloud")) for a in data["accounts"] if a.get("type")]},
                     ensure_ascii=True))
