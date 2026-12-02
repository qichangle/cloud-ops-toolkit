"""Refresh or load the Google Compute Engine zonal machine-type catalog."""

import argparse
from datetime import datetime, timedelta, timezone
from functools import lru_cache
import json
from pathlib import Path
import re
import sys
from tempfile import NamedTemporaryFile

from gcp_plans import E2_RATES, E2_SPECS, REGIONS, resolve_plan


HERE = Path(__file__).resolve().parent
DEFAULT_CACHE = HERE / "gcp-catalog.json"
PRICE_BOOK = HERE / "gcp_public_prices.json"
SOURCE = "https://docs.cloud.google.com/compute/docs/reference/rest/v1/machineTypes/list"
SCOPE = "Google Compute Engine 可用区机型目录。预设需另行核对权限和配额，库存由 Google 实际分配。"
CACHE_MAX_AGE = timedelta(days=2)
FIELDS = ("items(name,zone,guestCpus,memoryMb,isSharedCpu,architecture,accelerators,deprecated(state)),"
          "nextPageToken,warning(code)")
NAME = re.compile(r"[a-z](?:[a-z0-9-]{0,61}[a-z0-9])?")
# Legacy responses omit architecture for these documented x86 families.
# https://docs.cloud.google.com/docs/compute-area/vcpus
LEGACY_X86 = {"e2", "n1", "n2", "n2d", "c2", "c2d", "m1", "m2", "f1", "g1",
              "t2d", "a2", "h3"}
PRICE_NOTE = ("Google 公开 Linux 常规按需整机基础计算价（USD/小时），未换汇。"
              "实际账单按结算币种 SKU 和合同，未计免费层、Spot、持续使用或承诺折扣，"
              "也未计磁盘、网络和另收费的操作系统许可证。GPU 整机参考价单列，包含固定 GPU 和价表明确列出的本地 SSD。"
              "整机价已包含这些组件，无需重复相加。报价表示公开标准按需费率，容量和配额需另行核对。")


class CatalogError(ValueError):
    """An incomplete refresh must leave the last good catalog in place."""


@lru_cache(maxsize=1)
def _public_prices():
    book = json.loads(PRICE_BOOK.read_text(encoding="utf-8"))
    if not book["machines"] or not book["sources"]:
        raise CatalogError("Empty public price book")
    return book


def _listed_rate(region, name, cpu, memory_mb, architecture, gpu_count, shared):
    if gpu_count or architecture not in ("X86_64", "ARM64"):
        return None
    e2 = E2_SPECS.get(name)
    if e2 and ((cpu, memory_mb) != e2[:2] or shared is not e2[2] or architecture != "X86_64"):
        return None
    if shared is not False and not (e2 and shared is True):
        return None
    entry = _public_prices()["machines"].get(name)
    if entry and entry[:3] == [architecture, cpu, memory_mb]:
        return entry[4].get(region)
    return None


def pricing_metadata():
    book = _public_prices()
    return {
        "checkedAt": book["checkedAt"], "currency": "USD", "model": "linux-on-demand",
        "instanceCheckedAt": book["instanceCheckedAt"],
        "note": PRICE_NOTE, "sources": {key: item["url"] for key, item in book["sources"].items()},
    }


def _instance_rate(region, name, cpu, memory_mb, architecture, gpu, count):
    if len(gpu) != 1 or count <= 0:
        return None, None, count
    entry = _public_prices()["instances"].get(name)
    if not entry or entry[:4] != [architecture, cpu, memory_mb, gpu[0]]:
        return None, None, count
    units, local_ssd, rates = entry[4:]
    # Compute Engine exposes one logical accelerator for these fractional G4 types.
    if count != max(1, units):
        return None, None, count
    rate = rates.get(region)
    if rate is None:
        return None, None, units
    included = ["cpu", "ram", "gpu"]
    if local_ssd:
        included.append("local-ssd")
    return float(rate), included, units


def _get(session, url, params):
    with session.get(url, params=params, timeout=(5, 15), allow_redirects=False) as response:
        if response.status_code != 200:
            raise CatalogError(f"Google Compute Engine HTTP {response.status_code}")
        page = response.json()
    if not isinstance(page, dict):
        raise CatalogError("Unexpected Google catalog response")
    return page


