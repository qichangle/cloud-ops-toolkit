"""Render the checked-in two-host configuration for a replacement pair's verified inventory."""
import argparse
import ipaddress
import json
from pathlib import Path
import re

HERE = Path(__file__).resolve().parent
DEFAULT = dict(a1_host="origin.example.invalid", a1_iface="enp0s6", a1_private="10.84.10.8", a1_lan="10.84.10.0/24",
               a1_public="192.0.2.10", rak_host="gateway.example.invalid", rak_iface="ens7", rak_public="198.51.100.20")

def render(profile, output):
    if profile.keys() != DEFAULT.keys():
        raise ValueError("inventory keys differ from template")
    for key, value in profile.items():
        if key.endswith("_host"):
            if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9.-]{0,62}", value):
                raise ValueError(key)
        elif key.endswith("_iface"):
            if not re.fullmatch(r"[a-zA-Z][a-zA-Z0-9_-]{0,14}", value):
                raise ValueError(key)
        elif key.endswith("_lan"):
            ipaddress.IPv4Network(value)
        else:
            ipaddress.IPv4Address(value)
    if ipaddress.IPv4Address(profile["a1_private"]) not in ipaddress.IPv4Network(profile["a1_lan"]):
        raise ValueError("A1 address outside inventory subnet")
    output.mkdir(parents=True, exist_ok=False)
    replacements = {value:profile[key] for key,value in DEFAULT.items()}
    pattern = re.compile("|".join(re.escape(key) for key in sorted(replacements, key=len, reverse=True)))
    for source in [HERE / "install.sh", *(p for role in ("a1", "rak") for p in (HERE / role).rglob("*") if p.is_file())]:
        dest = output / source.relative_to(HERE)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(pattern.sub(lambda m: replacements[m[0]], source.read_text(encoding="utf-8")).encode())

if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("profile", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    render(json.loads(args.profile.read_bytes()), args.output)
