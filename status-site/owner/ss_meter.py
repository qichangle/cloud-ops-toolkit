"""Publish monotonic byte counters for DediOne's public Shadowsocks client link."""
import json
import os
from pathlib import Path
import re
import secrets
import subprocess
import tempfile
import time


NFT = "/usr/sbin/nft"
TABLE = "cloudops_ss_meter"
ADDRESS = "203.0.113.30"
OUT = Path("/var/lib/cloudops-probe/ss-counter.json")


def rules(generation):
    return f"""create table ip {TABLE}
add chain ip {TABLE} gen_{generation}
add counter ip {TABLE} client_upload
add counter ip {TABLE} client_download
add chain ip {TABLE} incoming {{ type filter hook input priority 10; policy accept; }}
add chain ip {TABLE} outgoing {{ type filter hook output priority 10; policy accept; }}
add rule ip {TABLE} incoming iifname != "lo" ip daddr {ADDRESS} tcp dport 443 counter name client_upload
add rule ip {TABLE} incoming iifname != "lo" ip daddr {ADDRESS} udp dport 443 counter name client_upload
add rule ip {TABLE} outgoing oifname != "lo" ip saddr {ADDRESS} tcp sport 443 counter name client_download
add rule ip {TABLE} outgoing oifname != "lo" ip saddr {ADDRESS} udp sport 443 counter name client_download
"""


def read_table():
    existing = subprocess.run([NFT, "-j", "list", "tables"], check=True, capture_output=True, timeout=4)
    tables = (row.get("table", {}) for row in json.loads(existing.stdout)["nftables"])
    if not any(t.get("family") == "ip" and t.get("name") == TABLE for t in tables):
        batch = rules(secrets.token_hex(12)).encode("ascii")
        subprocess.run([NFT, "--check", "-f", "-"], input=batch, check=True, timeout=4)
        subprocess.run([NFT, "-f", "-"], input=batch, check=True, timeout=4)
    result = subprocess.run([NFT, "-j", "list", "table", "ip", TABLE], check=True, capture_output=True, timeout=4)
    return json.loads(result.stdout)["nftables"]


def sample(rows):
    chains = [row["chain"]["name"] for row in rows if "chain" in row]
    generations = [name[4:] for name in chains if re.fullmatch(r"gen_[0-9a-f]{24}", name)]
    counters = {row["counter"]["name"]: row["counter"]["bytes"] for row in rows if "counter" in row}
    if (len(generations) != 1 or len(chains) != 3 or set(counters) != {"client_upload", "client_download"}
            or sum("rule" in row for row in rows) != 4
            or any(type(n) is not int or n < 0 for n in counters.values())):
        raise ValueError("Unexpected Shadowsocks meter table")
    return {"id": generations[0], "interface":"ss-public-443", "at":int(time.time()),
            "bootSeconds":time.clock_gettime(time.CLOCK_BOOTTIME),
            "rxBytes":counters["client_upload"], "txBytes":counters["client_download"]}


def publish(value):
    with tempfile.NamedTemporaryFile(dir=OUT.parent, delete=False) as stream:
        temp = Path(stream.name)
        try:
            stream.write(json.dumps(value, separators=(",", ":")).encode("ascii"))
            stream.flush()
            os.fchmod(stream.fileno(), 0o640)
            os.replace(temp, OUT)
        finally:
            temp.unlink(missing_ok=True)


if __name__ == "__main__":
    publish(sample(read_table()))
