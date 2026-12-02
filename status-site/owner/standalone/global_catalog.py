"""Publish the project's Compute Engine machine types as private regional shards."""

from collections import defaultdict
from datetime import datetime, timezone
import json
from pathlib import Path
import re
from shutil import rmtree
import sys
from tempfile import mkdtemp
from time import monotonic, sleep

from requests.exceptions import ConnectionError, Timeout

import google_auth
from compute_catalog import row as compute_row
from gcp_catalog import CatalogError, _get, _zone_rows, pricing_metadata


STATE = Path("/var/lib/cloudops-gcp-global-catalog")
REGION = re.compile(r"[a-z][a-z0-9-]{0,59}[0-9]")
GENERATION = re.compile(r"snapshot-[a-z0-9_]{8}")
IDENTITY = {"schemaVersion": 1, "provider": "gcp"}
PRICE_FIELDS = ("computeUsdPerHour", "diskUsdPerMonth", "instanceUsdPerHour", "priceIncludes")


class BoundedReader:
    def __init__(self, session):
        self.session = session
        self.deadline = monotonic() + 350

    def get(self, url, *, params, timeout, allow_redirects):
        for attempt in range(2):
            remaining = self.deadline - monotonic()
            if remaining <= 1:
                raise TimeoutError("Compute Engine collection deadline reached")
            try:
                response = self.session.get(url, params=params,
                                            timeout=min(8, remaining / 2), allow_redirects=False)
            except (ConnectionError, Timeout):
                if attempt:
                    raise
            else:
                if attempt or response.status_code not in {429, 500, 502, 503, 504}:
                    return response
                response.close()
            sleep(1)


def discover_zones(http, base):
    zones, tokens = {}, set()
    params = {"fields": "items(name,region),nextPageToken,warning(code)", "maxResults": 100}
    for _ in range(20):
        page = _get(http, f"{base}/zones", params)
        items = page.get("items", [])
        if (not isinstance(items, list)
                or (page.get("warning") or {}).get("code") not in (None, "NO_RESULTS_ON_PAGE")):
            raise CatalogError("Incomplete zone discovery")
        for item in items:
            region = item["region"].rsplit("/", 1)[-1]
            zone = item["name"]
            if (not REGION.fullmatch(region) or not item["region"].endswith(f"/regions/{region}")
                    or not re.fullmatch(re.escape(region) + r"-[a-z]", zone) or zone in zones):
                raise CatalogError("Invalid or duplicate zone in discovery")
            zones[zone] = region
        token = page.get("nextPageToken")
        if token in (None, ""):
            if not zones:
                raise CatalogError("No zones discovered")
            return zones
        if not isinstance(token, str) or token in tokens:
            raise CatalogError("Invalid zone discovery page token")
        tokens.add(token)
        params["pageToken"] = token
    raise CatalogError("Zone discovery page limit reached")


def project_row(item):
    data = {key: item[key] for key in ("region", "zone", "cpu", "cpuUnit", "memoryGiB",
                                      "architecture", "gpu", "gpuCount")}
    data.update({key: item.get(key) for key in PRICE_FIELDS})
    return compute_row("gcp", item["id"], item["name"], **data, planId=item.get("scope"))