def _region_zones(session, base, region):
    data = _get(session, f"{base}/regions/{region}", {"fields": "name,zones"})
    paths = data.get("zones")
    if data.get("name") != region or not isinstance(paths, list) or not paths:
        raise CatalogError(f"Incomplete region coverage for {region}")
    zones = []
    for path in paths:
        zone = path.rsplit("/", 1)[-1] if isinstance(path, str) else ""
        if not re.fullmatch(re.escape(region) + r"-[a-z]", zone) or not path.endswith("/zones/" + zone):
            raise CatalogError(f"Invalid zone in {region}")
        zones.append(zone)
    if len(zones) != len(set(zones)):
        raise CatalogError(f"Duplicate zone in {region}")
    return sorted(zones)


def _row(machine, region, zone):
    name = machine.get("name")
    cpu, memory = machine.get("guestCpus"), machine.get("memoryMb")
    if (not isinstance(name, str) or not NAME.fullmatch(name)
            or machine.get("zone") != zone
            or any(type(value) is not int or value <= 0 for value in (cpu, memory))):
        raise CatalogError(f"Invalid machine type in {zone}")

    architecture = machine.get("architecture")
    if architecture is None and name.split("-", 1)[0] in LEGACY_X86:
        architecture = "X86_64"
    if architecture not in ("X86_64", "ARM64"):
        architecture = None
    shared = machine.get("isSharedCpu")

    accelerators = machine.get("accelerators", [])
    if not isinstance(accelerators, list):
        raise CatalogError(f"Invalid accelerator list in {zone}")
    gpu = []
    count = 0
    for accelerator in accelerators:
        if not isinstance(accelerator, dict):
            raise CatalogError(f"Invalid accelerator in {zone}")
        kind, number = accelerator.get("guestAcceleratorType"), accelerator.get("guestAcceleratorCount")
        if not isinstance(kind, str) or not NAME.fullmatch(kind) or type(number) is not int or number <= 0:
            raise CatalogError(f"Invalid accelerator in {zone}")
        gpu.append(kind)
        count += number

    row_id = f"gcp-{name}-{zone}"
    plan = resolve_plan(row_id)
    if plan and (plan.vcpus != cpu or plan.ram_gib * 1024 != memory
                 or plan.architecture != architecture or plan.shared is not shared or count != 0):
        plan = None
    e2 = E2_SPECS.get(name)
    price = None
    if (region in REGIONS and e2 and (cpu, memory) == e2[:2] and shared is e2[2]
            and architecture == "X86_64" and not count):
        price = E2_RATES[name]
    if plan and region in REGIONS:
        price = plan.usd_hour
    if price is None:
        price = _listed_rate(region, name, cpu, memory, architecture, count, shared)
    instance_price, included, units = _instance_rate(region, name, cpu, memory, architecture, gpu, count)
    return {
        "provider": "gcp", "id": row_id, "name": name, "region": region, "zone": zone,
        "cpu": cpu, "cpuUnit": "vCPU", "memoryGiB": memory / 1024, "architecture": architecture,
        "gpu": ", ".join(gpu) or None, "gpuCount": units,
        "computeUsdPerHour": float(price) if price is not None else None,
        "instanceUsdPerHour": instance_price, "priceIncludes": included,
        "diskUsdPerMonth": float(plan.disk_usd_month) if plan else None,
        "scope": plan.id if plan else None,
    }


def _zone_rows(session, base, region, zone):
    rows, names, tokens = [], set(), set()
    url = f"{base}/zones/{zone}/machineTypes"
    params = {"fields": FIELDS, "maxResults": 500}
    while True:
        page = _get(session, url, params)
        items = page.get("items", [])
        warning = (page.get("warning") or {}).get("code")
        if warning not in (None, "NO_RESULTS_ON_PAGE") or not isinstance(items, list):
            raise CatalogError(f"Incomplete machine type coverage for {zone}")
        for machine in items:
            if not isinstance(machine, dict):
                raise CatalogError(f"Invalid machine type in {zone}")
            state = (machine.get("deprecated") or {}).get("state")
            if state in ("DEPRECATED", "OBSOLETE", "DELETED"):
                continue
            if state not in (None, "ACTIVE"):
                raise CatalogError(f"Unknown machine type state in {zone}")
            row = _row(machine, region, zone)
            if row["id"] in names:
                raise CatalogError(f"Duplicate machine type in {zone}")
            names.add(row["id"])
            rows.append(row)
        token = page.get("nextPageToken")
        if token in (None, ""):
            break
        if not isinstance(token, str) or token in tokens:
            raise CatalogError(f"Invalid page token for {zone}")
        tokens.add(token)
        params["pageToken"] = token
    if not rows:
        raise CatalogError(f"No active machine types returned for {zone}")
    return sorted(rows, key=lambda row: row["name"])