def collect(session, project):
    http = BoundedReader(session)
    base = f"https://compute.googleapis.com/compute/v1/projects/{project}"
    zones = discover_zones(http, base)
    by_region = defaultdict(list)
    missing = {}
    for zone, region in sorted(zones.items()):
        try:
            rows = _zone_rows(http, base, region, zone)
        except (CatalogError, ConnectionError, Timeout) as error:
            reason = str(error) if isinstance(error, CatalogError) else type(error).__name__
            missing[zone] = reason
            if reason == "Google Compute Engine HTTP 401":
                raise
        else:
            by_region[region].extend(map(project_row, rows))
    if not by_region:
        raise CatalogError(f"No machine types read across {len(zones)} discovered zones")
    if missing:
        print(f"Missing zones: {json.dumps(missing, sort_keys=True)}", file=sys.stderr)

    as_of = datetime.now(timezone.utc).isoformat(timespec="seconds")
    shards, regions = {}, []
    zone_groups = defaultdict(list)
    for zone, region in sorted(zones.items()):
        zone_groups[region].append(zone)
    for region, listed in sorted(zone_groups.items()):
        rows = by_region[region]
        absent = [zone for zone in listed if zone in missing]
        summary = dict(region=region, asOf=as_of, status="partial" if absent else "ok",
                       zones=listed, zoneCount=len(listed), queriedZoneCount=len(listed) - len(absent),
                       missingZones=absent, rowCount=len(rows), distinctMachines=len({r["name"] for r in rows}),
                       presetCount=sum(bool(row["planId"]) for row in rows))
        shards[region] = {**IDENTITY, **summary, "rows": rows}
        regions.append({**summary, "href": f"/owner/gcp-regions/{region}.json"})
    index = dict(IDENTITY, asOf=as_of, status="partial" if missing else "ok", regions=regions,
                 regionCount=len(regions), zoneCount=len(zones), queriedZoneCount=len(zones) - len(missing),
                 missingZones=sorted(missing), rowCount=sum(item["rowCount"] for item in regions),
                 distinctMachines=len({row["name"] for rows in by_region.values() for row in rows}),
                 presetCount=sum(item["presetCount"] for item in regions),
                 presetHref="/owner/gcp-regions/presets.json",
                 pricing=pricing_metadata())
    return index, shards


def assert_coverage(previous, index):
    earlier = {zone for region in previous["regions"] for zone in region["zones"]}
    incoming = {zone for region in index["regions"] for zone in region["zones"]}
    regressed = (earlier - incoming) | ((earlier - set(previous["missingZones"])) & set(index["missingZones"]))
    if regressed:
        raise CatalogError(f"Zone coverage shrank: {', '.join(sorted(regressed))}")


def write_json(path, value):
    with path.open("x", encoding="utf-8") as stream:
        json.dump(value, stream, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
        stream.write("\n")
    path.chmod(0o640)


def publish(state, index, shards):
    presets = [row for shard in shards.values() for row in shard["rows"] if row["planId"]]
    if len(presets) != index["presetCount"] or len({row["planId"] for row in presets}) != len(presets):
        raise CatalogError("Inconsistent preset coverage")
    current = state / "current"
    previous = current.readlink() if current.is_symlink() else None
    if previous is not None:
        with (current / "index.json").open(encoding="utf-8") as stream:
            assert_coverage(json.load(stream), index)
    generation = Path(mkdtemp(prefix="snapshot-", dir=state))
    link = generation.with_suffix(".link")
    try:
        # The state directory's setgid bit supplies the caddy group on each file.
        region_dir = generation / "regions"
        region_dir.mkdir()
        for region, shard in shards.items():
            write_json(region_dir / f"{region}.json", shard)
        write_json(region_dir / "presets.json", dict(IDENTITY, scope="presets", asOf=index["asOf"],
                                                     rowCount=len(presets), rows=presets))
        write_json(generation / "index.json", index)
        region_dir.chmod(0o750)
        generation.chmod(0o750)
        link.symlink_to(generation.name, target_is_directory=True)
        link.replace(current)
    except BaseException:
        link.unlink(missing_ok=True)
        rmtree(generation)
        raise
    for path in state.iterdir():
        if (path.name not in {generation.name, str(previous)} and GENERATION.fullmatch(path.name)
                and not path.is_symlink() and path.is_dir()):
            try:
                rmtree(path)
            except OSError:
                print(f"Could not remove old snapshot {path.name}", file=sys.stderr)


def main():
    try:
        project = google_auth.configured_project()
        with google_auth.session(project) as session:
            index, shards = collect(session, project)
        publish(STATE, index, shards)
    except Exception as error:
        reason = str(error) if isinstance(error, CatalogError) else type(error).__name__
        print(f"Global GCP catalog refresh failed ({reason}); current snapshot retained", file=sys.stderr)
        return 1
    print(json.dumps({key: index[key] for key in ("asOf", "status", "regionCount", "zoneCount",
                                                   "queriedZoneCount", "rowCount", "distinctMachines")}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