def collect_catalog(session, project):
    """Read every page in every registered region before publishing a new snapshot."""
    base = f"https://compute.googleapis.com/compute/v1/projects/{project}"
    regions = {region: _region_zones(session, base, region) for region in REGIONS}
    rows = [
        row
        for region, zones in regions.items()
        for zone in zones
        for row in _zone_rows(session, base, region, zone)
    ]
    return {
        "status": "ok", "queriedAt": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "source": SOURCE, "scope": SCOPE, "regions": regions, "rows": rows, "pricing": pricing_metadata(),
    }


def load_catalog(path=DEFAULT_CACHE):
    """Serve the display cache without making Google API calls."""
    try:
        snapshot = json.loads(Path(path).read_text(encoding="utf-8"))
        stamp = datetime.fromisoformat(snapshot["queriedAt"])
        if (snapshot["status"] != "ok" or snapshot["source"] != SOURCE
                or set(snapshot["regions"]) != set(REGIONS) or not isinstance(snapshot["rows"], list)
                or not snapshot["rows"]):
            raise ValueError
        if datetime.now(timezone.utc) - stamp > CACHE_MAX_AGE:
            snapshot["status"] = "stale"
        return snapshot
    except (OSError, KeyError, ValueError, TypeError):
        return {"status": "unavailable", "queriedAt": None, "source": SOURCE, "scope": SCOPE,
                "regions": {region: [] for region in REGIONS}, "rows": []}


def refresh_catalog(inventory, path=DEFAULT_CACHE):
    """Read Google data using the provisioned identity and atomically replace the cache."""
    from gcp_control import _project, _session

    project = _project({"account": "gcp-main"}, inventory)
    if sys.platform.startswith("linux"):
        with _session(project) as session:
            snapshot = collect_catalog(session, project)
    else:
        from cloud_inventory import GCP_MCP

        if GCP_MCP not in sys.path:
            sys.path.insert(0, GCP_MCP)
        from server import credentials
        from google.auth.transport.requests import AuthorizedSession, Request
        from requests import Session

        # Use the existing desktop read-only OAuth.
        auth = credentials()
        with Session() as transport:
            auth.refresh(Request(session=transport))
        with AuthorizedSession(auth, refresh_timeout=12) as session:
            session.headers["X-Goog-User-Project"] = project
            snapshot = collect_catalog(session, project)

    path = Path(path)
    with NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as stream:
        temporary = Path(stream.name)
        try:
            json.dump(snapshot, stream, ensure_ascii=False, separators=(",", ":"))
            stream.write("\n")
            stream.close()
            temporary.chmod(0o644)
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)
    return snapshot


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--inventory", type=Path, help="Inventory JSON; Linux defaults to the bound service project")
    parser.add_argument("--output", type=Path, default=DEFAULT_CACHE, help="Snapshot output file")
    args = parser.parse_args()
    try:
        if args.inventory is None and sys.platform.startswith("linux"):
            from google_auth import inventory

            registration = inventory()
        else:
            registration = json.loads((args.inventory or HERE / "inventory.json").read_text(encoding="utf-8-sig"))
        snapshot = refresh_catalog(registration, args.output)
    except Exception as error:
        detail = str(error) if isinstance(error, CatalogError) else type(error).__name__
        print(f"Google catalog refresh failed ({detail}); previous cache kept.", file=sys.stderr)
        return 1
    print(f"{snapshot['queriedAt']} | {len(snapshot['rows'])} Google machine types")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
